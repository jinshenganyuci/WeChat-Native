package pairing

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

var fakeBinding = model.Binding{LedgerID: "test-ledger", InstallationID: "test-installation", AccountID: "test-account", Epoch: 1}

const fakeDoorPort = 38445

func newTestManager(t *testing.T, dir, host string, current func() (model.Binding, error)) *Manager {
	t.Helper()
	if current == nil {
		current = func() (model.Binding, error) { return fakeBinding, nil }
	}
	m, err := New(dir, host, fakeDoorPort, current, func() string { return strings.Repeat("1", 64) },
		func(model.Binding) (int64, error) { return 4321, nil }, func(model.Binding) (int64, error) { return 0, nil })
	if err != nil {
		t.Fatal("create pairing test manager", err)
	}
	return m
}

func testCSR(t *testing.T, curve elliptic.Curve) (key, csr string) {
	t.Helper()
	pk, err := ecdsa.GenerateKey(curve, rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	key, err = encodeKey(pk)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{}, pk)
	if err != nil {
		t.Fatal(err)
	}
	return key, encodePEM("CERTIFICATE REQUEST", der)
}

func testServer(t *testing.T, m *Manager, next http.Handler) *httptest.Server {
	t.Helper()
	s := httptest.NewUnstartedServer(m.Handler(next))
	// StartTLS inserts httptest's localhost keypair and would mask the phone's
	// GetCertificate callback for IP-based clients with no SNI.
	s.Listener = tls.NewListener(s.Listener, m.TLSConfig())
	s.Start()
	s.URL = "https://" + s.Listener.Addr().String()
	t.Cleanup(s.Close)
	return s
}

func testClient(t *testing.T, cfg *tls.Config) *http.Client {
	t.Helper()
	c := &http.Client{Transport: &http.Transport{TLSClientConfig: cfg}, Timeout: 3 * time.Second}
	t.Cleanup(c.CloseIdleConnections)
	return c
}

func testBootstrap(t *testing.T, token string) *http.Client {
	t.Helper()
	p := strings.Split(token, ".")
	if len(p) != 4 || p[0] != "WN1" || p[1] != "38445" || len(p[2]) != 43 || len(p[3]) != 43 {
		t.Fatal("unexpected token layout")
	}
	return testClient(t, &tls.Config{MinVersion: tls.VersionTLS13, InsecureSkipVerify: true, VerifyConnection: func(s tls.ConnectionState) error {
		got := sha256.Sum256(s.PeerCertificates[0].Raw)
		if base64.RawURLEncoding.EncodeToString(got[:]) != p[2] {
			return errors.New("wrong phone fingerprint")
		}
		return nil
	}})
}

func pairedTLS(t *testing.T, grant enrollment, key string) *tls.Config {
	t.Helper()
	root := x509.NewCertPool()
	if !root.AppendCertsFromPEM([]byte(grant.CA)) {
		t.Fatal("invalid test CA")
	}
	client, err := tls.X509KeyPair([]byte(grant.Client), []byte(key))
	if err != nil {
		t.Fatal(err)
	}
	return &tls.Config{MinVersion: tls.VersionTLS13, RootCAs: root, Certificates: []tls.Certificate{client}}
}

func issue(t *testing.T, m *Manager) string {
	t.Helper()
	token, err := m.Issue()
	if err != nil || token == "" {
		t.Fatal("issue", err)
	}
	return token
}

func enrollBody(t *testing.T, token, csr string) string {
	t.Helper()
	body, err := json.Marshal(map[string]string{"token": token, "csr_pem": csr, "label": "Hermes 测试"})
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

func post(t *testing.T, c *http.Client, url, body string, status int) []byte {
	t.Helper()
	r, err := c.Post(url, "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer r.Body.Close()
	b, err := io.ReadAll(r.Body)
	if err != nil || r.StatusCode != status || r.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("POST status %d, want %d (%v)", r.StatusCode, status, err)
	}
	return b
}

func requireGet(t *testing.T, c *http.Client, url string, status int) {
	t.Helper()
	r, err := c.Get(url)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Body.Close()
	if r.StatusCode != status {
		t.Fatalf("GET status %d, want %d", r.StatusCode, status)
	}
}

func enroll(t *testing.T, c *http.Client, endpoint, token, csr string) enrollment {
	t.Helper()
	raw := post(t, c, endpoint+"/pair/v1/enroll", enrollBody(t, token, csr), 200)
	var grant enrollment
	if json.Unmarshal(raw, &grant) != nil || grant.Binding != fakeBinding || grant.Cursor != 4321 ||
		!secretPattern.MatchString(grant.Delivery) || grant.CA == "" || grant.Client == "" {
		t.Fatal("issued invalid credentials")
	}
	return grant
}

func TestLocalLeaseReadDoesNotAcquireEnrollmentMutex(t *testing.T) {
	binding := fakeBinding
	dir := filepath.Join(t.TempDir(), "pairing")
	m := newTestManager(t, dir, "127.0.0.1", func() (model.Binding, error) { return binding, nil })
	_, csr := testCSR(t, elliptic.P256())
	if _, err := m.enroll(map[string]string{"token": issue(t, m), "csr_pem": csr, "label": "Hermes"}); err != nil {
		t.Fatal(err)
	}
	m.mu.Lock()
	got := make(chan string, 1)
	go func() { got <- m.ActiveLocalLease() }()
	select {
	case id := <-got:
		m.mu.Unlock()
		if id == "" || id != m.state.Pair.ID {
			t.Fatal("unexpected active lease")
		}
	case <-time.After(2 * time.Second):
		m.mu.Unlock()
		t.Fatal("delivery policy blocked behind enrollment")
	}
	binding.Epoch++
	if m.ActiveLocalLease() != "" {
		t.Fatal("accepted a stale ledger binding")
	}
	binding = fakeBinding
	reopened := newTestManager(t, dir, "127.0.0.1", nil)
	if reopened.ActiveLocalLease() != m.state.Pair.ID {
		t.Fatal("persisted lease missing after restart")
	}
	if err := reopened.Revoke(); err != nil || reopened.ActiveLocalLease() != "" {
		t.Fatal("published an already revoked lease", err)
	}
}

func TestActiveLocalBindingRequiresCurrentUnpausedLease(t *testing.T) {
	current := fakeBinding
	m := newTestManager(t, filepath.Join(t.TempDir(), "pairing"), "127.0.0.1", func() (model.Binding, error) {
		return current, nil
	})
	p := lease{ID: "test-lease", Binding: fakeBinding}
	assertUnavailable := func() {
		t.Helper()
		if err := m.WithActiveLocalBinding(func(model.Binding, string) error {
			t.Fatal("exposed an unavailable lease")
			return nil
		}); !errors.Is(err, errUnavailable) {
			t.Fatal("wrong missing lease error", err)
		}
	}
	assertUnavailable()
	m.state.Paused = []lease{p}
	assertUnavailable()
	m.state.Paused, m.state.Pair = nil, &p
	if err := m.WithActiveLocalBinding(func(b model.Binding, id string) error {
		if b != fakeBinding || id != p.ID {
			t.Fatal("wrong active lease")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	current.Epoch++
	assertUnavailable()
}

func TestEnrollmentUsesPinnedTLSAndCredentialReplacement(t *testing.T) {
	m := newTestManager(t, filepath.Join(t.TempDir(), "pairing"), "127.0.0.1", nil)
	s := testServer(t, m, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	token := issue(t, m)
	bootstrap := testBootstrap(t, token)
	requireGet(t, bootstrap, s.URL+"/v1/status", 401)
	post(t, bootstrap, s.URL+"/pair/v1/revoke", "{}", 401)
	key, csr := testCSR(t, elliptic.P256())
	grant := enroll(t, bootstrap, s.URL, token, csr)
	if !m.Superseded() {
		t.Fatal("legacy auth was not retired")
	}
	post(t, bootstrap, s.URL+"/pair/v1/enroll", enrollBody(t, token, csr), 401)
	c := testClient(t, pairedTLS(t, grant, key))
	requireGet(t, c, s.URL+"/v1/status", 204)
	if ok, connected, label := m.Snapshot(); !ok || !connected || label != "Hermes 测试" {
		t.Fatal("pair was not reported as online")
	}
	var newLeaf renewal
	if json.Unmarshal(post(t, c, s.URL+"/pair/v1/renew", "{}", 200), &newLeaf) != nil || newLeaf.Client == grant.Client {
		t.Fatal("certificate was not renewed")
	}
	old := c
	grant.Client = newLeaf.Client
	renewed := testClient(t, pairedTLS(t, grant, key))
	requireGet(t, renewed, s.URL+"/v1/status", 204)
	requireGet(t, old, s.URL+"/v1/status", 204)
	// Re-enrolling the same public key invalidates both leaves from the old lease.
	nextToken := issue(t, m)
	again := enroll(t, bootstrap, s.URL, nextToken, csr)
	requireGet(t, old, s.URL+"/v1/status", 401)
	requireGet(t, renewed, s.URL+"/v1/status", 401)
	post(t, old, s.URL+"/pair/v1/revoke", "{}", 401)
	newest := testClient(t, pairedTLS(t, again, key))
	requireGet(t, newest, s.URL+"/v1/status", 204)
	if string(bytes.TrimSpace(post(t, newest, s.URL+"/pair/v1/revoke", "{}", 200))) != `{"ok":true}` {
		t.Fatal("missing revoke acknowledgment")
	}
	requireGet(t, newest, s.URL+"/v1/status", 401)
	post(t, newest, s.URL+"/pair/v1/renew", "{}", 401)
	if ok, live, _ := m.Snapshot(); ok || live || !m.Superseded() {
		t.Fatal("revoke re-exposed old pairing")
	}
}

func TestTokenLockoutExpiryAndBinding(t *testing.T) {
	b := fakeBinding
	m := newTestManager(t, filepath.Join(t.TempDir(), "pairing"), "127.0.0.1", func() (model.Binding, error) { return b, nil })
	s := testServer(t, m, http.NotFoundHandler())
	now := time.Now()
	// Exercise the explicit expiry timer without wall-clock sleeps.
	m.mu.Lock()
	m.now = func() time.Time { return now }
	m.mu.Unlock()
	advance := func(d time.Duration) { m.mu.Lock(); now = now.Add(d); m.mu.Unlock() }
	first := issue(t, m)
	token := issue(t, m)
	c := testBootstrap(t, token)
	_, csr := testCSR(t, elliptic.P256())
	_, invalidCSR := testCSR(t, elliptic.P384())
	url := s.URL + "/pair/v1/enroll"
	post(t, c, url, enrollBody(t, first, csr), 401)
	post(t, c, url, enrollBody(t, token, invalidCSR), 400)
	for n := 2; n < maxFailed; n++ {
		post(t, c, url, enrollBody(t, first, csr), 401)
	}
	post(t, c, url, enrollBody(t, token, csr), 429)
	advance(time.Minute)
	post(t, c, url, `{"token":"a","token":"b","csr_pem":"bad","label":"Hermes"}`, 400)
	post(t, c, url, strings.Repeat("a", maxBodyBytes+1), 400)
	m.mu.Lock()
	b.Epoch++
	m.mu.Unlock()
	post(t, c, url, enrollBody(t, token, csr), 503)
	m.mu.Lock()
	b.Epoch--
	m.mu.Unlock()
	advance(codeLifetime)
	post(t, c, url, enrollBody(t, token, csr), 401)
	fresh := issue(t, m)
	_ = enroll(t, c, s.URL, fresh, csr)
}

func TestConcurrentTokenConsumptionAndRevokingAStream(t *testing.T) {
	m := newTestManager(t, filepath.Join(t.TempDir(), "pairing"), "127.0.0.1", nil)
	entered := make(chan struct{})
	finished := make(chan struct{})
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(entered)
		<-r.Context().Done()
		close(finished)
	})
	s := testServer(t, m, next)
	token := issue(t, m)
	bootstrap := testBootstrap(t, token)
	key, csr := testCSR(t, elliptic.P256())
	body := enrollBody(t, token, csr)
	type result struct {
		status int
		body   []byte
	}
	results := make(chan result, 2)
	var wg sync.WaitGroup
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			r, err := bootstrap.Post(s.URL+"/pair/v1/enroll", "application/json", strings.NewReader(body))
			if err != nil {
				results <- result{}
				return
			}
			defer r.Body.Close()
			raw, _ := io.ReadAll(r.Body)
			results <- result{r.StatusCode, raw}
		}()
	}
	wg.Wait()
	a, b := <-results, <-results
	if b.status == 200 {
		a, b = b, a
	}
	if a.status != 200 || b.status != 401 {
		t.Fatalf("enrollment statuses %d/%d", a.status, b.status)
	}
	var grant enrollment
	if json.Unmarshal(a.body, &grant) != nil {
		t.Fatal("missing enrolled certificate")
	}
	c := testClient(t, pairedTLS(t, grant, key))
	sent := make(chan struct{})
	go func() {
		defer close(sent)
		if r, err := c.Get(s.URL + "/v1/events/stream"); err == nil {
			r.Body.Close()
		}
	}()
	select {
	case <-entered:
	case <-time.After(2 * time.Second):
		t.Fatal("stream did not start")
	}
	if err := m.Revoke(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-finished:
	case <-time.After(2 * time.Second):
		t.Fatal("revocation left stream open")
	}
	<-sent
	requireGet(t, c, s.URL+"/v1/status", 401)
}

func TestRestartRetainsCredentialsButNeverToken(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pairing")
	m := newTestManager(t, dir, "127.0.0.1", nil)
	s := testServer(t, m, http.NotFoundHandler())
	token := issue(t, m)
	bootstrap := testBootstrap(t, token)
	key, csr := testCSR(t, elliptic.P256())
	grant := enroll(t, bootstrap, s.URL, token, csr)
	unused := issue(t, m)
	raw, err := os.ReadFile(filepath.Join(dir, stateName))
	if err != nil || bytes.Contains(raw, []byte(unused)) || bytes.Contains(raw, []byte(token)) {
		t.Fatal("a token reached the disk")
	}
	m2 := newTestManager(t, dir, "127.0.0.1", nil)
	s2 := testServer(t, m2, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	if m2.issuer.pem != grant.CA || !m2.Superseded() {
		t.Fatal("restart lost identity")
	}
	c := testClient(t, pairedTLS(t, grant, key))
	requireGet(t, c, s2.URL+"/v1/status", 204)
	post(t, testBootstrap(t, unused), s2.URL+"/pair/v1/enroll", enrollBody(t, unused, csr), 401)
	if err := m2.Revoke(); err != nil {
		t.Fatal(err)
	}
	m3 := newTestManager(t, dir, "192.0.2.10", nil)
	if m3.issuer.pem != m2.issuer.pem || m3.server.Leaf.VerifyHostname("192.0.2.10") != nil ||
		m3.server.Leaf.VerifyHostname("127.0.0.1") == nil || !m3.Superseded() {
		t.Fatal("address change lost root trust or the migration flag")
	}
	if ok, _, _ := m3.Snapshot(); ok {
		t.Fatal("revoked credential returned after restart")
	}
	if err := os.Chmod(filepath.Join(dir, stateName), 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := New(dir, "192.0.2.10", fakeDoorPort, m.current, m.delivery, m.latest, m.acked); err == nil {
		t.Fatal("accepted broadly readable private state")
	}
}

func TestServerAutomaticallyRotatesUnderTheSameCA(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pairing")
	m := newTestManager(t, dir, "127.0.0.1", nil)
	now := time.Now().Add(leafLifetime - renewBefore + time.Minute)
	previous := m.server.Leaf
	m.now = func() time.Time { return now }
	next, err := m.TLSConfig().GetCertificate(nil)
	if err != nil || next.Leaf.Equal(previous) || !next.Leaf.NotAfter.After(previous.NotAfter) {
		t.Fatal("server certificate did not rotate")
	}
	root := x509.NewCertPool()
	root.AddCert(m.issuer.cert)
	opts := x509.VerifyOptions{DNSName: "127.0.0.1", Roots: root, CurrentTime: now}
	if _, err := next.Leaf.Verify(opts); err != nil {
		t.Fatal("rotated certificate did not retain the CA", err)
	}
}

func TestChangingAddressKeepsLeaseAndRetiresOldTokens(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pairing")
	m := newTestManager(t, dir, "127.0.0.1", nil)
	s := testServer(t, m, http.NotFoundHandler())
	first := issue(t, m)
	_, csr := testCSR(t, elliptic.P256())
	attempt := testBootstrap(t, first)
	grant := enroll(t, attempt, s.URL, first, csr)
	leaf, err := x509.ParseCertificate(parsePEM(grant.Client, "CERTIFICATE"))
	if err != nil {
		t.Fatal(err)
	}
	stale := issue(t, m)
	if err := m.SetHost("192.0.2.20"); err != nil {
		t.Fatal(err)
	}
	if m.issuer.pem != grant.CA || !m.Authorized(leaf) {
		t.Fatal("address change lost the active client or CA")
	}
	if _, err := m.enroll(map[string]string{"token": stale, "csr_pem": csr, "label": "Hermes"}); !errors.Is(err, errToken) {
		t.Fatal("old-address token did not expire")
	}
	const updatedHost = "198.51.100.3"
	var wg sync.WaitGroup
	for i := 0; i < 6; i++ {
		wg.Add(3)
		go func() {
			defer wg.Done()
			if err := m.SetHost(updatedHost); err != nil {
				t.Error("address update failed")
			}
		}()
		go func() {
			defer wg.Done()
			if _, err := m.Issue(); err != nil {
				t.Error("issue failed")
			}
		}()
		go func() {
			defer wg.Done()
			if !m.Authorized(leaf) {
				t.Error("lost client")
			}
		}()
	}
	wg.Wait()
	got, err := m.TLSConfig().GetCertificate(nil)
	if err != nil || got.Leaf.VerifyHostname(updatedHost) != nil || got.Leaf.VerifyHostname("192.0.2.20") == nil {
		t.Fatal("concurrent address update left a stale certificate")
	}
}

func TestSingleActiveHandoffAndResumeCursor(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pairing")
	b := fakeBinding
	m := newTestManager(t, dir, "127.0.0.1", func() (model.Binding, error) { return b, nil })
	latest, acked := int64(4321), int64(0)
	m.latest = func(got model.Binding) (int64, error) {
		if got != b {
			return 0, model.ErrBinding
		}
		return latest, nil
	}
	m.acked = func(got model.Binding) (int64, error) {
		if got != b {
			return 0, model.ErrBinding
		}
		return acked, nil
	}
	entered, finished := make(chan struct{}), make(chan struct{})
	s := testServer(t, m, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/events/stream" {
			close(entered)
			<-r.Context().Done()
			close(finished)
		}
		w.WriteHeader(204)
	}))
	token := issue(t, m)
	bootstrap := testBootstrap(t, token)
	keyA, csrA := testCSR(t, elliptic.P256())
	a := testClient(t, pairedTLS(t, enroll(t, bootstrap, s.URL, token, csrA), keyA))
	control := func(c *http.Client, path string, status int) []byte {
		return post(t, c, s.URL+"/pair/v1/"+path, "{}", status)
	}
	checkCode := func(body []byte, want string) {
		var got map[string]string
		if json.Unmarshal(body, &got) != nil || got["code"] != want {
			t.Fatal("did not receive the expected error", want)
		}
	}
	checkCursor := func(body []byte, want int64) {
		var got resumed
		if json.Unmarshal(body, &got) != nil || !got.OK || got.Cursor != want {
			t.Fatalf("incorrect resume cursor (want %d)", want)
		}
	}
	control(bootstrap, "pause", 401)
	checkCode(control(a, "resume", 409), "not_paused")
	sent := make(chan struct{})
	go func() {
		defer close(sent)
		if r, err := a.Get(s.URL + "/v1/events/stream"); err == nil {
			r.Body.Close()
		}
	}()
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("stream did not start")
	}
	control(a, "pause", 200)
	select {
	case <-finished:
	case <-time.After(time.Second):
		t.Fatal("pause left stream open")
	}
	<-sent
	if paired, connected, label := m.Snapshot(); !paired || connected || !strings.Contains(label, "已暂停") {
		t.Fatal("app did not report paused pair")
	}
	requireGet(t, a, s.URL+"/v1/status", 401)
	control(a, "renew", 200)
	token = issue(t, m)
	keyB, csrB := testCSR(t, elliptic.P256())
	reply := post(t, bootstrap, s.URL+"/pair/v1/enroll", makeNamedEnrollment(t, token, csrB, "Debian"), 200)
	var grantB enrollment
	if json.Unmarshal(reply, &grantB) != nil {
		t.Fatal("missing second client")
	}
	peerB := testClient(t, pairedTLS(t, grantB, keyB))
	requireGet(t, peerB, s.URL+"/v1/status", 204)
	if _, live, label := m.Snapshot(); !live || !strings.Contains(label, "Debian 已暂停 Hermes") {
		t.Fatal("app did not report both paired instances")
	}
	checkCode(control(a, "resume", 409), "other_active")
	control(a, "pause", 200) // Retry never pauses the other active peer.
	thirdToken := issue(t, m)
	checkCode(post(t, bootstrap, s.URL+"/pair/v1/enroll", enrollBody(t, thirdToken, csrB), 409), "pair_limit")
	requireGet(t, peerB, s.URL+"/v1/status", 204)
	control(peerB, "pause", 200)
	checkCode(post(t, bootstrap, s.URL+"/pair/v1/enroll", enrollBody(t, thirdToken, csrB), 409), "pair_limit")
	requireGet(t, peerB, s.URL+"/v1/status", 401)
	m.mu.Lock()
	b.Epoch++
	m.mu.Unlock()
	control(a, "resume", 401)
	m.mu.Lock()
	b.Epoch--
	latest, acked = 9000, 8642
	m.mu.Unlock()
	checkCursor(control(a, "resume", 200), 8642)
	m.mu.Lock()
	acked++
	m.mu.Unlock()
	checkCursor(control(a, "resume", 200), 8642)
	requireGet(t, a, s.URL+"/v1/status", 204)
	control(peerB, "revoke", 200)
	control(peerB, "renew", 401)
	requireGet(t, a, s.URL+"/v1/status", 204)

	m2 := newTestManager(t, dir, "127.0.0.1", nil)
	other := testServer(t, m2, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	checkCursor(post(t, a, other.URL+"/pair/v1/resume", "{}", 200), 8642)
	post(t, a, other.URL+"/pair/v1/pause", "{}", 200)
	if err := m2.Revoke(); err != nil {
		t.Fatal(err)
	}
	post(t, a, other.URL+"/pair/v1/renew", "{}", 401)
	if paired, _, _ := m2.Snapshot(); paired || !m2.Superseded() {
		t.Fatal("local revoke did not clear paused backup")
	}
}

func TestResumeWithoutAnyAckPreservesEnrollmentBoundaryAfterRestart(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pairing")
	m := newTestManager(t, dir, "127.0.0.1", nil)
	s := testServer(t, m, http.NotFoundHandler())
	token := issue(t, m)
	bootstrap := testBootstrap(t, token)
	key, csr := testCSR(t, elliptic.P256())
	grant := enroll(t, bootstrap, s.URL, token, csr)
	client := testClient(t, pairedTLS(t, grant, key))
	post(t, client, s.URL+"/pair/v1/pause", "{}", 200)
	m2 := newTestManager(t, dir, "127.0.0.1", nil)
	m2.latest = func(model.Binding) (int64, error) { return 8642, nil }
	s2 := testServer(t, m2, http.NotFoundHandler())
	var resumedAfter resumed
	if json.Unmarshal(post(t, client, s2.URL+"/pair/v1/resume", "{}", 200), &resumedAfter) != nil ||
		!resumedAfter.OK || resumedAfter.Cursor != grant.Cursor {
		t.Fatal("resume replayed deliberately skipped history or jumped past unread events")
	}
}

func makeNamedEnrollment(t *testing.T, token, csr, label string) string {
	t.Helper()
	raw, err := json.Marshal(map[string]string{"token": token, "csr_pem": csr, "label": label})
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestBothPausedCanOnlyGrantOneResume(t *testing.T) {
	m := newTestManager(t, filepath.Join(t.TempDir(), "pairing"), "127.0.0.1", nil)
	s := testServer(t, m, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	aToken := issue(t, m)
	bootstrap := testBootstrap(t, aToken)
	aKey, aCSR := testCSR(t, elliptic.P256())
	a := testClient(t, pairedTLS(t, enroll(t, bootstrap, s.URL, aToken, aCSR), aKey))
	post(t, a, s.URL+"/pair/v1/pause", "{}", 200)
	bToken := issue(t, m)
	bKey, bCSR := testCSR(t, elliptic.P256())
	b := testClient(t, pairedTLS(t, enroll(t, bootstrap, s.URL, bToken, bCSR), bKey))
	post(t, b, s.URL+"/pair/v1/pause", "{}", 200)
	statuses := make(chan int, 2)
	for _, c := range []*http.Client{a, b} {
		go func(c *http.Client) {
			resp, err := c.Post(s.URL+"/pair/v1/resume", "application/json", strings.NewReader("{}"))
			if err != nil {
				statuses <- 0
				return
			}
			io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			statuses <- resp.StatusCode
		}(c)
	}
	one, two := <-statuses, <-statuses
	if one+two != 200+409 || one != 200 && two != 200 {
		t.Fatalf("resume statuses were %d/%d", one, two)
	}
	if err := m.Revoke(); err != nil {
		t.Fatal(err)
	}
	requireGet(t, a, s.URL+"/v1/status", 401)
	requireGet(t, b, s.URL+"/v1/status", 401)
}
