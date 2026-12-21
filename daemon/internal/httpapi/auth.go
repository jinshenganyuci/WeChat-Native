// Package httpapi is the authenticated /v1 transport. A reverse tunnel must
// preserve the TLS connection to the phone, including client authentication.
package httpapi

import (
	"bytes"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"net/http"
	"regexp"
	"time"

	"mobileprobe/internal/model"
)

// Client.ID is stable across deliberate certificate rotation. A caller never
// supplies it in a request. Scopes are exact names, with no wildcard grant.
type Client struct {
	ID     string
	Scopes []string
}

type Config struct {
	Backend model.Backend
	Clients map[string]Client // lower-case SHA-256 hex of leaf certificate DER
	// ClientAllowed is rechecked during long-lived streams, so retiring a
	// pinned identity also stops an already authenticated event stream.
	ClientAllowed func(Client) bool
	// Paired admits a single application identity after the enrollment service
	// validates its currently authorized leaf. Keep it on a separate listener.
	Paired *PairedClient
	// Media receives the original path, trusted client ID and current binding.
	// POST /uploads must validate its JSON binding before writing anything.
	Media func(http.ResponseWriter, *http.Request, string, model.Binding)
	// EventMedia serves event resolution and downloads for the dedicated
	// client with both read scopes. The base handler cannot open event blobs.
	EventMedia func(http.ResponseWriter, *http.Request, string, model.Binding)
}

type PairedClient struct {
	Client      Client
	Certificate func(*x509.Certificate) bool
}

type handler struct {
	backend    model.Backend
	clients    map[string]Client
	allowed    func(Client) bool
	paired     *PairedClient
	media      func(http.ResponseWriter, *http.Request, string, model.Binding)
	eventMedia func(http.ResponseWriter, *http.Request, string, model.Binding)
	streams    chan struct{}
}

var (
	keyPattern  = regexp.MustCompile("^[a-zA-Z0-9._~-]{1,128}$")
	hashPattern = regexp.MustCompile("^[0-9a-f]{64}$")
)

func New(c Config) (http.Handler, error) {
	pinned, enrolled := len(c.Clients) != 0, c.Paired != nil
	if c.Backend == nil || pinned == enrolled {
		return nil, errors.New("backend and one client authorization method required")
	}
	h := &handler{
		backend: c.Backend, media: c.Media, eventMedia: c.EventMedia,
		clients: make(map[string]Client, len(c.Clients)),
		streams: make(chan struct{}, 8),
		allowed: c.ClientAllowed,
	}
	if c.Paired != nil {
		client, err := cloneClient(c.Paired.Client)
		if err != nil || c.Paired.Certificate == nil {
			return nil, errors.New("invalid paired client configuration")
		}
		h.paired = &PairedClient{Client: client, Certificate: c.Paired.Certificate}
	}
	for pin, client := range c.Clients {
		if !hashPattern.MatchString(pin) {
			return nil, errors.New("invalid client configuration")
		}
		cloned, err := cloneClient(client)
		if err != nil {
			return nil, err
		}
		h.clients[pin] = cloned
	}
	return h, nil
}

func cloneClient(client Client) (Client, error) {
	if !keyPattern.MatchString(client.ID) || len(client.Scopes) == 0 {
		return Client{}, errors.New("invalid client configuration")
	}
	for _, scope := range client.Scopes {
		switch scope {
		case "status.read", "contacts.read", "people.manage", "actions.read", "actions.send", "delivery.send",
			"events.read", "media.read", "media.write", "diagnostics.read", "favorites.read", "favorites.write":
		default:
			return Client{}, errors.New("unsupported client scope")
		}
	}
	client.Scopes = append([]string(nil), client.Scopes...)
	return client, nil
}

func TLSConfig(server tls.Certificate, ca *x509.CertPool) (*tls.Config, error) {
	if len(server.Certificate) == 0 || server.PrivateKey == nil || ca == nil || len(ca.Subjects()) == 0 {
		return nil, errors.New("server certificate, key and dedicated client CA required")
	}
	return &tls.Config{
		MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{server},
		ClientAuth: tls.RequireAndVerifyClientCert, ClientCAs: ca.Clone(),
		SessionTicketsDisabled: true,
	}, nil
}

func (h *handler) authenticate(r *http.Request) (Client, bool) {
	state := r.TLS
	if state == nil || !state.HandshakeComplete || state.Version < tls.VersionTLS13 ||
		len(state.PeerCertificates) == 0 || len(state.VerifiedChains) == 0 {
		return Client{}, false
	}
	leaf := state.PeerCertificates[0]
	chain := state.VerifiedChains[0]
	if leaf == nil || len(leaf.Raw) == 0 || len(chain) == 0 || chain[0] == nil ||
		!bytes.Equal(leaf.Raw, chain[0].Raw) {
		return Client{}, false
	}
	// Keep-alive requests and long-lived SSE connections outlive handshakes.
	now := time.Now()
	for _, cert := range chain {
		if cert == nil || now.Before(cert.NotBefore) || !now.Before(cert.NotAfter) {
			return Client{}, false
		}
	}
	var client Client
	var ok bool
	if h.paired != nil {
		client, ok = h.paired.Client, h.paired.Certificate(leaf)
	} else {
		sum := sha256.Sum256(leaf.Raw)
		client, ok = h.clients[hex.EncodeToString(sum[:])]
	}
	if !ok || (h.allowed != nil && !h.allowed(client)) {
		return Client{}, false
	}
	return client, true
}

func (c Client) allows(scope string) bool {
	for _, grant := range c.Scopes {
		if grant == scope {
			return true
		}
	}
	return false
}
