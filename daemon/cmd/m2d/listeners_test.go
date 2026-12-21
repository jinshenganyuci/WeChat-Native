package main

import (
	"context"
	"crypto/tls"
	"errors"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestLANDoesNotAdvertiseUntilBoundAndRebinds(t *testing.T) {
	var configured, reported endpoint
	configured.set("192.168.24.1")
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	done := make(chan struct{})
	allowBind := make(chan struct{})
	attempted := make(chan string, 20)
	bound := make(chan context.Context, 2)
	go func() {
		defer close(done)
		s := lanService{name: "fixture", port: 38445, advertise: reported.set,
			server: func(ctx context.Context, addr string) (*http.Server, error) {
				bound <- ctx
				tlsConfig := &tls.Config{GetCertificate: func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
					return nil, errors.New("fixture does not accept clients")
				}}
				return newServer(ctx, http.NotFoundHandler(), tlsConfig), nil
			},
		}
		runLANWith(ctx, configured.address, []lanService{s}, 25*time.Millisecond,
			func(ctx context.Context, network, address string) (net.Listener, error) {
				select {
				case attempted <- address:
				default:
				}
				select {
				case <-allowBind:
					return (&net.ListenConfig{}).Listen(ctx, network, "127.0.0.1:0")
				default:
					return nil, errors.New("fixture failed bind")
				}
			})
	}()
	select {
	case addr := <-attempted:
		if addr != "192.168.24.1:38445" || reported.address() != "" {
			t.Fatal("address became visible despite failed bind")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("no attempted bind")
	}
	close(allowBind)
	first := waitBind(t, bound)
	waitAddress(t, reported.address, "192.168.24.1:38445")
	configured.set("192.168.24.2")
	second := waitBind(t, bound)
	waitAddress(t, reported.address, "192.168.24.2:38445")
	if first.Err() == nil || second.Err() != nil {
		t.Fatal("stale listener context not closed")
	}
	configured.set("")
	waitAddress(t, reported.address, "")
	cancel()
	select {
	case <-done:
		if second.Err() == nil {
			t.Fatal("last listener was not closed")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("listener owner failed to stop")
	}
}

func waitBind(t *testing.T, bound <-chan context.Context) context.Context {
	t.Helper()
	select {
	case ctx := <-bound:
		return ctx
	case <-time.After(2 * time.Second):
		t.Fatal("listener never bound")
		return nil
	}
}

func waitAddress(t *testing.T, got func() string, want string) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for got() != want && time.Now().Before(deadline) {
		time.Sleep(2 * time.Millisecond)
	}
	if got() != want {
		t.Fatalf("advertised endpoint = %q, want %q", got(), want)
	}
}
