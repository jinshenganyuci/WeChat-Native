package main

import (
	"context"
	"net"
	"os"
	"testing"
	"time"
)

func TestUIDRolePolicy(t *testing.T) {
	for _, tc := range []struct {
		service int
		peer    uint32
		want    peerRole
	}{
		{2000, 2000, roleService},
		{2000, 99910355, roleClone},
		{2000, 10355, roleDenied},
		{2000, 0, roleDenied},
		{2000, 99910354, roleDenied},
		{0, 99910355, roleDenied},
		{0, 0, roleDenied},
		{99910355, 99910355, roleDenied},
		{10001, 2000, roleDenied},
		{10001, 10001, roleService},
	} {
		if got := roleForUID(tc.service, tc.peer); got != tc.want {
			t.Errorf("service %d peer %d got %d want %d", tc.service, tc.peer, got, tc.want)
		}
	}
}

func TestRoleLimitsAuthenticatedCommands(t *testing.T) {
	for _, tc := range []struct {
		name    string
		role    peerRole
		command string
		reply   string
		event   string
	}{
		{"service ping", roleService, requestPing, "PONG", "ping"},
		{"service ready", roleService, requestCloneReady, "", ""},
		{"paired ready", rolePaired, "PAIR_READY 999 3240", "PAIR_ACK", "paired_ready"},
		{"paired ping", rolePaired, requestPing, "", ""},
		{"paired direct ready", rolePaired, requestCloneReady, "", ""},
		{"paired other user", rolePaired, "PAIR_READY 0 3240", "", ""},
		{"paired other build", rolePaired, "PAIR_READY 999 3239", "", ""},
		{"paired surplus", rolePaired, "PAIR_READY 999 3240 ", "", ""},
		{"service paired ready", roleService, requestPairedReady, "", ""},
		{"clone paired ready", roleClone, requestPairedReady, "", ""},
		{"untrusted paired ready", roleDenied, requestPairedReady, "", ""},
		{"tcp paired ready", roleTCPProbe, requestPairedReady, "", ""},
		{"clone ready", roleClone, requestCloneReady, "ACK", "ready"},
		{"clone ping", roleClone, requestPing, "", ""},
		{"clone other user", roleClone, "READY 0 3240", "", ""},
		{"clone other build", roleClone, "READY 999 3239", "", ""},
		{"untrusted ping", roleDenied, requestPing, "", ""},
		{"untrusted ready", roleDenied, requestCloneReady, "", ""},
		{"tcp ready", roleTCPProbe, requestCloneReady, "", ""},
		{"tcp ping", roleTCPProbe, requestPing, "PONG", "ping"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			client, server := net.Pipe()
			defer client.Close()
			defer server.Close()
			for _, conn := range []net.Conn{client, server} {
				if err := conn.SetDeadline(time.Now().Add(testLimit)); err != nil {
					t.Fatal(err)
				}
			}
			key := fixtureSession().key
			done := make(chan string, 1)
			go func() {
				var event string
				exchange(server, key, tc.role, func(got string) { event = got })
				_ = server.Close()
				done <- event
			}()
			s, err := clientHandshake(client, key)
			if err != nil {
				t.Fatal(err)
			}
			if err := s.writeFrame(client, requestLabel, []byte(tc.command)); err != nil {
				t.Fatal(err)
			}
			if tc.reply == "" {
				assertClosed(t, client)
			} else if reply, err := s.readFrame(client, responseLabel); err != nil || string(reply) != tc.reply {
				t.Fatalf("reply %q, want %q, err %v", reply, tc.reply, err)
			}
			if got := <-done; got != tc.event {
				t.Fatalf("event %q, want %q", got, tc.event)
			}
		})
	}
}

func TestAbstractSocketPeerCredentials(t *testing.T) {
	uid := os.Geteuid()
	listener, err := net.Listen("unix", defaultAddr)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	conn, err := net.DialTimeout("unix", defaultAddr, testLimit)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	accepted, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer accepted.Close()
	if identifyClient(accepted, uid, true) != roleDenied {
		t.Fatal("paired mode accepted Unix socket")
	}
	if got, want := identifyClient(accepted, uid, false), roleForUID(uid, uint32(uid)); got != want {
		t.Fatalf("kernel peer identity role %d, want %d", got, want)
	}
	if trustedServer(conn, uid+1) {
		t.Fatal("mismatched service UID accepted")
	}
	if got, want := trustedServer(conn, uid), uid != 0 && uid != cloneUID; got != want {
		t.Fatalf("service verification %t, want %t", got, want)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	key := fixtureSession().key
	events := make(chan string, 1)
	done := make(chan error, 1)
	go func() {
		done <- serve(ctx, listener, key, testLimit, 8, false, func(s string) { events <- s })
	}()
	err = probe(ctx, defaultAddr, key, testLimit)
	cancel()
	select {
	case serveErr := <-done:
		if serveErr != nil {
			t.Fatal(serveErr)
		}
	case <-time.After(testLimit):
		t.Fatal("socket server did not shut down")
	}
	if uid == 0 || uid == cloneUID {
		if err == nil {
			t.Fatal("invalid daemon UID accepted")
		}
		return
	}
	if err != nil {
		t.Fatal(err)
	}
	awaitEvent(t, events, "ping")
}
