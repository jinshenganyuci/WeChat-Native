package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"
)

const testLimit = 2 * time.Second

func serveTest(t *testing.T, timeout time.Duration, limit int) (string, *secret, <-chan string, context.CancelFunc, <-chan error) {
	t.Helper()
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	events := make(chan string, 16)
	key := fixtureSession().key
	go func() {
		done <- serve(ctx, listener, key, timeout, limit, false, func(event string) { events <- event })
		close(done)
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(testLimit):
			t.Error("test server did not shut down")
		}
	})
	return listener.Addr().String(), key, events, cancel, done
}

func dialTest(t *testing.T, addr string) net.Conn {
	t.Helper()
	conn, err := net.DialTimeout("tcp4", addr, testLimit)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	if err := conn.SetDeadline(time.Now().Add(testLimit)); err != nil {
		t.Fatal(err)
	}
	return conn
}

func assertClosed(t *testing.T, conn net.Conn) {
	t.Helper()
	var b [1]byte
	n, err := conn.Read(b[:])
	if n != 0 || err == nil {
		t.Fatal("expected connection to close without response")
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		t.Fatal("peer left connection open")
	}
}

func awaitEvent(t *testing.T, events <-chan string, want string) {
	t.Helper()
	select {
	case got := <-events:
		if got != want {
			t.Fatalf("event %q, want %q", got, want)
		}
	case <-time.After(testLimit):
		t.Fatalf("missing event %q", want)
	}
}

func TestTCPProbeCannotClaimCloneReadiness(t *testing.T) {
	addr, key, events, _, _ := serveTest(t, testLimit, 8)
	if err := probe(context.Background(), addr, key, testLimit); err != nil {
		t.Fatal(err)
	}
	awaitEvent(t, events, "ping")
	conn := dialTest(t, addr)
	s, err := clientHandshake(conn, key)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.writeFrame(conn, requestLabel, []byte("READY 999 3240")); err != nil {
		t.Fatal(err)
	}
	assertClosed(t, conn)
	select {
	case event := <-events:
		t.Fatalf("unexpected TCP event %q", event)
	default:
	}
}

func TestServeRejectsWrongKeyNoEvent(t *testing.T) {
	addr, key, events, _, _ := serveTest(t, testLimit, 8)
	wrong := *key
	wrong[0] ^= 1
	if err := probe(context.Background(), addr, &wrong, testLimit); err == nil {
		t.Fatal("wrong key accepted")
	}
	select {
	case event := <-events:
		t.Fatalf("unauthenticated event %q", event)
	default:
	}
}

func TestServeRejectsInvalidRequests(t *testing.T) {
	for _, tt := range []struct {
		name    string
		payload string
		size    uint32
	}{
		{"invalid user", "READY 0 3240", 0},
		{"invalid build", "READY 999 3239", 0},
		{"unsupported opcode", "UNKNOWN", 0},
		{"no paired request on control TCP", "PAIR_READY 999 3240", 0},
		{"oversize", "", maxPayload + 1},
	} {
		t.Run(tt.name, func(t *testing.T) {
			addr, key, events, _, _ := serveTest(t, testLimit, 8)
			conn := dialTest(t, addr)
			s, err := clientHandshake(conn, key)
			if err != nil {
				t.Fatal(err)
			}
			if tt.payload != "" {
				if err := s.writeFrame(conn, requestLabel, []byte(tt.payload)); err != nil {
					t.Fatal(err)
				}
			} else {
				var header [4]byte
				binary.BigEndian.PutUint32(header[:], tt.size)
				if err := writeAll(conn, header[:]); err != nil {
					t.Fatal(err)
				}
			}
			assertClosed(t, conn)
			select {
			case event := <-events:
				t.Fatalf("event for unsupported input %q", event)
			default:
			}
		})
	}
}

func TestServeRejectsReplay(t *testing.T) {
	addr, key, events, _, _ := serveTest(t, testLimit, 8)
	first := dialTest(t, addr)
	s, err := clientHandshake(first, key)
	if err != nil {
		t.Fatal(err)
	}
	tag := s.tag(clientLabel)
	oldProof := append(append([]byte(nil), s.client[:]...), tag[:]...)
	oldFrame, err := s.encodeFrame(requestLabel, []byte("PING"))
	if err != nil {
		t.Fatal(err)
	}
	if err := writeAll(first, oldFrame); err != nil {
		t.Fatal(err)
	}
	if _, err := s.readFrame(first, responseLabel); err != nil {
		t.Fatal(err)
	}
	awaitEvent(t, events, "ping")
	t.Run("replayed client proof", func(t *testing.T) {
		conn := dialTest(t, addr)
		var next nonce
		if _, err := io.ReadFull(conn, next[:]); err != nil {
			t.Fatal(err)
		}
		if s.server == next {
			t.Fatal("server challenge reused")
		}
		if err := writeAll(conn, oldProof); err != nil {
			t.Fatal(err)
		}
		assertClosed(t, conn)
	})
	t.Run("replayed request", func(t *testing.T) {
		conn := dialTest(t, addr)
		if _, err := clientHandshake(conn, key); err != nil {
			t.Fatal(err)
		}
		if err := writeAll(conn, oldFrame); err != nil {
			t.Fatal(err)
		}
		assertClosed(t, conn)
	})
	select {
	case event := <-events:
		t.Fatalf("event for replay %q", event)
	default:
	}
}

func TestServeClosesStalledConnection(t *testing.T) {
	addr, _, _, _, _ := serveTest(t, 150*time.Millisecond, 8)
	conn := dialTest(t, addr)
	var challenge nonce
	if _, err := io.ReadFull(conn, challenge[:]); err != nil {
		t.Fatal(err)
	}
	assertClosed(t, conn)
}

func TestServeBoundsWorkersAndCancelsStalledConnections(t *testing.T) {
	addr, _, _, cancel, done := serveTest(t, time.Minute, 1)
	first := dialTest(t, addr)
	var challenge nonce
	if _, err := io.ReadFull(first, challenge[:]); err != nil {
		t.Fatal(err)
	}
	second := dialTest(t, addr)
	assertClosed(t, second)
	cancel()
	assertClosed(t, first)
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(testLimit):
		t.Fatal("server did not stop with an active connection")
	}
}

func TestProbeTimesOutWithoutChallenge(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	// The kernel queues the incoming connection, but no handshake is sent.
	key := fixtureSession().key
	ctx, cancel := context.WithTimeout(context.Background(), testLimit)
	defer cancel()
	if err := probe(ctx, listener.Addr().String(), key, 150*time.Millisecond); err == nil {
		t.Fatal("expected the stalled probe to fail")
	}
	if ctx.Err() != nil {
		t.Fatal("probe reached the outer deadline")
	}
}

func TestKeyFileRestrictions(t *testing.T) {
	dir := t.TempDir()
	data := bytes.Repeat([]byte{0x42}, secretSize)
	uid := os.Geteuid()
	for _, tt := range []struct {
		name string
		data []byte
		mode os.FileMode
		uid  int
		ok   bool
	}{
		{"valid", data, 0600, uid, true},
		{"shared", data, 0640, uid, false},
		{"short", data[:secretSize-1], 0600, uid, false},
		{"extra", append(append([]byte(nil), data...), 0), 0600, uid, false},
		{"owner", data, 0600, uid + 1, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			path := filepath.Join(dir, tt.name)
			if err := os.WriteFile(path, tt.data, tt.mode); err != nil {
				t.Fatal(err)
			}
			// A restrictive job umask can remove the group bit under test.
			if err := os.Chmod(path, tt.mode); err != nil {
				t.Fatal(err)
			}
			got, err := loadKey(path, tt.uid)
			if tt.ok {
				if err != nil || !bytes.Equal(got[:], tt.data) {
					t.Fatalf("valid key rejected: %v", err)
				}
				return
			}
			if err == nil {
				t.Fatal("invalid key accepted")
			}
		})
	}
	link := filepath.Join(dir, "link")
	if err := os.Symlink(filepath.Join(dir, "valid"), link); err != nil {
		t.Fatal(err)
	}
	if _, err := loadKey(link, uid); err == nil {
		t.Fatal("symlink accepted")
	}
	hardLink := filepath.Join(dir, "hardlink")
	if err := os.Link(filepath.Join(dir, "valid"), hardLink); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{hardLink, filepath.Join(dir, "valid")} {
		if _, err := loadKey(path, uid); err == nil {
			t.Fatal("multiply linked key accepted")
		}
	}
}

func TestServiceUIDGate(t *testing.T) {
	for _, tc := range []struct {
		platform        string
		real, effective int
		want            bool
	}{
		{"android", 99910048, 99910048, true},
		{"android", 10048, 10048, false},
		{"android", 99910355, 99910355, false},
		{"android", 2000, 2000, false},
		{"android", 0, 99910048, false},
		{"android", 99910048, 0, false},
		{"android", 99910048, 99910049, false},
		{"android", 0, 0, false},
		{"linux", 1000, 1000, true},
		{"linux", 0, 0, false},
		{"linux", 1000, 1001, false},
		{"linux", 99910355, 99910355, false},
		{"other", 99910048, 99910048, false},
	} {
		if got := validServiceUID(tc.platform, tc.real, tc.effective); got != tc.want {
			t.Errorf("%s real %d effective %d got %t, want %t", tc.platform, tc.real, tc.effective, got, tc.want)
		}
	}
}

func TestValidAddrAcceptsOnlyFixedSocketOrNumericLoopback(t *testing.T) {
	if !validAddr("@cc.nanci.hermes.m1.999.v1") || networkFor(defaultAddr) != "unix" || networkFor(tcpControlAddr) != "tcp" {
		t.Fatal("unexpected transport defaults")
	}
	for _, addr := range []string{"@other", "@cc.nanci.hermes.m1.0.v1", defaultAddr + ".bak", "\x00cc.nanci.hermes.m1.999.v1", "/tmp/m1.sock", "unix:@"} {
		if validAddr(addr) {
			t.Errorf("arbitrary socket address accepted: %q", addr)
		}
	}
	for _, addr := range []string{"127.0.0.1:38671", "127.0.0.11:1", "[::1]:65535", "[::ffff:127.0.0.1]:1"} {
		if !validAddr(addr) {
			t.Errorf("valid address rejected: %q", addr)
		}
	}
	for _, addr := range []string{"localhost:38671", "0.0.0.0:38671", "192.168.42.1:38671", "[::]:38671", "[::1%lo]:38671", "127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:+80", "127.0.0.1:http", "127.0.0.1", ":38671"} {
		if validAddr(addr) {
			t.Errorf("invalid address accepted: %q", addr)
		}
	}
}
