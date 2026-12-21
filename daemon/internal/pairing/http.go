package pairing

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

const maxBodyBytes = 4096

type enrollment struct {
	CA       string        `json:"ca_pem"`
	Client   string        `json:"client_pem"`
	Binding  model.Binding `json:"binding"`
	Delivery string        `json:"delivery_key"`
	Cursor   int64         `json:"cursor"`
}

type renewal struct {
	Client string `json:"client_pem"`
}

type resumed struct {
	OK     bool  `json:"ok"`
	Cursor int64 `json:"cursor"`
}

func validLabel(label string) bool {
	if len(label) == 0 || len(label) > 128 || utf8.RuneCountInString(label) > 48 || !utf8.ValidString(label) || strings.TrimSpace(label) != label {
		return false
	}
	for _, r := range label {
		if !unicode.IsPrint(r) || unicode.Is(unicode.Cf, r) || r == utf8.RuneError {
			return false
		}
	}
	return true
}

// controlBody rejects ambiguity such as duplicate JSON keys. Pairing does not
// accept additional fields, null values, content encodings or query parameters.
func controlBody(w http.ResponseWriter, r *http.Request, wanted []string) (map[string]string, error) {
	if r.URL.RawQuery != "" || r.URL.ForceQuery || len(r.Header.Values("Origin")) != 0 ||
		len(r.Header.Values("Content-Type")) != 1 || len(r.Header.Values("Content-Encoding")) != 0 {
		return nil, errInvalid
	}
	mimeType, attrs, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || mimeType != "application/json" {
		return nil, errInvalid
	}
	for name, value := range attrs {
		if name != "charset" || !strings.EqualFold(value, "utf-8") {
			return nil, errInvalid
		}
	}
	// The LAN listener also sets a request limit. Avoid tying up a worker on a
	// slow, unauthenticated upload even when the request headers arrived on time.
	controller := http.NewResponseController(w)
	_ = controller.SetReadDeadline(time.Now().Add(5 * time.Second))
	defer controller.SetReadDeadline(time.Time{})
	b, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxBodyBytes))
	if err != nil || !utf8.Valid(b) {
		return nil, errInvalid
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	token, err := dec.Token()
	if err != nil || token != json.Delim('{') {
		return nil, errInvalid
	}
	got := make(map[string]string)
	for dec.More() {
		token, err = dec.Token()
		name, ok := token.(string)
		if err != nil || !ok {
			return nil, errInvalid
		}
		allow := false
		for _, w := range wanted {
			if name == w {
				allow = true
				break
			}
		}
		if _, exist := got[name]; !allow || exist {
			return nil, errInvalid
		}
		token, err = dec.Token()
		val, ok := token.(string)
		if err != nil || !ok {
			return nil, errInvalid
		}
		got[name] = val
	}
	token, err = dec.Token()
	if err != nil || token != json.Delim('}') || len(got) != len(wanted) {
		return nil, errInvalid
	}
	if _, err = dec.Token(); err != io.EOF {
		return nil, errInvalid
	}
	return got, nil
}

func out(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func reject(w http.ResponseWriter, err error) {
	code := "internal_error"
	status := http.StatusInternalServerError
	switch {
	case errors.Is(err, errUnavailable):
		status, code = http.StatusServiceUnavailable, errUnavailable.Error()
	case errors.Is(err, errToken):
		status, code = http.StatusUnauthorized, errToken.Error()
	case errors.Is(err, errAuth):
		status, code = http.StatusUnauthorized, errAuth.Error()
	case errors.Is(err, errInvalid):
		status, code = http.StatusBadRequest, errInvalid.Error()
	case errors.Is(err, errRate):
		status, code = http.StatusTooManyRequests, errRate.Error()
		w.Header().Set("Retry-After", "60")
	case errors.Is(err, errOtherActive), errors.Is(err, errPairLimit), errors.Is(err, errNotPaused):
		status, code = http.StatusConflict, err.Error()
	}
	out(w, status, map[string]string{"code": code})
}

func tlsLeaf(r *http.Request) *x509.Certificate {
	t := r.TLS
	if t == nil || !t.HandshakeComplete || t.Version != tls.VersionTLS13 || len(t.PeerCertificates) == 0 || len(t.VerifiedChains) == 0 ||
		len(t.VerifiedChains[0]) != 2 || !t.PeerCertificates[0].Equal(t.VerifiedChains[0][0]) {
		return nil
	}
	return t.PeerCertificates[0]
}

func (m *Manager) enroll(body map[string]string) (enrollment, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.now()
	if !now.Before(m.expires) {
		return enrollment{}, errToken
	}
	if now.Sub(m.retrySince) >= retryWindow {
		m.retrySince, m.failed = now, 0
	}
	if m.failed >= maxFailed {
		return enrollment{}, errRate
	}
	hash := sha256.Sum256([]byte(body["token"]))
	if len(body["token"]) > 128 || subtle.ConstantTimeCompare(hash[:], m.codeHash[:]) != 1 {
		m.failed++
		return enrollment{}, errToken
	}
	if !validLabel(body["label"]) {
		m.failed++
		return enrollment{}, errInvalid
	}
	key, err := parseCSR(body["csr_pem"])
	if err != nil {
		m.failed++
		return enrollment{}, err
	}
	b, err := m.current()
	if err != nil || !validBinding(b) || b != m.codeBinding {
		return enrollment{}, errUnavailable
	}
	// A new account cannot inherit credentials from the old account. Only
	// deliberately paused leases for the same binding survive enrollment.
	var keep []lease
	for _, p := range m.state.Paused {
		if p.Binding == b {
			keep = append(keep, p)
		}
	}
	count := len(keep)
	if p := m.state.Pair; p != nil && p.Binding == b {
		count++
	}
	if count >= maxPaired {
		return enrollment{}, errPairLimit
	}
	cursor, err := m.latest(b)
	if err != nil || cursor < 0 {
		return enrollment{}, errUnavailable
	}
	secret := ""
	if m.delivery != nil {
		secret = m.delivery()
	}
	if secret != "" && !secretPattern.MatchString(secret) {
		return enrollment{}, errState
	}
	serial, err := randomBytes(16)
	if err != nil {
		return enrollment{}, err
	}
	id := "wn-" + hex.EncodeToString(serial)
	der, err := x509.MarshalPKIXPublicKey(key)
	if err != nil {
		return enrollment{}, err
	}
	fingerprint := sha256.Sum256(der)
	client, err := m.issuer.makeClient(key, id, now)
	if err != nil {
		return enrollment{}, err
	}
	if newest, err := m.current(); err != nil || newest != b {
		return enrollment{}, errUnavailable
	}
	next := m.state
	next.Superseded = true
	next.Paused = keep
	next.Pair = &lease{ID: id, SPKI: hex.EncodeToString(fingerprint[:]), Label: body["label"], Binding: b, EnrolledAfter: cursor}
	committed, err := m.persistLocked(next)
	if committed {
		m.invalidateTokenLocked()
	}
	if err != nil {
		return enrollment{}, err
	}
	return enrollment{CA: m.issuer.pem, Client: client, Binding: b, Delivery: secret, Cursor: cursor}, nil
}

func (m *Manager) renew(leaf *x509.Certificate) (renewal, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	p, index := m.matchedLocked(leaf)
	if p == nil {
		return renewal{}, errAuth
	}
	public, ok := leaf.PublicKey.(*ecdsa.PublicKey)
	if !ok {
		return renewal{}, errAuth
	}
	cert, err := m.issuer.makeClient(public, p.ID, m.now())
	if err == nil && index < 0 {
		m.lastSeen = m.now()
	}
	return renewal{Client: cert}, err
}

func (m *Manager) remoteRevoke(leaf *x509.Certificate) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	p, index := m.matchedLocked(leaf)
	if p == nil {
		return errAuth
	}
	next := m.state
	if index < 0 {
		next.Pair = nil
	} else {
		next.Paused = removeLease(next.Paused, index)
	}
	_, err := m.persistLocked(next)
	return err
}

func (m *Manager) pause(leaf *x509.Certificate) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	p, index := m.matchedLocked(leaf)
	if p == nil {
		return errAuth
	}
	if index >= 0 {
		return nil // Retry after a dropped response must not affect the active peer.
	}
	next := m.state
	next.Pair = nil
	saved := *p
	saved.ResumeAfter = nil
	next.Paused = append(append([]lease(nil), next.Paused...), saved)
	_, err := m.persistLocked(next)
	return err
}

func removeLease(leases []lease, index int) []lease {
	return append(append([]lease(nil), leases[:index]...), leases[index+1:]...)
}

func (m *Manager) resume(leaf *x509.Certificate) (resumed, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	p, index := m.matchedLocked(leaf)
	if p == nil {
		return resumed{}, errAuth
	}
	if index < 0 {
		if p.ResumeAfter == nil {
			return resumed{}, errNotPaused
		}
		// Recover the original fence on a transport retry. The caller must
		// never lower a cursor it already committed.
		return resumed{OK: true, Cursor: *p.ResumeAfter}, nil
	}
	if m.state.Pair != nil {
		return resumed{}, errOtherActive
	}
	cursor, err := m.acked(p.Binding)
	if err != nil || cursor < 0 {
		return resumed{}, errUnavailable
	}
	// An unacknowledged stream defaults to zero. Preserve the original
	// enrollment boundary so deliberately skipped history never comes back.
	if cursor < p.EnrolledAfter {
		cursor = p.EnrolledAfter
	}
	if b, err := m.current(); err != nil || b != p.Binding {
		return resumed{}, errUnavailable
	}
	next := m.state
	next.Paused = removeLease(next.Paused, index)
	copy := *p
	copy.ResumeAfter = &cursor
	next.Pair = &copy
	if _, err := m.persistLocked(next); err != nil {
		return resumed{}, err
	}
	return resumed{OK: true, Cursor: cursor}, nil
}

func (m *Manager) begin(r *http.Request, leaf *x509.Certificate) (*http.Request, func(), bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.authorizedLocked(leaf) {
		return nil, nil, false
	}
	generation := m.done
	ctx, cancel := context.WithCancel(r.Context())
	deregister := context.AfterFunc(generation, cancel)
	m.active++
	m.lastSeen = m.now()
	finish := func() {
		deregister()
		cancel()
		m.mu.Lock()
		defer m.mu.Unlock()
		if generation == m.done {
			m.active--
			m.lastSeen = m.now()
		}
	}
	return r.WithContext(ctx), finish, true
}

// Handler admits only enrollment before a client certificate is presented.
// Business requests use the existing /v1 handler and its scope checks.
func (m *Manager) Handler(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		if r.TLS == nil || !r.TLS.HandshakeComplete || r.TLS.Version != tls.VersionTLS13 {
			reject(w, errAuth)
			return
		}
		path := r.URL.Path
		leaf := tlsLeaf(r)
		if strings.HasPrefix(path, "/v1/") && next != nil {
			req, done, ok := m.begin(r, leaf)
			if !ok {
				reject(w, errAuth)
				return
			}
			defer done()
			next.ServeHTTP(w, req)
			return
		}
		if r.Method != http.MethodPost || r.URL.RawPath != "" || r.URL.EscapedPath() != path {
			reject(w, errInvalid)
			return
		}
		switch path {
		case "/pair/v1/enroll":
			body, err := controlBody(w, r, []string{"token", "csr_pem", "label"})
			if err != nil {
				reject(w, err)
				return
			}
			data, err := m.enroll(body)
			if err != nil {
				reject(w, err)
				return
			}
			out(w, http.StatusOK, data)
		case "/pair/v1/renew", "/pair/v1/revoke", "/pair/v1/pause", "/pair/v1/resume":
			if leaf == nil {
				reject(w, errAuth)
				return
			}
			if _, err := controlBody(w, r, nil); err != nil {
				reject(w, err)
				return
			}
			switch path {
			case "/pair/v1/renew":
				data, err := m.renew(leaf)
				if err != nil {
					reject(w, err)
					return
				}
				out(w, http.StatusOK, data)
			case "/pair/v1/resume":
				data, err := m.resume(leaf)
				if err != nil {
					reject(w, err)
					return
				}
				out(w, http.StatusOK, data)
			case "/pair/v1/revoke", "/pair/v1/pause":
				change := m.remoteRevoke
				if path == "/pair/v1/pause" {
					change = m.pause
				}
				if err := change(leaf); err != nil {
					reject(w, err)
					return
				}
				out(w, http.StatusOK, map[string]bool{"ok": true})
			}
		default:
			reject(w, errInvalid)
		}
	})
}
