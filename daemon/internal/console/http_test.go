package console

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

const (
	testHost = "192.0.2.23:38444"
	baseURL  = "https://" + testHost
)

type stub struct {
	*ledger.Store
	b                       model.Binding
	sends, searches, probes int
	last                    model.ActionRequest
	client, checked         string
}

func (a *stub) Status() model.Status {
	return model.Status{Service: "ready", Hook: "ready", Binding: &a.b, WeChatBuild: 3240, PowerLease: "registered"}
}
func (a *stub) Capabilities() []model.Capability {
	return []model.Capability{{Name: "text", Direction: "send", Enabled: true}}
}
func (a *stub) Submit(client, key string, req model.ActionRequest) (model.Action, bool, error) {
	a.sends++
	a.last, a.client = req, client
	return a.Store.Submit(client, key, req)
}
func (a *stub) Reconcile(client string, b model.Binding, id string) (model.Action, error) {
	a.probes++
	a.client, a.checked = client, id
	w, err := a.LookupReconcile(client, b, id)
	return w.Action, err
}
func (a *stub) Directory(_ context.Context, client string, b model.Binding, room, q, cursor string, limit int) (model.DirectoryPage, error) {
	a.searches++
	if b != a.b || client != model.NativeClient || limit > 25 {
		return model.DirectoryPage{}, model.ErrForbidden
	}
	if cursor != "" {
		return model.DirectoryPage{}, model.ErrGap
	}
	return model.DirectoryPage{Binding: b, Items: []model.Contact{{Target: model.Target{ID: "wxid_secret", Type: "contact"}}}}, nil
}

type fixture struct {
	h      http.Handler
	cfg    Config
	a      *stub
	cookie *http.Cookie
	csrf   string
}

func setup(t *testing.T) *fixture {
	t.Helper()
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	db, err := ledger.Open(filepath.Join(dir, "ledger.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	b, err := db.Bind("private-installation", "private-account")
	if err != nil {
		t.Fatal(err)
	}
	m, err := media.Open(filepath.Join(dir, "media"))
	if err != nil {
		t.Fatal(err)
	}
	f := &fixture{a: &stub{Store: db, b: b}, cfg: Config{DataDir: dir, Version: "fixture", Host: testHost, NativePaired: true, Media: m}}
	f.restart(t)
	return f
}

func (f *fixture) restart(t *testing.T) {
	t.Helper()
	h, err := New(f.a, f.cfg)
	if err != nil {
		t.Fatal(err)
	}
	f.h = h
}

func (f *fixture) request(path, body string) *http.Request {
	method := "GET"
	if body != "" {
		method = "POST"
	}
	r := httptest.NewRequest(method, baseURL+path, strings.NewReader(body))
	if body != "" {
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Origin", baseURL)
		if f.csrf != "" {
			r.Header.Set("X-CSRF-Token", f.csrf)
		}
	}
	if f.cookie != nil {
		r.AddCookie(f.cookie)
	}
	return r
}

func (f *fixture) do(t *testing.T, r *http.Request, want int) *httptest.ResponseRecorder {
	t.Helper()
	w := httptest.NewRecorder()
	f.h.ServeHTTP(w, r)
	if w.Code != want {
		t.Fatalf("%s %s status %d, want %d", r.Method, r.URL.Path, w.Code, want)
	}
	if w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("Content-Security-Policy") == "" {
		t.Fatal("unsafe response headers")
	}
	return w
}

func (f *fixture) send(t *testing.T, path, body string, want int) string {
	t.Helper()
	return f.do(t, f.request(path, body), want).Body.String()
}

func (f *fixture) issue(t *testing.T) string {
	t.Helper()
	code := strings.Repeat("a", 32)
	if err := os.WriteFile(filepath.Join(f.cfg.DataDir, "console.code"), []byte(code+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return `{"code":"` + code + `"}`
}

func (f *fixture) pair(t *testing.T) {
	t.Helper()
	w := f.do(t, f.request("/api/login", f.issue(t)), 200)
	cookies := w.Result().Cookies()
	var l login
	if len(cookies) != 1 || json.Unmarshal(w.Body.Bytes(), &l) != nil || !hexValue(l.CSRF, 64) || time.Until(l.Expires) < 6*24*time.Hour {
		t.Fatal("invalid login")
	}
	f.cookie, f.csrf = cookies[0], l.CSRF
	if c := f.cookie; !c.Secure || !c.HttpOnly || c.SameSite != http.SameSiteStrictMode || c.Path != "/" || c.Domain != "" || c.MaxAge <= 0 {
		t.Fatal("unsafe cookie")
	}
	if _, err := os.Lstat(filepath.Join(f.cfg.DataDir, "console.code")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("one-time code not consumed")
	}
}

func TestBrowserBoundariesAndPersistentRevocation(t *testing.T) {
	f := setup(t)
	for _, path := range []string{"/", "/app.css", "/app.js"} {
		f.send(t, path, "", 200)
	}
	for _, path := range []string{"/v1/actions", "/console.code", "/static/", "/../console.sessions"} {
		f.send(t, path, "", 404)
	}
	f.send(t, "/api/session", "", 401)
	f.send(t, "/api/login?code=invalid", "{}", 400)
	for _, change := range []func(*http.Request){
		func(r *http.Request) { r.TLS = nil },
		func(r *http.Request) { r.Host = "other.invalid:38444" },
		func(r *http.Request) { r.Header.Del("Origin") },
		func(r *http.Request) { r.Header.Add("Origin", baseURL) },
		func(r *http.Request) { r.Header.Set("Origin", "https://other.invalid") },
	} {
		r := f.request("/api/login", "{}")
		change(r)
		f.do(t, r, 403)
	}
	for _, path := range []string{"/", "/api/session"} {
		r := f.request(path, "")
		r.Header.Set("Sec-Fetch-Mode", "navigate")
		r.Header.Set("Sec-Fetch-Dest", "document")
		r.Header.Set("Sec-Fetch-Site", "cross-site")
		if path == "/" {
			f.do(t, r, 200)
		} else {
			f.do(t, r, 403)
		}
	}
	f.pair(t)
	f.send(t, "/api/login", `{"code":"`+strings.Repeat("a", 32)+`"}`, 401)
	data, _, err := privateRead(filepath.Join(f.cfg.DataDir, "console.sessions"), 16<<10)
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{f.cookie.Value, f.csrf, f.a.b.AccountID, f.a.b.LedgerID, f.a.b.InstallationID} {
		if strings.Contains(string(data), secret) {
			t.Fatal("session secret stored in plaintext")
		}
	}
	f.restart(t)
	if !strings.Contains(f.send(t, "/api/session", "", 200), f.csrf) {
		t.Fatal("session did not survive restart")
	}
	r := f.request("/api/logout", "{}")
	r.Header.Del("X-CSRF-Token")
	f.do(t, r, 403)
	r = f.request("/api/logout", "{}")
	r.Header.Add("X-CSRF-Token", f.csrf)
	f.do(t, r, 403)
	w := f.do(t, f.request("/api/logout", "{}"), 200)
	if cookies := w.Result().Cookies(); len(cookies) != 1 || cookies[0].MaxAge >= 0 {
		t.Fatal("cookie not cleared")
	}
	f.restart(t)
	f.send(t, "/api/session", "", 401)
}

func TestPairingCodeSecurity(t *testing.T) {
	f := setup(t)
	body := f.issue(t)
	path := filepath.Join(f.cfg.DataDir, "console.code")
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	f.send(t, "/api/login", body, 401)
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatal(err)
	}
	old := time.Now().Add(-11 * time.Minute)
	if err := os.Chtimes(path, old, old); err != nil {
		t.Fatal(err)
	}
	f.send(t, "/api/login", body, 401)
	if err := os.Rename(path, path+".other"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(path+".other", path); err != nil {
		t.Fatal(err)
	}
	f.send(t, "/api/login", body, 401)
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	f.issue(t)
	if err := os.Link(path, path+".link"); err != nil {
		t.Fatal(err)
	}
	f.send(t, "/api/login", body, 401)
	if err := os.Remove(path + ".link"); err != nil {
		t.Fatal(err)
	}
	f.send(t, "/api/login", `{"code":"wrong"}`, 401)
	f.send(t, "/api/login", body, 429)
}

func TestPairingCodeConsumedOnceAcrossHandlers(t *testing.T) {
	f := setup(t)
	first, body := f.h, f.issue(t)
	f.restart(t)
	var wg sync.WaitGroup
	codes := make(chan int, 2)
	for _, h := range []http.Handler{first, f.h} {
		wg.Add(1)
		go func(h http.Handler) {
			defer wg.Done()
			w := httptest.NewRecorder()
			h.ServeHTTP(w, f.request("/api/login", body))
			codes <- w.Code
		}(h)
	}
	wg.Wait()
	a, b := <-codes, <-codes
	if (a != 200 || b != 401) && (a != 401 || b != 200) {
		t.Fatalf("pairing results %d %d", a, b)
	}
}

func TestViewsAndBindingChange(t *testing.T) {
	f := setup(t)
	f.pair(t)
	for _, path := range []string{"/api/status", "/api/settings", "/api/tasks?filter=all&offset=0", "/api/export", "/api/diagnostics"} {
		body := ""
		if path == "/api/diagnostics" {
			body = "{}"
		}
		data := f.send(t, path, body, 200)
		for _, value := range []string{f.a.b.AccountID, f.a.b.LedgerID, f.a.b.InstallationID, "wxid_secret", f.cookie.Value, f.csrf} {
			if strings.Contains(data, value) {
				t.Fatal("private data in view", path)
			}
		}
	}
	if f.a.sends != 0 || f.a.searches != 0 || f.a.probes != 0 {
		t.Fatal("read-only views triggered a side effect")
	}
	f.send(t, "/api/contacts", `{"q":" "}`, 400)
	f.send(t, "/api/contacts", `{"q":"a","q":"b"}`, 400)
	f.send(t, "/api/contacts", `{"q":"a","cursor":"old"}`, 410)
	data := f.send(t, "/api/contacts", `{"q":"a"}`, 200)
	if !strings.Contains(data, "wxid_secret") || strings.Contains(data, f.a.b.AccountID) {
		t.Fatal("invalid explicit contact response")
	}
	f.send(t, "/api/contacts", `{"room":"1234@chatroom"}`, 200)
	f.send(t, "/api/contacts?q=a", "", 400)
	f.send(t, "/api/tasks?offset=0&offset=5", "", 400)
	f.send(t, "/api/settings", `{"people":[]}`, 400)
	f.send(t, "/api/people", "{}", 404)
	f.send(t, "/api/clients", "{}", 404)
	if _, err := f.a.Rebind(f.a.b.InstallationID, f.a.b.AccountID); err != nil {
		t.Fatal(err)
	}
	f.send(t, "/api/status", "", 401)
	f.send(t, "/api/contacts", `{"q":"a"}`, 401)
}

func TestConstrainedSendAndReadOnlyReconcile(t *testing.T) {
	f := setup(t)
	f.pair(t)
	body := `{"confirm":"filehelper","key":"` + strings.Repeat("c", 32) + `"}`
	f.send(t, "/api/test", strings.ReplaceAll(body, "filehelper", "somebody"), 400)
	f.send(t, "/api/test", strings.Replace(body, "}", `,"text":"custom"}`, 1), 400)
	f.send(t, "/api/settings", `{"allow_test":false,"allow_reconcile":false}`, 200)
	f.restart(t)
	f.send(t, "/api/test", body, 403)
	if f.a.sends != 0 {
		t.Fatal("blocked send was forwarded")
	}
	f.send(t, "/api/settings", `{"allow_test":true,"allow_reconcile":true}`, 200)
	data := f.send(t, "/api/test", body, 200)
	var task ledger.ConsoleTask
	if json.Unmarshal([]byte(data), &task) != nil || task.Target != "filehelper" || task.ID == "" || f.a.last.Target.ID != "filehelper" ||
		f.a.client != "mac-lab" || f.a.last.Content.Text != "WeChat Native · 文件传输助手连通性测试" || strings.Contains(data, f.a.last.Content.Text) {
		t.Fatal("unexpected test action")
	}
	f.send(t, "/api/test", body, 200)
	f.send(t, "/api/test", strings.Replace(body, strings.Repeat("c", 32), strings.Repeat("b", 32), 1), 429)
	if f.a.sends != 1 {
		t.Fatal("non-idempotent test")
	}
	path := "/api/tasks/" + task.ID + "/reconcile"
	f.send(t, path, "{}", 409)
	if _, err := f.a.Prepare(f.a.b); err != nil {
		t.Fatal(err)
	}
	w, err := f.a.Permit(f.a.b, task.ID)
	if err != nil {
		t.Fatal(err)
	}
	report := model.Report{Binding: f.a.b, ActionID: task.ID, Permit: w.Permit, State: "unknown"}
	if _, err := f.a.Report(report); err != nil {
		t.Fatal(err)
	}
	f.send(t, path, "{}", 409)
	report.NativeID = "private-native-id"
	if _, err := f.a.Report(report); err != nil {
		t.Fatal(err)
	}
	f.send(t, path, `{"client":"other"}`, 400)
	f.send(t, "/api/settings", `{"allow_test":true,"allow_reconcile":false}`, 200)
	f.send(t, path, "{}", 403)
	f.send(t, "/api/settings", `{"allow_test":true,"allow_reconcile":true}`, 200)
	data = f.send(t, path, "{}", 200)
	if f.a.sends != 1 || f.a.probes != 1 || f.a.checked != task.ID || f.a.client != "mac-lab" ||
		strings.Contains(data, w.Permit) || strings.Contains(data, report.NativeID) {
		t.Fatal("reconciliation exceeded scope")
	}
}
