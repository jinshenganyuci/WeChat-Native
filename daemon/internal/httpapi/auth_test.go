package httpapi

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"fmt"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func pin(raw []byte) string {
	return fmt.Sprintf("%x", sha256.Sum256(raw))
}

func TestActiveClientAuthorizationCanRetireOneIdentity(t *testing.T) {
	clock := time.Now()
	native := &x509.Certificate{Raw: []byte("native-fixture"), NotBefore: clock.Add(-time.Hour), NotAfter: clock.Add(time.Hour)}
	mac := &x509.Certificate{Raw: []byte("mac-fixture"), NotBefore: clock.Add(-time.Hour), NotAfter: clock.Add(time.Hour)}
	status := func(h http.Handler, c *x509.Certificate, chain bool) int {
		req := httptest.NewRequest("GET", "https://phone.invalid/v1/status", nil)
		req.TLS = &tls.ConnectionState{Version: tls.VersionTLS13, HandshakeComplete: true,
			PeerCertificates: []*x509.Certificate{c}}
		if chain {
			req.TLS.VerifiedChains = [][]*x509.Certificate{{c}}
		}
		out := httptest.NewRecorder()
		h.ServeHTTP(out, req)
		return out.Code
	}
	switched := false
	legacy, err := New(Config{Backend: &testBackend{}, Clients: map[string]Client{
		pin(native.Raw): {ID: model.NativeClient, Scopes: []string{"status.read"}},
		pin(mac.Raw):    {ID: "mac-fixture", Scopes: []string{"status.read"}},
	}, ClientAllowed: func(c Client) bool { return !switched || c.ID != model.NativeClient }})
	if err != nil {
		t.Fatal(err)
	}
	if status(legacy, native, true) != 200 || status(legacy, mac, true) != 200 {
		t.Fatal("valid legacy certificates denied before switch")
	}
	switched = true
	if status(legacy, native, true) != 401 || status(legacy, mac, true) != 200 {
		t.Fatal("legacy retirement did not isolate native and diagnostic identities")
	}
	live := true
	paired, err := New(Config{Backend: &testBackend{}, Paired: &PairedClient{
		Client:      Client{ID: model.NativeClient, Scopes: []string{"status.read"}},
		Certificate: func(c *x509.Certificate) bool { return live && c == native },
	}})
	if err != nil {
		t.Fatal(err)
	}
	if status(paired, native, true) != 200 || status(paired, native, false) != 401 || status(paired, mac, true) != 401 {
		t.Fatal("managed API did not require the live verified identity")
	}
	live = false
	if status(paired, native, true) != 401 {
		t.Fatal("managed authorization cached retired client")
	}
}

// Establish a real TLS session with a private in-memory CA. A second leaf
// issued by that same CA must still fail the application allowlist.
func TestTLSChainAndPin(t *testing.T) {
	if _, err := TLSConfig(tls.Certificate{}, nil); err == nil {
		t.Fatal("empty credentials accepted")
	}
	now := time.Now()
	var root *x509.Certificate
	var signer ed25519.PrivateKey
	issue := func(serial int64, usage x509.ExtKeyUsage) tls.Certificate {
		t.Helper()
		pub, key, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		template := &x509.Certificate{
			SerialNumber: big.NewInt(serial),
			Subject:      pkix.Name{CommonName: fmt.Sprint("test-", serial)},
			NotBefore:    now.Add(-time.Hour), NotAfter: now.Add(time.Hour),
			BasicConstraintsValid: true, KeyUsage: x509.KeyUsageDigitalSignature,
		}
		if root == nil {
			template.IsCA = true
			template.KeyUsage |= x509.KeyUsageCertSign
			root, signer = template, key
		} else {
			template.ExtKeyUsage = []x509.ExtKeyUsage{usage}
			template.IPAddresses = []net.IP{net.IPv4(127, 0, 0, 1), net.IPv6loopback}
		}
		der, err := x509.CreateCertificate(rand.Reader, template, root, pub, signer)
		if err != nil {
			t.Fatal(err)
		}
		leaf, err := x509.ParseCertificate(der)
		if err != nil {
			t.Fatal(err)
		}
		return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key, Leaf: leaf}
	}
	root = issue(1, x509.ExtKeyUsageAny).Leaf
	pool := x509.NewCertPool()
	pool.AddCert(root)
	server := issue(2, x509.ExtKeyUsageServerAuth)
	allowed := issue(3, x509.ExtKeyUsageClientAuth)
	other := issue(4, x509.ExtKeyUsageClientAuth)
	config, err := TLSConfig(server, pool)
	if err != nil {
		t.Fatal(err)
	}
	if config.MinVersion != tls.VersionTLS13 || config.ClientAuth != tls.RequireAndVerifyClientCert {
		t.Fatal("unsafe transport configuration")
	}
	h, err := New(Config{
		Backend: &testBackend{},
		Clients: map[string]Client{pin(allowed.Leaf.Raw): {ID: "paired", Scopes: []string{"status.read"}}},
	})
	if err != nil {
		t.Fatal(err)
	}
	s := httptest.NewUnstartedServer(h)
	s.TLS = config
	s.StartTLS()
	defer s.Close()
	for _, tc := range []struct {
		name  string
		certs []tls.Certificate
		want  int
	}{
		{"paired", []tls.Certificate{allowed}, 200},
		{"valid chain but unpaired", []tls.Certificate{other}, 401},
		{"no certificate", nil, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr := &http.Transport{TLSClientConfig: &tls.Config{
				MinVersion: tls.VersionTLS13, RootCAs: pool, Certificates: tc.certs,
			}}
			defer tr.CloseIdleConnections()
			c := &http.Client{Transport: tr, Timeout: 5 * time.Second}
			resp, err := c.Get(s.URL + "/v1/status")
			if err != nil {
				if tc.want == 0 {
					return
				}
				t.Fatal(err)
			}
			defer resp.Body.Close()
			if resp.StatusCode != tc.want {
				t.Fatalf("got %d, want %d", resp.StatusCode, tc.want)
			}
		})
	}
}

func TestFailClosed(t *testing.T) {
	b := &testBackend{}
	for _, clients := range []map[string]Client{
		nil,
		{"bad": {ID: "paired", Scopes: []string{"status.read"}}},
		{pin(testRaw): {ID: "paired", Scopes: []string{"*"}}},
		{pin(testRaw): {ID: "paired"}},
	} {
		if _, err := New(Config{Backend: b, Clients: clients}); err == nil {
			t.Fatal("accepted invalid allowlist")
		}
	}
	scopes := []string{"status.read"}
	h, err := New(Config{Backend: b, Clients: map[string]Client{
		pin(testRaw): {ID: "paired", Scopes: scopes},
	}})
	if err != nil {
		t.Fatal(err)
	}
	scopes[0] = "actions.send"
	for _, mutate := range []func(*http.Request){
		func(r *http.Request) { r.TLS = nil },
		func(r *http.Request) { r.TLS.VerifiedChains = nil },
		func(r *http.Request) { r.TLS.HandshakeComplete = false },
		func(r *http.Request) { r.TLS.Version = tls.VersionTLS12 },
		func(r *http.Request) { r.TLS.PeerCertificates[0].NotAfter = time.Now().Add(-time.Second) },
	} {
		r := request("GET", "/v1/status", "")
		mutate(r)
		r.Header.Set("X-Forwarded-Client-Cert", pin(testRaw))
		check(t, h, r, 401, "unauthenticated")
	}
	check(t, h, request("GET", "/v1/status", ""), 200, "")
	check(t, h, request("POST", "/v1/actions", goodAction), 403, "scope_denied")
}
