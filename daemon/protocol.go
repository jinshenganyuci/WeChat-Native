package main

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"io"
)

const (
	secretSize = 32
	nonceSize  = 32
	tagSize    = sha256.Size
	maxPayload = 1024
)

const (
	clientLabel   = "m1/client"
	serverLabel   = "m1/server"
	requestLabel  = "m1/request"
	responseLabel = "m1/response"
)

var errProtocol = errors.New("authentication or protocol error")

type secret [secretSize]byte
type nonce [nonceSize]byte

type session struct {
	key    *secret
	server nonce
	client nonce
}

func (s *session) tag(label string, parts ...[]byte) [tagSize]byte {
	digest := hmac.New(sha256.New, s.key[:])
	_, _ = digest.Write([]byte(label))
	_, _ = digest.Write(s.server[:])
	_, _ = digest.Write(s.client[:])
	for _, part := range parts {
		_, _ = digest.Write(part)
	}
	return [tagSize]byte(digest.Sum(nil))
}

func writeAll(w io.Writer, b []byte) error {
	for len(b) > 0 {
		n, err := w.Write(b)
		if err != nil {
			return err
		}
		if n <= 0 {
			return io.ErrShortWrite
		}
		b = b[n:]
	}
	return nil
}

func serverHandshake(rw io.ReadWriter, key *secret) (session, error) {
	s := session{key: key}
	if _, err := rand.Read(s.server[:]); err != nil {
		return session{}, err
	}
	if err := writeAll(rw, s.server[:]); err != nil {
		return session{}, err
	}
	var proof [nonceSize + tagSize]byte
	if _, err := io.ReadFull(rw, proof[:]); err != nil {
		return session{}, err
	}
	copy(s.client[:], proof[:nonceSize])
	expected := s.tag(clientLabel)
	if !hmac.Equal(expected[:], proof[nonceSize:]) {
		return session{}, errProtocol
	}
	ack := s.tag(serverLabel)
	if err := writeAll(rw, ack[:]); err != nil {
		return session{}, err
	}
	return s, nil
}

func clientHandshake(rw io.ReadWriter, key *secret) (session, error) {
	s := session{key: key}
	if _, err := io.ReadFull(rw, s.server[:]); err != nil {
		return session{}, err
	}
	if _, err := rand.Read(s.client[:]); err != nil {
		return session{}, err
	}
	var proof [nonceSize + tagSize]byte
	copy(proof[:nonceSize], s.client[:])
	clientMAC := s.tag(clientLabel)
	copy(proof[nonceSize:], clientMAC[:])
	if err := writeAll(rw, proof[:]); err != nil {
		return session{}, err
	}
	var ack [tagSize]byte
	if _, err := io.ReadFull(rw, ack[:]); err != nil {
		return session{}, err
	}
	expected := s.tag(serverLabel)
	if !hmac.Equal(expected[:], ack[:]) {
		return session{}, errProtocol
	}
	return s, nil
}

func (s *session) encodeFrame(label string, payload []byte) ([]byte, error) {
	if len(payload) == 0 || len(payload) > maxPayload || !ascii(payload) {
		return nil, errProtocol
	}
	frame := make([]byte, 4+len(payload)+tagSize)
	binary.BigEndian.PutUint32(frame[:4], uint32(len(payload)))
	copy(frame[4:], payload)
	tag := s.tag(label, frame[:4], payload)
	copy(frame[4+len(payload):], tag[:])
	return frame, nil
}

func (s *session) writeFrame(w io.Writer, label string, payload []byte) error {
	frame, err := s.encodeFrame(label, payload)
	if err != nil {
		return err
	}
	return writeAll(w, frame)
}

func (s *session) readFrame(r io.Reader, label string) ([]byte, error) {
	var header [4]byte
	if _, err := io.ReadFull(r, header[:]); err != nil {
		return nil, err
	}
	n := binary.BigEndian.Uint32(header[:])
	if n < 1 || n > maxPayload {
		return nil, errProtocol
	}
	frame := make([]byte, int(n)+tagSize)
	if _, err := io.ReadFull(r, frame); err != nil {
		return nil, err
	}
	payload, mac := frame[:n], frame[n:]
	expected := s.tag(label, header[:], payload)
	if !hmac.Equal(expected[:], mac) || !ascii(payload) {
		return nil, errProtocol
	}
	return payload, nil
}

func ascii(payload []byte) bool {
	for _, b := range payload {
		if b > 0x7f {
			return false
		}
	}
	return true
}
