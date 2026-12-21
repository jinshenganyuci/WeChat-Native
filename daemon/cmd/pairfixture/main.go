//go:build pairfixture

// Command pairfixture provides a fake split-WeChat phone for isolated WebUI tests.
// It refuses public addresses, never sends real messages and is absent without
// the explicit pairfixture build tag.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"mobileprobe/internal/httpapi"
	"mobileprobe/internal/model"
	"mobileprobe/internal/pairing"
)

var binding = model.Binding{LedgerID: "fixture-ledger", InstallationID: "fixture-installation", AccountID: "fixture-clone", Epoch: 1}

const owner = "fixture_admin"

type phone struct {
	mu     sync.Mutex
	people []string
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func (p *phone) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	op := r.Method + " " + r.URL.Path
	if op == "GET /v1/status" {
		reply(w, 200, model.Status{LedgerID: binding.LedgerID, InstallationID: binding.InstallationID, Binding: &binding,
			Service: "ready", Hook: "ready", WeChatBuild: 3240, AdapterID: "fixture-no-wechat"})
		return
	}
	valid := func(name, value string) bool {
		entries := r.Header.Values(name)
		return len(entries) == 1 && entries[0] == value
	}
	if !valid("X-Ledger-Id", binding.LedgerID) || !valid("X-Installation-Id", binding.InstallationID) ||
		!valid("X-Account-Id", binding.AccountID) || !valid("X-Binding-Epoch", "1") {
		reply(w, 409, map[string]string{"code": "binding_mismatch"})
		return
	}
	switch op {
	case "GET /v1/capabilities":
		items := []model.Capability{
			{Name: "text", Direction: "send", Enabled: true}, {Name: "text", Direction: "receive", Enabled: true},
			{Name: "contacts", Direction: "read", Enabled: true},
		}
		reply(w, 200, map[string]any{"binding": binding, "items": items})
	case "GET /v1/contacts":
		query := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("q")))
		items := []model.Contact{}
		const label = "Fixture Admin"
		if strings.Contains(owner, query) || strings.Contains(strings.ToLower(label), query) {
			items = append(items, model.Contact{Target: model.Target{Type: "contact", ID: owner}, Nickname: label, IsFriend: true})
		}
		reply(w, 200, model.DirectoryPage{Binding: binding, Items: items})
	case "GET /v1/people", "PUT /v1/people":
		p.mu.Lock()
		defer p.mu.Unlock()
		if r.Method == http.MethodPut {
			var request struct {
				People []string `json:"people"`
			}
			if httpapi.DecodeJSON(w, r, &request) != nil || request.People == nil ||
				len(request.People) > 1 || len(request.People) == 1 && request.People[0] != owner {
				reply(w, 400, map[string]string{"code": "invalid_request"})
				return
			}
			p.people = request.People
		}
		reply(w, 200, map[string]any{"binding": binding, "people": p.people})
	case "GET /v1/events":
		if r.URL.Query().Get("after") != "0" {
			reply(w, 400, map[string]string{"code": "invalid_request"})
			return
		}
		reply(w, 200, model.EventPage{Binding: binding, Items: []model.Event{}})
	case "POST /v1/events/ack":
		var input struct {
			After *int64 `json:"after"`
		}
		if httpapi.DecodeJSON(w, r, &input) != nil || input.After == nil || *input.After != 0 {
			reply(w, 400, map[string]string{"code": "invalid_request"})
			return
		}
		reply(w, 200, map[string]any{"binding": binding, "after": 0})
	case "GET /v1/events/stream":
		w.Header().Set("Content-Type", "text/event-stream")
		controller := http.NewResponseController(w)
		send := func(s string) bool {
			_ = controller.SetWriteDeadline(time.Now().Add(time.Second))
			defer controller.SetWriteDeadline(time.Time{})
			_, err := io.WriteString(w, s)
			return err == nil && controller.Flush() == nil
		}
		if !send("event: hint\ndata: 0\n\n") {
			return
		}
		tick := time.NewTicker(10 * time.Second)
		defer tick.Stop()
		for {
			select {
			case <-r.Context().Done():
				return
			case <-tick.C:
				if !send(": heartbeat\n\n") {
					return
				}
			}
		}
	default:
		reply(w, 404, map[string]string{"code": "not_found"})
	}
}

func putOnce(path, value string) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, err = f.WriteString(value + "\n")
	if err == nil {
		err = f.Sync()
	}
	cerr := f.Close()
	if err != nil {
		return err
	}
	return cerr
}

type wroteStatus struct {
	http.ResponseWriter
	success bool
}

func (w *wroteStatus) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *wroteStatus) WriteHeader(status int) {
	w.success = status == http.StatusOK
	w.ResponseWriter.WriteHeader(status)
}

func run() error {
	if len(os.Args) != 4 {
		return errors.New("usage: pairfixture PRIVATE_IPV4 PORT PRIVATE_STATE_DIR")
	}
	if _, err := os.Stat("/.dockerenv"); err != nil {
		return errors.New("fixture requires an isolated Docker container")
	}
	ip := net.ParseIP(os.Args[1])
	port, err := strconv.Atoi(os.Args[2])
	if ip == nil || ip.To4() == nil || !ip.IsPrivate() || !strings.Contains(os.Args[1], ".") ||
		err != nil || port < 1024 || port > 65535 || strconv.Itoa(port) != os.Args[2] {
		return errors.New("fixture requires an IPv4 private LAN address and a non-privileged port")
	}
	dir := os.Args[3]
	if !filepath.IsAbs(dir) || filepath.Clean(dir) != dir || dir == "/" {
		return errors.New("fixture requires an explicit private state directory")
	}
	l, err := net.Listen("tcp4", net.JoinHostPort(ip.String(), os.Args[2]))
	if err != nil {
		return errors.New("cannot open fixture listener")
	}
	defer l.Close()
	_, err = os.Lstat(filepath.Join(dir, "identity.json"))
	fresh := errors.Is(err, os.ErrNotExist)
	if err != nil && !fresh {
		return errors.New("cannot access fixture state")
	}
	emptyCursor := func(model.Binding) (int64, error) { return 0, nil }
	m, err := pairing.New(dir, ip.String(), port, func() (model.Binding, error) { return binding, nil }, nil, emptyCursor, emptyCursor)
	if err != nil {
		return errors.New("cannot set up fixture pairing")
	}
	tokenFile := filepath.Join(dir, "single_token")
	issue := func() error {
		if err := os.Remove(tokenFile); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		token, err := m.Issue()
		if err != nil {
			return err
		}
		return putOnce(tokenFile, token)
	}
	if fresh {
		if issue() != nil {
			return errors.New("cannot issue fixture token")
		}
	} else if err := os.Remove(tokenFile); err != nil && !errors.Is(err, os.ErrNotExist) {
		return errors.New("cannot remove stale token")
	}
	next := m.Handler(&phone{people: []string{}})
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	var tokenMu sync.Mutex
	requests := make(chan os.Signal, 1)
	signal.Notify(requests, syscall.SIGHUP)
	defer signal.Stop(requests)
	go func() {
		for {
			select {
			case <-requests:
				tokenMu.Lock()
				if issue() != nil {
					fmt.Fprintln(os.Stderr, "pair_fixture_token_error")
				}
				tokenMu.Unlock()
			case <-ctx.Done():
				return
			}
		}
	}()
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/pair/v1/enroll" {
			next.ServeHTTP(w, r)
			return
		}
		tokenMu.Lock()
		defer tokenMu.Unlock()
		status := &wroteStatus{ResponseWriter: w}
		next.ServeHTTP(status, r)
		if status.success {
			_ = os.Remove(tokenFile)
		}
	})
	server := &http.Server{Handler: handler, TLSConfig: m.TLSConfig(), ReadHeaderTimeout: 3 * time.Second,
		IdleTimeout: 15 * time.Second, MaxHeaderBytes: 4096, BaseContext: func(net.Listener) context.Context { return ctx }}
	go func() {
		<-ctx.Done()
		grace, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = server.Shutdown(grace)
	}()
	fmt.Fprintln(os.Stderr, "pair_fixture_ready")
	if err = server.ServeTLS(l, "", ""); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return errors.New("pair fixture TLS listener failed")
	}
	return nil
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
