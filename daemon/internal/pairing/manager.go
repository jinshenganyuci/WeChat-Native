// Package pairing owns the phone's one-time enrollment and persistent TLS identity.
package pairing

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unicode"

	"mobileprobe/internal/model"
)

const (
	codeLifetime  = 5 * time.Minute
	retryWindow   = time.Minute
	maxFailed     = 12
	recentWindow  = 35 * time.Second
	stateName     = "identity.json"
	maxStateBytes = 32768
	maxPaired     = 2
)

var (
	errUnavailable = errors.New("wechat_not_ready")
	errToken       = errors.New("invalid_token")
	errInvalid     = errors.New("invalid_request")
	errRate        = errors.New("rate_limited")
	errAuth        = errors.New("forbidden")
	errOtherActive = errors.New("other_active")
	errPairLimit   = errors.New("pair_limit")
	errNotPaused   = errors.New("not_paused")
	errState       = errors.New("invalid pairing state")
	idPattern      = regexp.MustCompile("^wn-[0-9a-f]{32}$")
	hostPattern    = regexp.MustCompile("(?i)^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
	secretPattern  = regexp.MustCompile("^[0-9a-f]{64}$")
)

type lease struct {
	ID            string        `json:"id"`
	SPKI          string        `json:"spki"`
	Label         string        `json:"label"`
	Binding       model.Binding `json:"binding"`
	EnrolledAfter int64         `json:"enrolled_after,omitempty"`
	ResumeAfter   *int64        `json:"resume_after,omitempty"`
}

type diskState struct {
	Version    int     `json:"version"`
	CAPEM      string  `json:"ca_pem"`
	CAKey      string  `json:"ca_key"`
	ServerPEM  string  `json:"server_pem"`
	ServerKey  string  `json:"server_key"`
	Host       string  `json:"host"`
	Superseded bool    `json:"superseded"`
	Pair       *lease  `json:"pair,omitempty"` // Active, and the original state field.
	Paused     []lease `json:"paused,omitempty"`
}

// Manager serializes enrollment, rotation and revocation in one private directory.
// current, latest and acked must use the same ledger and cannot call the Manager.
type Manager struct {
	mu                            sync.Mutex
	localLease                    atomic.Pointer[lease]
	dir, host                     string
	port                          int
	current                       func() (model.Binding, error)
	delivery                      func() string
	latest, acked                 func(model.Binding) (int64, error)
	now                           func() time.Time
	state                         diskState
	issuer                        *authority
	server                        *tls.Certificate
	codeHash                      [32]byte
	codeBinding                   model.Binding
	expires, retrySince, lastSeen time.Time
	failed                        int
	active                        int
	done                          context.Context
	stop                          context.CancelFunc
}

// New opens or creates a private pairing identity. host is a bare DNS name or IP
// for the TLS certificate and port is the matching LAN listener advertised in tokens.
// latest is the new lease's starting boundary. acked supplies the shared stream
// watermark when resuming an existing lease.
func New(dir, host string, port int, current func() (model.Binding, error), delivery func() string, latest, acked func(model.Binding) (int64, error)) (*Manager, error) {
	if dir == "" || current == nil || latest == nil || acked == nil || port < 1 || port > 65535 || !validHost(host) {
		return nil, errState
	}
	m := &Manager{dir: dir, host: strings.ToLower(host), port: port, current: current, delivery: delivery, latest: latest, acked: acked, now: time.Now}
	if err := os.Mkdir(dir, 0700); err != nil && !os.IsExist(err) {
		return nil, err
	}
	if info, err := os.Lstat(dir); err != nil || !validDirectory(info) {
		return nil, errState
	}
	s, err := readState(filepath.Join(dir, stateName))
	switch {
	case errors.Is(err, os.ErrNotExist):
		m.issuer, err = makeAuthority(m.now())
		if err != nil {
			return nil, err
		}
		s = diskState{Version: 1, CAPEM: m.issuer.pem, CAKey: m.issuer.keyPEM}
	case err != nil:
		return nil, err
	default:
		m.issuer, err = loadAuthority(s.CAPEM, s.CAKey, m.now())
		if err != nil {
			return nil, err
		}
	}
	m.state = s
	m.localLease.Store(s.Pair)
	m.newContextLocked()
	if s.Host == m.host {
		m.server, err = loadServer(s.ServerPEM, s.ServerKey, m.issuer.cert, m.host)
		if err != nil {
			return nil, err
		}
	}
	if err := m.refreshServerLocked(m.now()); err != nil {
		return nil, err
	}
	return m, nil
}

func validHost(host string) bool {
	if net.ParseIP(host) != nil {
		return true
	}
	return hostPattern.MatchString(host) && !strings.Contains(host, "..")
}

func validDirectory(info os.FileInfo) bool {
	if info == nil || !info.IsDir() || info.Mode().Perm() != 0700 {
		return false
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	return ok && st.Uid == uint32(os.Geteuid())
}

func readState(path string) (diskState, error) {
	var s diskState
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return s, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 || info.Size() <= 0 || info.Size() > maxStateBytes {
		return s, errState
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || st.Uid != uint32(os.Geteuid()) || st.Nlink != 1 {
		return s, errState
	}
	raw, err := io.ReadAll(io.LimitReader(f, maxStateBytes+1))
	if err != nil || int64(len(raw)) != info.Size() {
		return s, errState
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if dec.Decode(&s) != nil || dec.Decode(new(any)) != io.EOF || s.Version != 1 || !validHost(s.Host) || s.ServerPEM == "" || s.ServerKey == "" {
		return s, errState
	}
	if !s.validLeases() {
		return s, errState
	}
	return s, nil
}

func (s diskState) validLeases() bool {
	if len(s.Paused) > maxPaired || s.Pair != nil && len(s.Paused) == maxPaired {
		return false
	}
	seen := make(map[string]bool)
	var b model.Binding
	check := func(p lease) bool {
		if !s.Superseded || seen[p.ID] || !idPattern.MatchString(p.ID) || !secretPattern.MatchString(p.SPKI) ||
			!validLabel(p.Label) || !validBinding(p.Binding) || len(seen) > 0 && b != p.Binding ||
			p.EnrolledAfter < 0 || p.ResumeAfter != nil && *p.ResumeAfter < p.EnrolledAfter {
			return false
		}
		seen[p.ID], b = true, p.Binding
		return true
	}
	if s.Pair != nil && !check(*s.Pair) {
		return false
	}
	for _, p := range s.Paused {
		if p.ResumeAfter != nil || !check(p) {
			return false
		}
	}
	return true
}

// persistLocked reports whether the rename committed even if the final sync fails.
// In-process authorization must observe the new state as soon as it is visible.
func (m *Manager) persistLocked(next diskState) (bool, error) {
	raw, err := json.Marshal(next)
	if err != nil || len(raw) > maxStateBytes || !next.validLeases() {
		return false, errState
	}
	dir, err := os.Open(m.dir)
	if err != nil {
		return false, err
	}
	defer dir.Close()
	f, err := os.CreateTemp(m.dir, ".identity-")
	if err != nil {
		return false, err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(raw)
	if err == nil {
		err = f.Sync()
	}
	cerr := f.Close()
	if err == nil {
		err = cerr
	}
	if err != nil {
		return false, err
	}
	if err = os.Rename(f.Name(), filepath.Join(m.dir, stateName)); err != nil {
		return false, err
	}
	old := m.state.Pair
	// Published leases are immutable. Keep readers outside the enrollment
	// mutex even when refreshing certificates or changing the active client.
	m.localLease.Store(next.Pair)
	m.state = next
	if old != next.Pair {
		m.newContextLocked()
	}
	return true, dir.Sync()
}

func (m *Manager) newContextLocked() {
	if m.stop != nil {
		m.stop()
	}
	m.done, m.stop = context.WithCancel(context.Background())
	m.lastSeen = time.Time{}
	m.active = 0
}

func (m *Manager) refreshServerLocked(now time.Time) error {
	if m.server != nil && !now.Before(m.server.Leaf.NotBefore) &&
		(m.server.Leaf.NotAfter.Sub(now) > renewBefore || (now.Before(m.expires) && m.server.Leaf.NotAfter.After(m.expires))) {
		return nil
	}
	cert, certPEM, keyPEM, err := m.issuer.makeServer(m.host, now)
	if err != nil {
		return err
	}
	next := m.state
	next.Host, next.ServerPEM, next.ServerKey = m.host, certPEM, keyPEM
	saved, err := m.persistLocked(next)
	if saved {
		m.server = cert
	}
	return err
}

// TLSConfig permits a TLS handshake without a client certificate for enrollment.
// Use only with Handler so no uncertified request can reach the business API.
func (m *Manager) TLSConfig() *tls.Config {
	roots := x509.NewCertPool()
	roots.AddCert(m.issuer.cert)
	return &tls.Config{MinVersion: tls.VersionTLS13, ClientAuth: tls.VerifyClientCertIfGiven, ClientCAs: roots, SessionTicketsDisabled: true,
		GetCertificate: func(*tls.ClientHelloInfo) (*tls.Certificate, error) {
			m.mu.Lock()
			defer m.mu.Unlock()
			if err := m.refreshServerLocked(m.now()); err != nil {
				return nil, err
			}
			return m.server, nil
		}}
}

// SetHost updates the authenticated LAN address without replacing the root CA
// or active Hermes client. A token minted for a previous address is discarded.
func (m *Manager) SetHost(host string) error {
	if !validHost(host) {
		return errState
	}
	host = strings.ToLower(host)
	m.mu.Lock()
	defer m.mu.Unlock()
	if host == m.host {
		return nil
	}
	cert, certPEM, keyPEM, err := m.issuer.makeServer(host, m.now())
	if err != nil {
		return err
	}
	next := m.state
	next.Host, next.ServerPEM, next.ServerKey = host, certPEM, keyPEM
	committed, err := m.persistLocked(next)
	if committed {
		m.host, m.server = host, cert
		m.invalidateTokenLocked()
	}
	return err
}

// Issue invalidates any previous token and returns a five-minute one-time token.
// The caller must be a trusted local operator. The token never goes to disk.
func (m *Manager) Issue() (string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	b, err := m.current()
	if err != nil || !validBinding(b) {
		return "", errUnavailable
	}
	now := m.now()
	m.invalidateTokenLocked()
	if err = m.refreshServerLocked(now); err != nil {
		return "", err
	}
	secret, err := randomBytes(32)
	if err != nil {
		return "", err
	}
	defer clear(secret)
	finger := sha256.Sum256(m.server.Leaf.Raw)
	encoding := base64.RawURLEncoding
	token := "WN1." + strconv.Itoa(m.port) + "." + encoding.EncodeToString(finger[:]) + "." + encoding.EncodeToString(secret)
	m.codeHash = sha256.Sum256([]byte(token))
	m.codeBinding = b
	m.expires = now.Add(codeLifetime)
	m.failed, m.retrySince = 0, now
	return token, nil
}

// Revoke clears the token and every paired client and cancels open event streams.
// Once migrated to this protocol, the legacy certificate never regains access.
func (m *Manager) Revoke() error {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.revokeLocked()
}

func (m *Manager) revokeLocked() error {
	m.invalidateTokenLocked()
	if m.state.Pair == nil && len(m.state.Paused) == 0 {
		return nil
	}
	next := m.state
	next.Pair = nil
	next.Paused = nil
	_, err := m.persistLocked(next)
	return err
}

func (m *Manager) invalidateTokenLocked() {
	m.expires = time.Time{}
	m.codeHash = [32]byte{}
	m.codeBinding = model.Binding{}
}

func (m *Manager) Superseded() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.state.Superseded
}

func (m *Manager) Snapshot() (paired, connected bool, label string) {
	paired, connected, label, _ = m.LocalSnapshot()
	return
}

// LocalSnapshot includes the lease shown to the user so that a separate
// consent query cannot silently target a pairing with a different label.
// The opaque lease ID stays inside the daemon.
func (m *Manager) LocalSnapshot() (paired, connected bool, label, id string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	p, paused := m.state.Pair, m.state.Paused
	if p == nil {
		switch len(paused) {
		case 0:
			return false, false, "", ""
		case 1:
			return true, false, "已暂停 " + wireLabel(paused[0].Label, 28), ""
		default:
			return true, false, "已暂停 " + wireLabel(paused[0].Label, 12) + " 和 " + wireLabel(paused[1].Label, 12), ""
		}
	}
	b, err := m.current()
	recent := !m.lastSeen.IsZero() && m.now().Sub(m.lastSeen) < recentWindow
	label = wireLabel(p.Label, 32)
	if len(paused) > 0 {
		label = wireLabel(p.Label, 15) + " 已暂停 " + wireLabel(paused[0].Label, 12)
	}
	return true, err == nil && p.Binding == b && (m.active > 0 || recent), label, p.ID
}

// ActiveLocalLease is safe inside a bridge operation. Never take m.mu here:
// enrollment holds it while consulting the bridge for stream boundaries.
func (m *Manager) ActiveLocalLease() string {
	if m == nil {
		return ""
	}
	p := m.localLease.Load()
	if p == nil {
		return ""
	}
	current, err := m.current()
	if err != nil || current != p.Binding || p != m.localLease.Load() {
		return ""
	}
	return p.ID
}

// WithActiveLocalBinding identifies the current active lease without depending
// on network presence. The callback must not call Manager methods. Holding the
// mutex through the callback fences a local consent change against re-pairing.
func (m *Manager) WithActiveLocalBinding(apply func(model.Binding, string) error) error {
	if m == nil {
		return errUnavailable
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	binding, err := m.current()
	p := m.state.Pair
	if err != nil || p == nil || p.Binding != binding {
		return errUnavailable
	}
	return apply(binding, p.ID)
}

// Keep the local Android wire contract's 32 UTF-16 units and allowed alphabet.
func wireLabel(label string, limit int) string {
	var safe strings.Builder
	for _, r := range label {
		if !unicode.IsLetter(r) && !unicode.IsNumber(r) && !strings.ContainsRune(" ._-", r) {
			continue
		}
		units := 1
		if r > 0xffff {
			units++
		}
		if limit < units {
			break
		}
		safe.WriteRune(r)
		limit -= units
	}
	if v := strings.TrimSpace(safe.String()); v != "" && !strings.HasPrefix(v, "WN1") {
		return v
	}
	return "Hermes"
}

func validBinding(b model.Binding) bool {
	ids := []string{b.LedgerID, b.InstallationID, b.AccountID}
	for _, id := range ids {
		if id == "" || len(id) > 256 || strings.TrimSpace(id) != id || strings.ContainsAny(id, ",\r\n\x00") {
			return false
		}
	}
	return b.Epoch > 0
}

// matchedLocked returns the caller's lease and its position in Paused. A
// position of -1 denotes the active lease. A nil lease is unauthorized.
func (m *Manager) matchedLocked(leaf *x509.Certificate) (*lease, int) {
	if leaf == nil || leaf.IsCA ||
		len(leaf.ExtKeyUsage) != 1 || leaf.ExtKeyUsage[0] != x509.ExtKeyUsageClientAuth {
		return nil, -1
	}
	p, index := m.state.Pair, -1
	if p == nil || p.ID != leaf.Subject.CommonName {
		p = nil
		for i := range m.state.Paused {
			if candidate := &m.state.Paused[i]; candidate.ID == leaf.Subject.CommonName {
				p, index = candidate, i
				break
			}
		}
		if p == nil {
			return nil, -1
		}
	}
	now := m.now()
	if now.Before(leaf.NotBefore) || !now.Before(leaf.NotAfter) || now.Before(m.issuer.cert.NotBefore) || !now.Before(m.issuer.cert.NotAfter) {
		return nil, -1
	}
	key := sha256.Sum256(leaf.RawSubjectPublicKeyInfo)
	hash := hex.EncodeToString(key[:])
	if subtle.ConstantTimeCompare([]byte(hash), []byte(p.SPKI)) != 1 || leaf.CheckSignatureFrom(m.issuer.cert) != nil {
		return nil, -1
	}
	b, err := m.current()
	if err != nil || b != p.Binding {
		return nil, -1
	}
	return p, index
}

func (m *Manager) authorizedLocked(leaf *x509.Certificate) bool {
	p, i := m.matchedLocked(leaf)
	return p != nil && i < 0
}

func (m *Manager) Authorized(leaf *x509.Certificate) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.authorizedLocked(leaf)
}
