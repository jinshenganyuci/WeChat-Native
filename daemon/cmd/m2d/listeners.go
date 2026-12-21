package main

import (
	"context"
	"net"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// endpoint publishes only a listener that has acquired the advertised address.
type endpoint struct {
	mu    sync.RWMutex
	value string
}

func (e *endpoint) address() string {
	e.mu.RLock()
	defer e.mu.RUnlock()
	return e.value
}

func (e *endpoint) set(address string) {
	e.mu.Lock()
	e.value = address
	e.mu.Unlock()
}

type lanService struct {
	name      string
	port      int
	server    func(context.Context, string) (*http.Server, error)
	advertise func(string)
}

type lanListener struct {
	*http.Server
	net.Listener
	cancel context.CancelFunc
	done   chan struct{}
}

func (l *lanListener) stop() {
	l.cancel()
	// Close the raw listener even if ServeTLS has not started or returned a
	// configuration error before taking ownership. Drain handlers by context.
	_ = l.Listener.Close()
	_ = l.Server.Close()
	<-l.done
}

func runLAN(ctx context.Context, host func() string, services []lanService, poll time.Duration) {
	var config net.ListenConfig
	runLANWith(ctx, host, services, poll, config.Listen)
}

// Own all bind state here. Acquiring a LAN address never depends on the
// daemon's IPC or ledger lifetime. A disappearing Wi-Fi address closes stale
// listeners, keep-alives and event streams before advertising a replacement.
func runLANWith(ctx context.Context, host func() string, services []lanService, poll time.Duration,
	listen func(context.Context, string, string) (net.Listener, error),
) {
	active := make([]*lanListener, len(services))
	failed := make([]bool, len(services))
	closeListener := func(i int) {
		if services[i].advertise != nil {
			services[i].advertise("")
		}
		if active[i] != nil {
			active[i].stop()
			active[i] = nil
		}
	}
	closeAll := func() {
		for i := range active {
			closeListener(i)
		}
	}
	defer closeAll()
	tick := time.NewTicker(poll)
	defer tick.Stop()
	var previous string
	for ctx.Err() == nil {
		ip := host()
		if !privateIPv4(ip) {
			ip = ""
		}
		if ip != previous {
			closeAll()
			clear(failed)
			previous = ip
		}
		if ip != "" {
			for i, cfg := range services {
				if active[i] != nil {
					select {
					case <-active[i].done:
						closeListener(i)
					default:
						continue
					}
				}
				addr := net.JoinHostPort(ip, strconv.Itoa(cfg.port))
				raw, err := listen(ctx, "tcp4", addr)
				if err != nil {
					if !failed[i] && ctx.Err() == nil {
						events.Printf("event=https_waiting name=%s", cfg.name)
					}
					failed[i] = true
					continue
				}
				child, cancel := context.WithCancel(ctx)
				server, err := cfg.server(child, addr)
				if err != nil {
					cancel()
					_ = raw.Close()
					if !failed[i] && ctx.Err() == nil {
						events.Printf("event=https_setup_failed name=%s", cfg.name)
					}
					failed[i] = true
					continue
				}
				failed[i] = false
				current := &lanListener{Server: server, Listener: raw, cancel: cancel, done: make(chan struct{})}
				active[i] = current
				if cfg.advertise != nil {
					cfg.advertise(addr)
				}
				events.Printf("event=https_bound console=%t name=%s", cfg.name == "console", cfg.name)
				go func(label string, l *lanListener) {
					defer close(l.done)
					if err := serveTLS(l.Server, l.Listener); err != nil && child.Err() == nil {
						events.Printf("event=https_listener_stopped name=%s", label)
					}
				}(cfg.name, current)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}
