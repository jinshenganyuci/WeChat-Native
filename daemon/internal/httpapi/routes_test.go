package httpapi

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

var testRaw = []byte("paired test certificate")
var binding = model.Binding{LedgerID: "ledger", InstallationID: "installation", AccountID: "account", Epoch: 1}

const goodAction = `{"binding":{"ledger_id":"ledger","installation_id":"installation","account_id":"account","binding_epoch":1},"target":{"type":"contact","id":"filehelper"},"action":"send","content":{"type":"text","text":"hello"},"deadline":"2031-01-01T00:00:00Z"}`

type testBackend struct {
	calls       []string
	err         error
	unbound     bool
	lastRequest model.ActionRequest
}

func (b *testBackend) Status() model.Status {
	s := model.Status{LedgerID: binding.LedgerID, InstallationID: binding.InstallationID, Service: "degraded", Hook: "offline"}
	if !b.unbound {
		s.Binding = &binding
	}
	return s
}
func (b *testBackend) Capabilities() []model.Capability { return nil }
func (b *testBackend) result(name, client, id string) (model.Action, error) {
	b.calls = append(b.calls, name+"/"+client+"/"+id)
	return model.Action{Binding: binding, ActionID: "task", State: "queued", UpdatedAt: time.Now()}, b.err
}
func (b *testBackend) Submit(client, key string, req model.ActionRequest) (model.Action, bool, error) {
	b.lastRequest = req
	a, err := b.result("submit", client, key)
	return a, false, err
}
func (b *testBackend) Get(client string, _ model.Binding, id string) (model.Action, error) {
	return b.result("get", client, id)
}
func (b *testBackend) ByKey(client string, _ model.Binding, key string) (model.Action, error) {
	return b.result("byKey", client, key)
}
func (b *testBackend) Cancel(client string, _ model.Binding, id string) (model.Action, error) {
	return b.result("cancel", client, id)
}
func (b *testBackend) Reconcile(client string, _ model.Binding, id string) (model.Action, error) {
	return b.result("reconcile", client, id)
}
func (b *testBackend) Events(client string, got model.Binding, after int64, limit int) (model.EventPage, error) {
	if got != binding || after != 1 || limit != 2 || client != "paired" {
		return model.EventPage{}, model.ErrInvalid
	}
	b.calls = append(b.calls, "events")
	return model.EventPage{Binding: binding, NextAfter: after}, b.err
}
func (b *testBackend) Range(client string, got model.Binding) (model.CursorRange, error) {
	if got != binding || client != "paired" {
		return model.CursorRange{}, model.ErrBinding
	}
	b.calls = append(b.calls, "range")
	return model.CursorRange{MinAfter: 2, Latest: 9}, nil
}
func (b *testBackend) Ack(client string, got model.Binding, after int64) error {
	if got != binding || client != "paired" || after != 3 {
		return model.ErrInvalid
	}
	b.calls = append(b.calls, "ack")
	return b.err
}

func newTestHandler(t *testing.T, b *testBackend) *handler {
	t.Helper()
	h, err := New(Config{Backend: b, Clients: map[string]Client{
		pin(testRaw): {ID: "paired", Scopes: []string{"status.read", "diagnostics.read", "events.read",
			"actions.send", "actions.read", "media.read", "media.write"}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	return h.(*handler)
}

func request(method, path, body string) *http.Request {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	leaf := &x509.Certificate{Raw: testRaw, NotAfter: time.Now().Add(time.Minute)}
	r.TLS = &tls.ConnectionState{
		HandshakeComplete: true, Version: tls.VersionTLS13,
		PeerCertificates: []*x509.Certificate{leaf}, VerifiedChains: [][]*x509.Certificate{{leaf}},
	}
	if path != "/v1/actions" && path != "/v1/uploads" {
		r.Header.Set("X-Ledger-Id", binding.LedgerID)
		r.Header.Set("X-Installation-Id", binding.InstallationID)
		r.Header.Set("X-Account-Id", binding.AccountID)
		r.Header.Set("X-Binding-Epoch", "1")
	}
	r.Header.Set("Idempotency-Key", "key")
	r.Header.Set("Content-Type", "application/json")
	return r
}

func check(t *testing.T, h http.Handler, req *http.Request, want int, contains string) *httptest.ResponseRecorder {
	t.Helper()
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != want || !strings.Contains(w.Body.String(), contains) {
		t.Fatalf("%s %s got %d %.160s, want %d %q", req.Method, req.URL.Path, w.Code, w.Body.String(), want, contains)
	}
	return w
}

func TestActionRoutes(t *testing.T) {
	b := &testBackend{}
	h := newTestHandler(t, b)
	check(t, h, request("GET", "/v1/status", ""), 200, `"hook":"offline"`)
	check(t, h, request("GET", "/v1/capabilities", ""), 200, `"items":[]`)
	check(t, h, request("POST", "/v1/diagnostics/check", ""), 200, "wechat_not_ready")
	check(t, h, request("POST", "/v1/actions", goodAction), 202, `"action_id":"task"`)
	if b.lastRequest.Binding != binding || b.lastRequest.OfflinePolicy != "reject" || b.lastRequest.Content.Text != "hello" {
		t.Fatal("wrong action envelope")
	}
	check(t, h, request("GET", "/v1/actions/task", ""), 200, "task")
	check(t, h, request("GET", "/v1/actions/by-key", ""), 200, "task")
	check(t, h, request("POST", "/v1/actions/task/cancel", ""), 200, "task")
	check(t, h, request("POST", "/v1/actions/task/reconcile", ""), 200, "task")
	if got := strings.Join(b.calls, " "); got != "submit/paired/key get/paired/task byKey/paired/key cancel/paired/task reconcile/paired/task" {
		t.Fatalf("unexpected dispatch %s", got)
	}
	media := `"type":"native_gif","media_id":"media-1","sha256":"` + strings.Repeat("a", 64) + `"`
	body := strings.Replace(goodAction, `"type":"text","text":"hello"`, media, 1)
	check(t, h, request("POST", "/v1/actions", body), 202, "task")
	if b.lastRequest.Content.Type != "native_gif" || b.lastRequest.Content.MediaID != "media-1" {
		t.Fatal("attachment changed")
	}
	b.err = model.ErrConflict
	check(t, h, request("POST", "/v1/actions", goodAction), 409, "idempotency_conflict")
	b.err = errors.New("private storage error")
	w := check(t, h, request("GET", "/v1/actions/task", ""), 503, "service_not_ready")
	if strings.Contains(w.Body.String(), "private") {
		t.Fatal("internal error leaked")
	}
}

func TestRejectAmbiguousOrUnauthorizedRequests(t *testing.T) {
	b := &testBackend{}
	h := newTestHandler(t, b)
	for _, tc := range []struct {
		from, to string
		status   int
	}{
		{"filehelper", "other", 403}, {"contact", "room", 403},
		{`"ledger"`, `"other"`, 409}, {`"binding_epoch":1`, `"binding_epoch":2`, 409},
		{`"text":"hello"`, `"text":"hello","media_id":""`, 422},
		{`"text":"hello"`, `"text":"hello","mentions":[]`, 400},
		{`"text":"hello"`, `"text":"hello","te\u0078t":"x"`, 400},
		{`"text":"hello"`, `"Text":"hello"`, 400},
		{`"text":"hello"`, `"text":null`, 400},
		{`"action":`, `"unknown":false,"action":`, 400},
		{`"deadline":`, `"offline_policy":"","deadline":`, 400},
		{"hello", strings.Repeat("x", maxJSONBytes), 413},
	} {
		body := strings.Replace(goodAction, tc.from, tc.to, 1)
		check(t, h, request("POST", "/v1/actions", body), tc.status, "")
	}
	check(t, h, request("POST", "/v1/actions", goodAction+" {}"), 400, "invalid_request")
	for _, name := range []string{"Content-Type", "Idempotency-Key", "X-Binding-Epoch"} {
		r := request("POST", "/v1/actions", goodAction)
		r.Header.Add(name, "1")
		check(t, h, r, 400, "invalid_request")
	}
	for _, name := range []string{"X-Account-Id", "X-Installation-Id", "X-Ledger-Id", "X-Binding-Epoch"} {
		r := request("GET", "/v1/actions/task", "")
		r.Header.Add(name, "1")
		check(t, h, r, 400, "invalid_request")
		r.Header.Del(name)
		check(t, h, r, 400, "invalid_request")
	}
	b.unbound = true
	check(t, h, request("GET", "/v1/actions/task", ""), 503, "identity_unverified")
	if len(b.calls) != 0 {
		t.Fatalf("unauthorized backend access %v", b.calls)
	}
}

func TestEventsCursorStreamAndExplicitAck(t *testing.T) {
	b := &testBackend{}
	h := newTestHandler(t, b)
	for _, q := range []string{"", "after=-1", "after=1&limit=201", "after=1&after=2", "after=1&x=1"} {
		check(t, h, request("GET", "/v1/events?"+q, ""), 400, "invalid_request")
	}
	check(t, h, request("GET", "/v1/events?after=1&limit=2", ""), 200, `"next_after":1`)
	b.err = model.ErrGap
	check(t, h, request("GET", "/v1/events?after=1&limit=2", ""), 410, `"min_after":2,"latest":9`)
	b.err = nil
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	r := request("GET", "/v1/events/stream", "").WithContext(ctx)
	w := check(t, h, r, 200, "event: hint\ndata: 9\n\n")
	if !w.Flushed || w.Header().Get("Content-Type") != "text/event-stream" || strings.Contains(w.Body.String(), "account") {
		t.Fatal("stream must flush sequence hints only")
	}
	check(t, h, request("POST", "/v1/events/ack", "{}"), 400, "invalid_request")
	check(t, h, request("POST", "/v1/events/ack", `{"after":3}`), 200, `"after":3`)
	if got := strings.Join(b.calls, " "); got != "events events range range ack" {
		t.Fatalf("unexpected cursor operations %s", got)
	}
}

func TestMediaDelegation(t *testing.T) {
	h := newTestHandler(t, &testBackend{})
	check(t, h, request("GET", "/v1/media/item", ""), 503, "service_not_ready")
	calls := 0
	h.media = func(w http.ResponseWriter, r *http.Request, client string, got model.Binding) {
		if client != "paired" || got != binding {
			t.Error("incorrect trusted media context")
		}
		calls++
		w.WriteHeader(204)
	}
	check(t, h, request("GET", "/v1/media/item", ""), 204, "")
	check(t, h, request("PATCH", "/v1/uploads/item", "payload"), 204, "")
	check(t, h, request("POST", "/v1/uploads/item/complete", ""), 204, "")
	check(t, h, request("GET", "/v1/media/../item", ""), 404, "not_found")
	check(t, h, request("GET", "/v1/media/%2e%2e", ""), 404, "not_found")
	r := request("HEAD", "/v1/uploads/item", "")
	r.Header.Set("X-Account-Id", "other")
	w := check(t, h, r, 409, "")
	if w.Body.Len() != 0 || w.Header().Get("X-Error-Code") != "binding_mismatch" {
		t.Fatal("HEAD must communicate errors only in headers")
	}
	if calls != 3 {
		t.Fatal("media route escaped authentication or binding")
	}
}
