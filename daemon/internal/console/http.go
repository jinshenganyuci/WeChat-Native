// Package console serves only local operator views on a separate TLS listener.
// Browser cookies are never regular mTLS clients and cannot proxy /v1 calls.
package console

import (
	"context"
	"crypto/subtle"
	"embed"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"mobileprobe/internal/httpapi"
	"mobileprobe/internal/ledger"
	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

//go:embed static
var files embed.FS

type Config struct {
	Host, DataDir, Version string
	NativePaired           bool
	Media                  *media.Store
}

type Backend interface {
	Current() (model.Binding, error)
	Status() model.Status
	Capabilities() []model.Capability
	ByKey(string, model.Binding, string) (model.Action, error)
	Submit(string, string, model.ActionRequest) (model.Action, bool, error)
	Reconcile(string, model.Binding, string) (model.Action, error)
	Directory(context.Context, string, model.Binding, string, string, string, int) (model.DirectoryPage, error)
	ConsoleSnapshot(model.Binding) (ledger.ConsoleSummary, error)
	ConsoleTasks(model.Binding, string, int, int) (ledger.ConsolePage, error)
	ConsoleTask(model.Binding, string) (ledger.ConsoleTask, error)
}

type handler struct {
	api                                    Backend
	cfg                                    Config
	actionMu                               sync.Mutex
	bindingMu                              sync.Mutex
	bound                                  model.Binding
	changed                                time.Time
	logins, reads, searches, tests, checks window
}

// Global windows avoid trusting forwarded addresses or allocating per-peer
// state. The test budget is charged only for fresh sends, never for replay.
type window struct {
	mu    sync.Mutex
	until time.Time
	n     int
}

func (w *window) allow(n int, d time.Duration) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	now := time.Now()
	if !now.Before(w.until) {
		w.n, w.until = 0, now.Add(d)
	}
	if w.n >= n {
		return false
	}
	w.n++
	return true
}

func New(api Backend, cfg Config) (http.Handler, error) {
	host, port, err := net.SplitHostPort(cfg.Host)
	p, portErr := strconv.Atoi(port)
	if err != nil || portErr != nil || p < 1 || p > 65535 || net.ParseIP(host) == nil ||
		api == nil || cfg.Media == nil || !filepath.IsAbs(cfg.DataDir) || cfg.Version == "" {
		return nil, model.ErrInvalid
	}
	info, err := os.Lstat(cfg.DataDir)
	if err != nil || !info.IsDir() || info.Mode().Perm() != 0700 {
		return nil, errStorage
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || int(st.Uid) != os.Geteuid() || int(st.Gid) != os.Getegid() {
		return nil, errStorage
	}
	b, err := api.Current()
	if err != nil {
		return nil, err
	}
	return &handler{api: api, cfg: cfg, bound: b}, nil
}

func (h *handler) binding() (model.Binding, error) {
	h.bindingMu.Lock()
	defer h.bindingMu.Unlock()
	b, err := h.api.Current()
	if err != nil {
		return b, err
	}
	if b.AccountID == "" || b.LedgerID == "" || b.InstallationID == "" || b.Epoch < 1 {
		return b, model.ErrBinding
	}
	if b != h.bound {
		if h.bound.Epoch > 0 {
			h.changed = time.Now()
		}
		h.bound = b
	}
	return b, nil
}

func (h *handler) changedBefore(b model.Binding, issued time.Time) bool {
	h.bindingMu.Lock()
	defer h.bindingMu.Unlock()
	return h.bound != b || issued.Before(h.changed)
}

var (
	errDisabled  = errors.New("feature_disabled")
	errRate      = errors.New("rate_limited")
	errReconcile = errors.New("not_reconcilable")
)

func failure(w http.ResponseWriter, err error) {
	status, code := 503, "service_not_ready"
	switch {
	case errors.Is(err, errSession), errors.Is(err, errCode):
		status, code = 401, err.Error()
	case errors.Is(err, model.ErrInvalid):
		status, code = 400, "invalid_request"
	case errors.Is(err, model.ErrForbidden):
		status, code = 403, "forbidden"
	case errors.Is(err, errDisabled):
		status, code = 403, "feature_disabled"
	case errors.Is(err, model.ErrNotFound):
		status, code = 404, "not_found"
	case errors.Is(err, model.ErrConflict):
		status, code = 409, "idempotency_conflict"
	case errors.Is(err, errReconcile):
		status, code = 409, "not_reconcilable"
	case errors.Is(err, model.ErrGap), errors.Is(err, model.ErrExpired):
		status, code = 410, "cursor_expired"
	case errors.Is(err, model.ErrFull), errors.Is(err, errRate):
		status, code = 429, "rate_limited"
	case errors.Is(err, model.ErrBinding):
		code = "identity_unverified"
	case errors.Is(err, model.ErrOffline):
		code = "wechat_not_ready"
	}
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"code": code})
}

func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	hdr := w.Header()
	hdr.Set("Content-Type", "application/json; charset=utf-8")
	hdr.Set("Cache-Control", "no-store")
	hdr.Set("X-Content-Type-Options", "nosniff")
	hdr.Set("Referrer-Policy", "no-referrer")
	hdr.Set("X-Frame-Options", "DENY")
	hdr.Set("Cross-Origin-Resource-Policy", "same-origin")
	hdr.Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
	origins := r.Header.Values("Origin")
	sites := r.Header.Values("Sec-Fetch-Site")
	// A link from the deployment report can open the empty shell. Never
	// extend this navigation exception to credentials or API requests.
	shell := r.Method == "GET" && r.URL.Path == "/" && r.URL.RawQuery == "" && !r.URL.ForceQuery &&
		r.ContentLength == 0 && len(r.TransferEncoding) == 0 &&
		r.Header.Get("Sec-Fetch-Mode") == "navigate" && r.Header.Get("Sec-Fetch-Dest") == "document"
	if r.TLS == nil || r.Host != h.cfg.Host || r.URL.RawPath != "" ||
		((len(origins) != 0 || r.Method == "POST") && (len(origins) != 1 || origins[0] != "https://"+h.cfg.Host)) ||
		(len(sites) != 0 && (len(sites) != 1 || (sites[0] != "same-origin" && !(sites[0] == "none" && r.Method == "GET") && !shell))) {
		failure(w, model.ErrForbidden)
		return
	}
	if (r.URL.RawQuery != "" || r.URL.ForceQuery) && (r.Method != "GET" || r.URL.Path != "/api/tasks") {
		failure(w, model.ErrInvalid)
		return
	}
	if r.Method == "GET" && !strings.HasPrefix(r.URL.Path, "/api/") {
		static(w, r.URL.Path)
		return
	}
	if r.Method != "GET" && r.Method != "POST" {
		failure(w, model.ErrNotFound)
		return
	}
	result, err := h.route(w, r)
	if err != nil {
		failure(w, err)
		return
	}
	if r.URL.Path == "/api/export" {
		hdr.Set("Content-Disposition", `attachment; filename="wechat-native-diagnostics.json"`)
	}
	_ = json.NewEncoder(w).Encode(result)
}

func static(w http.ResponseWriter, path string) {
	var mime string
	switch path {
	case "/", "/index.html":
		path, mime = "/index.html", "text/html"
	case "/app.js":
		mime = "text/javascript"
	case "/app.css":
		mime = "text/css"
	default:
		failure(w, model.ErrNotFound)
		return
	}
	data, err := files.ReadFile("static" + path)
	if err != nil {
		failure(w, model.ErrNotFound)
		return
	}
	w.Header().Set("Content-Type", mime+"; charset=utf-8")
	_, _ = w.Write(data)
}

func decode(w http.ResponseWriter, r *http.Request, dst any) bool {
	r.Body = http.MaxBytesReader(w, r.Body, 4096)
	return httpapi.DecodeJSON(w, r, dst) == nil
}

func (h *handler) route(w http.ResponseWriter, r *http.Request) (any, error) {
	route := r.Method + " " + r.URL.Path
	if route == "POST /api/login" {
		if !h.logins.allow(5, time.Minute) {
			return nil, errRate
		}
		var req struct {
			Code string `json:"code"`
		}
		if !decode(w, r, &req) {
			return nil, model.ErrInvalid
		}
		return h.pair(w, req.Code)
	}
	token := tokenFrom(r)
	if token == "" {
		return nil, errSession
	}
	if r.Method == "POST" {
		vals := r.Header.Values("X-CSRF-Token")
		if len(vals) != 1 || subtle.ConstantTimeCompare([]byte(ticket(token, session{}).CSRF), []byte(vals[0])) != 1 {
			return nil, model.ErrForbidden
		}
		// Serialize login-independent mutations with logout and settings.
		// Directory reads have an IPC timeout, so never hold this lock for one.
		if route != "POST /api/contacts" && route != "POST /api/diagnostics" {
			h.actionMu.Lock()
			defer h.actionMu.Unlock()
		}
	}
	s, b, err := h.load(token)
	if err != nil {
		return nil, err
	}
	if route != "POST /api/logout" && !h.reads.allow(240, time.Minute) {
		return nil, errRate
	}
	switch route {
	case "GET /api/session":
		return ticket(token, s), nil
	case "POST /api/logout":
		if !decode(w, r, &struct{}{}) {
			return nil, model.ErrInvalid
		}
		if err := h.replace(token, s, nil); err != nil {
			return nil, err
		}
		setToken(w, "", time.Unix(1, 0))
		return map[string]bool{"ok": true}, nil
	case "GET /api/status", "POST /api/diagnostics", "GET /api/export":
		if r.Method == "POST" && !decode(w, r, &struct{}{}) {
			return nil, model.ErrInvalid
		}
		return h.status(b, s, route == "GET /api/export")
	case "GET /api/settings", "POST /api/settings":
		if r.Method == "POST" {
			var req struct {
				Test      *bool `json:"allow_test"`
				Reconcile *bool `json:"allow_reconcile"`
			}
			if !decode(w, r, &req) || req.Test == nil || req.Reconcile == nil {
				return nil, model.ErrInvalid
			}
			next := s
			next.AllowTest, next.AllowReconcile = *req.Test, *req.Reconcile
			if err := h.replace(token, s, &next); err != nil {
				return nil, err
			}
			s = next
		}
		return h.settings(b, s)
	case "POST /api/test":
		var req struct {
			Confirm string `json:"confirm"`
			Key     string `json:"key"`
		}
		if !decode(w, r, &req) || req.Confirm != "filehelper" || !hexValue(req.Key, 32) {
			return nil, model.ErrInvalid
		}
		return h.test(b, s, strings.ToLower(req.Key))
	case "POST /api/contacts":
		var req struct {
			Query  string `json:"q"`
			Room   string `json:"room"`
			Cursor string `json:"cursor"`
		}
		if !decode(w, r, &req) || (strings.TrimSpace(req.Query) == "" && req.Room == "") || (req.Room != "" && !model.ValidRoom(req.Room)) {
			return nil, model.ErrInvalid
		}
		if !h.cfg.NativePaired {
			return nil, errDisabled
		}
		if !h.searches.allow(30, time.Minute) {
			return nil, errRate
		}
		page, err := h.api.Directory(r.Context(), model.NativeClient, b, req.Room, strings.TrimSpace(req.Query), req.Cursor, 25)
		if err != nil {
			return nil, err
		}
		if page.Binding != b {
			return nil, model.ErrBinding
		}
		if _, _, err := h.load(token); err != nil {
			return nil, err
		}
		return map[string]any{"items": page.Items, "next_cursor": page.NextCursor}, nil
	case "GET /api/tasks":
		filter, offset, err := pagination(r.URL.RawQuery)
		if err != nil {
			return nil, err
		}
		return h.tasks(b, s, filter, offset, 20)
	}
	id, ok := strings.CutPrefix(r.URL.Path, "/api/tasks/")
	if ok && r.Method == "GET" && hexValue(id, 48) {
		return h.task(b, s, id, false)
	}
	id, reconcile := strings.CutSuffix(id, "/reconcile")
	if ok && reconcile && r.Method == "POST" && hexValue(id, 48) {
		if !decode(w, r, &struct{}{}) {
			return nil, model.ErrInvalid
		}
		return h.task(b, s, id, true)
	}
	return nil, model.ErrNotFound
}

func pagination(raw string) (string, int, error) {
	query, err := url.ParseQuery(raw)
	if err != nil {
		return "", 0, model.ErrInvalid
	}
	filter, offset := "all", 0
	for k, v := range query {
		if len(v) != 1 || v[0] == "" {
			return "", 0, model.ErrInvalid
		}
		switch k {
		case "filter":
			filter = v[0]
		case "offset":
			offset, err = strconv.Atoi(v[0])
			if err != nil || offset < 0 || strconv.Itoa(offset) != v[0] {
				return "", 0, model.ErrInvalid
			}
		default:
			return "", 0, model.ErrInvalid
		}
	}
	return filter, offset, nil
}
