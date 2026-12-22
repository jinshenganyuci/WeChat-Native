package bridge

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"math/big"
	"net"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

// Real loopback listener, TLS records, framed IPC and disk-backed SQLite.
// Only the native endpoint is simulated. No production credentials, fixed
// network ports, devices, WeChat processes or external servers are used.
type ipcLab struct {
	*Service
	addr   string
	config *tls.Config
	secret [32]byte
	stop   context.CancelFunc
	done   chan error
}

func startIPC(t *testing.T, dir string) *ipcLab {
	t.Helper()
	db, err := ledger.Open(filepath.Join(dir, "actions.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	db.ConfigureDelivery(func() ledger.DeliveryPolicy { return ledger.DeliveryPolicy{AllowExternal: true} })
	files, err := media.Open(filepath.Join(dir, "media"))
	if err != nil {
		t.Fatal(err)
	}
	s, err := New(db, files, "test-pjz110-999")
	if err != nil {
		t.Fatal(err)
	}

	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(7),
		NotBefore:    time.Now().Add(-time.Minute),
		NotAfter:     time.Now().Add(time.Hour),
		DNSNames:     []string{"ipc.test.invalid"},
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, pub, key)
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	roots := x509.NewCertPool()
	roots.AddCert(leaf)
	config := &tls.Config{MinVersion: tls.VersionTLS13, ServerName: "ipc.test.invalid", RootCAs: roots}
	cert := tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	lab := &ipcLab{Service: s, addr: listener.Addr().String(), config: config, stop: cancel, done: make(chan error, 1)}
	if _, err = rand.Read(lab.secret[:]); err != nil {
		cancel()
		listener.Close()
		t.Fatal(err)
	}
	go func() { lab.done <- s.Run(ctx, listener, cert, lab.secret[:]) }()
	t.Cleanup(func() { lab.shutdown(t) })
	return lab
}

func (l *ipcLab) shutdown(t *testing.T) {
	t.Helper()
	if l.done == nil {
		return
	}
	l.stop()
	select {
	case err := <-l.done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("IPC listener did not shut down")
	}
	l.done = nil
	if err := l.Store.Close(); err != nil {
		t.Fatal(err)
	}
}

func (l *ipcLab) dial(t *testing.T) *tls.Conn {
	t.Helper()
	c, err := tls.DialWithDialer(&net.Dialer{Timeout: 4 * time.Second}, "tcp4", l.addr, l.config)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	if c.ConnectionState().Version != tls.VersionTLS13 {
		t.Fatal("expected TLS 1.3")
	}
	if err := c.SetDeadline(time.Now().Add(8 * time.Second)); err != nil {
		t.Fatal(err)
	}
	return c
}

func (l *ipcLab) pair(t *testing.T) *tls.Conn {
	t.Helper()
	c := l.dial(t)
	if _, err := c.Write(l.secret[:]); err != nil {
		t.Fatal(err)
	}
	var ack [1]byte
	if _, err := io.ReadFull(c, ack[:]); err != nil || ack[0] != 1 {
		t.Fatalf("pairing: %v", err)
	}
	return c
}

type hookResponse struct {
	Op, ID, Target, Permit, Native, State string
	Binding                               model.Binding
	Content                               model.Content
	After                                 json.RawMessage
	People                                []string
	Room, Q                               string
	Limit                                 int
	Controlled                            bool
	LocalID                               int64  `json:"local_id"`
	MessageID                             string `json:"message_id"`
	QuotedMessageID                       string `json:"quoted_message_id"`
	SenderID                              string `json:"sender_id"`
	StartDownload                         *bool  `json:"start_download"`
	Kind                                  string
	Phase2                                bool
	VoiceText                             bool                  `json:"voice_text"`
	QuotedMedia                           bool                  `json:"quoted_media"`
	QuoteMessageID                        string                `json:"quote_message_id"`
	Favorites                             bool                  `json:"favorites"`
	Typing                                bool                  `json:"typing"`
	RoomMention                           bool                  `json:"room_mention"`
	RoomMentionBatch                      bool                  `json:"room_mention_batch"`
	MemberID                              string                `json:"member_id"`
	MemberIDs                             []string              `json:"member_ids"`
	Active                                *bool                 `json:"active"`
	Expires                               int64                 `json:"expires"`
	OwnerWindow                           ledger.RoomWindow     `json:"owner_window"`
	OwnerFollowup                         string                `json:"owner_followup"`
	PreSubmitFailure                      bool                  `json:"pre_submit_failure"`
	Request                               nativeFavoriteRequest `json:"request"`
}

func ipcExchange(c *tls.Conn, m message) (hookResponse, error) {
	return ipcFrame(c, m, nil)
}

func ipcFrame(c *tls.Conn, m message, payload []byte) (hookResponse, error) {
	var reply hookResponse
	body, err := json.Marshal(m)
	if err != nil {
		return reply, err
	}
	if err = c.SetDeadline(time.Now().Add(8 * time.Second)); err != nil {
		return reply, err
	}
	if err = binary.Write(c, binary.BigEndian, uint32(len(body))); err != nil {
		return reply, err
	}
	if _, err = c.Write(body); err != nil {
		return reply, err
	}
	if len(payload) > 0 {
		if _, err = c.Write(payload); err != nil {
			return reply, err
		}
	}
	var size uint32
	if err = binary.Read(c, binary.BigEndian, &size); err != nil {
		return reply, err
	}
	if size < 2 || size > 196608 {
		return reply, errors.New("bad response length")
	}
	body = make([]byte, size)
	if _, err = io.ReadFull(c, body); err != nil {
		return reply, err
	}
	err = json.Unmarshal(body, &reply)
	return reply, err
}

func exchange(t *testing.T, c *tls.Conn, m message, expect string) hookResponse {
	t.Helper()
	got, err := ipcExchange(c, m)
	if err != nil || got.Op != expect {
		t.Fatalf("%s expected %s, got %q (%v)", m.Op, expect, got.Op, err)
	}
	return got
}

func rejected(t *testing.T, err error) {
	t.Helper()
	var e net.Error
	if err == nil || errors.As(err, &e) && e.Timeout() {
		t.Fatalf("expected immediate rejection, got %v", err)
	}
}

func (l *ipcLab) connect(t *testing.T, account string) (*tls.Conn, model.Binding) {
	t.Helper()
	c := l.pair(t)
	hello := message{Op: "hello", Account: account, UID: 99910355, Build: 3240}
	b := exchange(t, c, hello, "bound").Binding
	st := l.Status()
	if b.AccountID != account || b.InstallationID != "test-pjz110-999" || b.LedgerID == "" || b.Epoch < 1 ||
		st.Hook != "ready" || st.Service != "ready" || st.Binding == nil || *st.Binding != b || st.WeChatBuild != 3240 {
		t.Fatal("incorrect live hook binding")
	}
	return c, b
}

func hookCommand(b model.Binding, op, id string) message {
	return message{Op: op, Binding: b, Account: b.AccountID, ID: id}
}

func sendRequest(b model.Binding) model.ActionRequest {
	return model.ActionRequest{Binding: b, Action: "send", Target: model.Target{Type: "contact", ID: "filehelper"},
		Content: model.Content{Type: "text", Text: "simulated recovery"}, Deadline: time.Now().UTC().Add(time.Minute)}
}

func TestIPCAuthenticationAndBindingFence(t *testing.T) {
	l := startIPC(t, t.TempDir())
	c := l.dial(t)
	bad := l.secret
	bad[0] ^= 1
	if _, err := c.Write(bad[:]); err != nil {
		t.Fatal(err)
	}
	var ack [1]byte
	_, err := io.ReadFull(c, ack[:])
	rejected(t, err)
	c.Close()
	a := strings.Repeat("a", 64)
	for _, m := range []message{
		{Op: "hello", Account: a, UID: 10355, Build: 3240},
		{Op: "hello", Account: a, UID: 99910355, Build: 3220},
		{Op: "hello", Account: "not-an-account-id", UID: 99910355, Build: 3240},
	} {
		c = l.pair(t)
		_, err = ipcExchange(c, m)
		rejected(t, err)
		c.Close()
		if l.Status().Binding != nil {
			t.Fatal("invalid peer established a binding")
		}
	}
	first, b := l.connect(t, a)
	r := sendRequest(b)
	original, _, err := l.Submit("one", "key", r)
	if err != nil {
		t.Fatal(err)
	}
	exchange(t, first, hookCommand(b, "poll", ""), "prepare")
	second, other := l.connect(t, strings.Repeat("b", 64))
	if other.Epoch <= b.Epoch {
		t.Fatal("account switched without changing epoch")
	}
	_, err = ipcExchange(first, hookCommand(b, "permit", original.ActionID))
	rejected(t, err)
	if _, err = l.Get("one", other, original.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("previous account visible")
	}
	if _, _, err = l.Submit("one", "replay", r); !errors.Is(err, model.ErrBinding) {
		t.Fatal("stale submit accepted")
	}
	exchange(t, second, hookCommand(other, "logout", ""), "locked")
	if st := l.Status(); st.Binding != nil || st.Hook != "offline" {
		t.Fatal("logout kept verified binding")
	}
	third, back := l.connect(t, a)
	if back.Epoch <= other.Epoch {
		t.Fatal("ABA restored a stale epoch")
	}
	if _, err = l.Prepare(back); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("old work resumed on ABA")
	}
	_, err = ipcExchange(third, hookCommand(b, "poll", ""))
	rejected(t, err)
}

func TestIPCRecordsPreSubmitFailureWithoutNativeID(t *testing.T) {
	l := startIPC(t, t.TempDir())
	c := l.pair(t)
	hello := message{Op: "hello", Account: strings.Repeat("c", 64), UID: 99910355, Build: 3240}
	bound := exchange(t, c, hello, "bound")
	if !bound.PreSubmitFailure {
		t.Fatal("pre-submit failure support was not advertised")
	}
	b := bound.Binding
	const client, key = "local-test", "pre-submit-failure"
	r := sendRequest(b)
	a, _, err := l.Submit(client, key, r)
	if err != nil {
		t.Fatal(err)
	}
	exchange(t, c, hookCommand(b, "poll", ""), "prepare")
	report := hookCommand(b, "report", a.ActionID)
	report.Permit = exchange(t, c, hookCommand(b, "permit", a.ActionID), "permit").Permit
	report.State, report.Reason = "failed", ledger.ReasonPreSubmitFailed
	bad := report
	bad.Permit += "x"
	exchange(t, c, bad, "denied")
	if ack := exchange(t, c, report, "recorded"); ack.State != "failed" {
		t.Fatal(ack)
	}
	if got, replay, err := l.Submit(client, key, r); err != nil || !replay || got.ReasonCode != report.Reason || got.State != "failed" {
		t.Fatal(got, replay, err)
	}
	if _, err := l.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("failure reentered dispatch", err)
	}
}

func TestIPCLostReceiptReopenQueryAndReplay(t *testing.T) {
	dir := t.TempDir()
	l := startIPC(t, dir)
	account := strings.Repeat("c", 64)
	c, b := l.connect(t, account)
	const client, key = "local-test", "delivery-1"
	r := sendRequest(b)
	a, replay, err := l.Submit(client, key, r)
	if err != nil || replay || a.State != "queued" {
		t.Fatal("submission failed", err)
	}
	probe := hookCommand(b, "poll", "")
	no := false
	probe.Lease = &no
	prep := exchange(t, c, probe, "prepare")
	if l.Status().PowerLease != "unconfirmed" {
		t.Fatal("unconfirmed lease missing")
	}
	if prep.ID != a.ActionID || prep.Binding != b || prep.Target != "filehelper" || !prep.Content.Equal(r.Content) || prep.Permit != "" {
		t.Fatal("unexpected prepared work")
	}
	token := exchange(t, c, hookCommand(b, "permit", a.ActionID), "permit").Permit
	if token == "" {
		t.Fatal("missing permit")
	}
	exchange(t, c, hookCommand(b, "permit", a.ActionID), "denied")
	other := hookCommand(b, "report", "other")
	other.Native, other.State, other.Permit = "604", "sent", token
	exchange(t, c, other, "denied")

	// Native submission returned an ID but the result never arrived.
	m := hookCommand(b, "report", a.ActionID)
	m.Permit, m.Native, m.State = token, "604", "submitting"
	if ack := exchange(t, c, m, "recorded"); ack.State != "submitting" {
		t.Fatal("premature final state")
	}
	page, err := l.Events(client, b, 0, 100)
	if err != nil || page.NextAfter != 3 {
		t.Fatal("expected three committed changes", err)
	}
	if err = l.Ack(client, b, page.NextAfter); err != nil {
		t.Fatal(err)
	}
	c.Close()
	l.shutdown(t)

	l = startIPC(t, dir)
	if st := l.Status(); st.Binding != nil || st.Hook != "offline" {
		t.Fatal("disk identity alone made hook ready")
	}
	c, restored := l.connect(t, account)
	if restored != b {
		t.Fatal("verified reconnect changed binding")
	}
	old, replay, err := l.Submit(client, key, r)
	if err != nil || !replay || old.ActionID != a.ActionID || old.State != "unknown" {
		t.Fatal("recovery lost original action", err)
	}
	if _, err = l.Reconcile(client, b, a.ActionID); err != nil {
		t.Fatal(err)
	}
	if l.Status().PowerLease != "unverified" {
		t.Fatal("stale lease carried forward")
	}
	yes := true
	probe.Lease = &yes
	q := exchange(t, c, probe, "query")
	if l.Status().PowerLease != "registered" {
		t.Fatal("new lease not reflected")
	}
	if q.ID != a.ActionID || q.Native != "604" || q.Permit != token || !q.Content.Equal(r.Content) {
		t.Fatal("query lost original evidence")
	}
	exchange(t, c, hookCommand(b, "permit", a.ActionID), "denied")
	m.State = "sent"
	wrong := m
	wrong.Native = "605"
	exchange(t, c, wrong, "denied")
	if got := exchange(t, c, m, "recorded"); got.State != "sent" {
		t.Fatal("late receipt ignored")
	}
	if _, err = l.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("receipt returned work to dispatch")
	}
	if final, replay, err := l.Submit(client, key, r); err != nil || !replay || final.State != "sent" || final.ActionID != a.ActionID {
		t.Fatal("duplicate submission after recovery", err)
	}
	cursor, err := l.Acked(client, b)
	if err != nil || cursor != 3 {
		t.Fatal("lost ACK cursor", err)
	}
	missing, err := l.Events(client, b, cursor, 10)
	if err != nil || len(missing.Items) != 2 || missing.HasMore || missing.NextAfter != 5 {
		t.Fatal("replay gap or duplicate", err)
	}
	for i, e := range missing.Items {
		var got model.Action
		if json.Unmarshal(e.Data, &got) != nil || got.ActionID != a.ActionID || got.State != []string{"unknown", "sent"}[i] || e.Seq != cursor+int64(i+1) {
			t.Fatal("incorrect recovery events")
		}
	}
}
