package main

import (
	"context"
	"net"
	"testing"
	"time"
)

func TestPairedEndpointPolicy(t *testing.T) {
	for _, addr := range []string{pairedAddr, "127.0.0.1:038672", "[::ffff:127.0.0.1]:38672"} {
		if validAddr(addr) {
			t.Fatalf("control mode accepted paired endpoint %q", addr)
		}
	}
	for _, tc := range []struct {
		local, remote string
		paired        bool
		want          peerRole
	}{
		{pairedAddr, "127.0.0.1:50001", true, rolePaired},
		{pairedAddr, "127.0.0.1:50001", false, roleDenied},
		{pairedAddr, "192.0.2.1:50001", true, roleDenied},
		{"127.0.0.2:38672", "127.0.0.1:50001", true, roleDenied},
		{"0.0.0.0:38672", "127.0.0.1:50001", true, roleDenied},
		{tcpControlAddr, "127.0.0.1:50001", true, roleDenied},
		{tcpControlAddr, "127.0.0.1:50001", false, roleTCPProbe},
		{tcpControlAddr, "192.0.2.1:50001", false, roleDenied},
	} {
		local, err := net.ResolveTCPAddr("tcp4", tc.local)
		if err != nil {
			t.Fatal(err)
		}
		remote, err := net.ResolveTCPAddr("tcp4", tc.remote)
		if err != nil {
			t.Fatal(err)
		}
		if got := tcpRole(local, remote, tc.paired); got != tc.want {
			t.Errorf("local %s remote %s paired %t role %d want %d", tc.local, tc.remote, tc.paired, got, tc.want)
		}
	}
}

func TestPairedListener(t *testing.T) {
	listener, err := net.Listen("tcp4", pairedAddr)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	key := fixtureSession().key
	events := make(chan string, 4)
	done := make(chan error, 1)
	go func() {
		done <- serve(ctx, listener, key, testLimit, 8, true, func(s string) { events <- s })
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(testLimit):
			t.Error("paired server did not shut down")
		}
	})
	wrong := *key
	wrong[0] ^= 1
	if _, err := clientHandshake(dialTest(t, pairedAddr), &wrong); err == nil {
		t.Fatal("wrong key accepted")
	}
	for _, command := range []string{requestPing, requestCloneReady, requestPairedReady} {
		conn := dialTest(t, pairedAddr)
		s, err := clientHandshake(conn, key)
		if err != nil {
			t.Fatal(err)
		}
		if err := s.writeFrame(conn, requestLabel, []byte(command)); err != nil {
			t.Fatal(err)
		}
		if command == requestPairedReady {
			if got, err := s.readFrame(conn, responseLabel); err != nil || string(got) != "PAIR_ACK" {
				t.Fatalf("paired response %q, err %v", got, err)
			}
			awaitEvent(t, events, "paired_ready")
		}
		assertClosed(t, conn)
	}
	select {
	case event := <-events:
		t.Fatalf("extra event %q", event)
	default:
	}
}
