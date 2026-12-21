package main

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"testing"
	"time"
)

func fixtureSession() session {
	var key secret
	s := session{key: &key}
	for i := range key {
		key[i] = byte(i)
	}
	for i := range s.server {
		s.server[i] = byte(i + 32)
		s.client[i] = byte(i + 64)
	}
	return s
}

func TestKnownWireTags(t *testing.T) {
	s := fixtureSession()
	for _, tt := range []struct {
		label   string
		payload string
		tag     string
	}{
		{clientLabel, "", "93efa5d3dbc8f8f373637517a5e34842a2c76944d42248dca51de9a74973e9eb"},
		{serverLabel, "", "9b990b47645c1577567bec490ad1c23c38ac55d30cef5cc34af5ef41efe49a47"},
		{requestLabel, "PING", "442949586fed8bf7b8659fab05b7cd3ef26628b52a7633e6158728793b32aae1"},
		{responseLabel, "PONG", "76066a01d36e7295b4074d3ae163fc42df100fb201dd63f142ed149ece9beecd"},
	} {
		if tt.payload == "" {
			tag := s.tag(tt.label)
			if hex.EncodeToString(tag[:]) != tt.tag {
				t.Errorf("incorrect %s tag", tt.label)
			}
			continue
		}
		frame, err := s.encodeFrame(tt.label, []byte(tt.payload))
		if err != nil {
			t.Fatal(err)
		}
		want := "00000004" + hex.EncodeToString([]byte(tt.payload)) + tt.tag
		if hex.EncodeToString(frame) != want {
			t.Errorf("incorrect %s frame", tt.label)
		}
	}
}

func TestFrameLengths(t *testing.T) {
	s := fixtureSession()
	for _, n := range []int{1, maxPayload} {
		payload := bytes.Repeat([]byte{'x'}, n)
		frame, err := s.encodeFrame(requestLabel, payload)
		if err != nil {
			t.Fatal(err)
		}
		got, err := s.readFrame(bytes.NewReader(frame), requestLabel)
		if err != nil || !bytes.Equal(got, payload) {
			t.Fatalf("n %d didn't round-trip: %v", n, err)
		}
	}
	for _, n := range []uint32{0, maxPayload + 1, ^uint32(0)} {
		var header [4]byte
		binary.BigEndian.PutUint32(header[:], n)
		if _, err := s.readFrame(bytes.NewReader(header[:]), requestLabel); !errors.Is(err, errProtocol) {
			t.Fatalf("n %d accepted or reader waited for a body: %v", n, err)
		}
	}
	for _, payload := range [][]byte{nil, bytes.Repeat([]byte{'x'}, maxPayload+1), {0x80}} {
		if _, err := s.encodeFrame(requestLabel, payload); !errors.Is(err, errProtocol) {
			t.Fatalf("invalid payload of length %d: %v", len(payload), err)
		}
	}
}

func TestFrameRejectsTampering(t *testing.T) {
	s := fixtureSession()
	frame, err := s.encodeFrame(requestLabel, []byte("PING"))
	if err != nil {
		t.Fatal(err)
	}
	for _, tt := range []struct {
		name  string
		label string
		frame []byte
		s     session
	}{
		{"wrong direction", responseLabel, frame, s},
		{"new session", requestLabel, frame, session{key: s.key, server: nonce{1}, client: s.client}},
		{"changed body", requestLabel, flipByte(frame, 4), s},
		{"changed mac", requestLabel, flipByte(frame, len(frame)-1), s},
		{"signed non-ASCII", requestLabel, manuallySignedNonASCII(s), s},
	} {
		t.Run(tt.name, func(t *testing.T) {
			if _, err := tt.s.readFrame(bytes.NewReader(tt.frame), tt.label); !errors.Is(err, errProtocol) {
				t.Fatalf("result %v, want auth rejection", err)
			}
		})
	}
	if _, err := s.readFrame(bytes.NewReader(frame[:len(frame)-1]), requestLabel); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatalf("truncated frame result %v, want short read", err)
	}
}

func manuallySignedNonASCII(s session) []byte {
	frame := []byte{0, 0, 0, 1, 0x80}
	tag := s.tag(requestLabel, frame[:4], frame[4:])
	return append(frame, tag[:]...)
}

func flipByte(b []byte, i int) []byte {
	out := append([]byte(nil), b...)
	out[i] ^= 1
	return out
}

func TestClientRejectsUnauthenticatedServer(t *testing.T) {
	c, s := net.Pipe()
	defer c.Close()
	defer s.Close()
	for _, conn := range []net.Conn{c, s} {
		if err := conn.SetDeadline(time.Now().Add(2 * time.Second)); err != nil {
			t.Fatal(err)
		}
	}
	fakeDone := make(chan error, 1)
	go func() {
		if err := writeAll(s, make([]byte, nonceSize)); err != nil {
			fakeDone <- err
			return
		}
		var proof [nonceSize + tagSize]byte
		if _, err := io.ReadFull(s, proof[:]); err != nil {
			fakeDone <- err
			return
		}
		// Reusing the client's own proof cannot authenticate the server.
		fakeDone <- writeAll(s, proof[nonceSize:])
	}()
	if _, err := clientHandshake(c, &secret{}); !errors.Is(err, errProtocol) {
		t.Fatalf("client result %v, want auth rejection", err)
	}
	if err := <-fakeDone; err != nil {
		t.Fatal(err)
	}
}
