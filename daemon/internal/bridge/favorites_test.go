package bridge

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
)

func TestSignedOwnerFavoriteIPCDirectAndRevokedInFlight(t *testing.T) {
	l := newFavoriteLab(t)
	pin := ledger.FavoriteOwner(l.b, "alice")
	l.ConfigureDelivery(func() ledger.DeliveryPolicy {
		return ledger.DeliveryPolicy{OwnerPin: pin, KeyHex: strings.Repeat("61", 32), ActivePair: "test-pair"}
	})
	now := time.Now().Unix()
	sign := func(action, key, kind, limit, text, origin, source string) model.FavoriteProof {
		txt := sha256.Sum256([]byte(text))
		mac := hmac.New(sha256.New, []byte(strings.Repeat("a", 32)))
		mac.Write([]byte(strings.Join([]string{
			"wn-favorites-v2", l.b.LedgerID, l.b.InstallationID, l.b.AccountID, strconv.FormatInt(l.b.Epoch, 10),
			"alice", strconv.FormatInt(now, 10), action, key, origin, source, kind, "", limit, "", "",
			hex.EncodeToString(txt[:]), "", "",
		}, "\n")))
		return model.FavoriteProof{OwnerID: "alice", Timestamp: now, Signature: hex.EncodeToString(mac.Sum(nil))}
	}
	q := model.FavoriteQuery{FavoriteProof: sign("query", "", "", "1", "", "", ""), Limit: 1}
	req, result := l.start(t, "", q, model.FavoriteAdd{})
	if req.Request.SenderID != "alice" || req.Request.Mode != "query" {
		t.Fatal("verified owner not forwarded")
	}
	l.respond(t, req.ID, `{"items":[]}`, "recorded")
	if page := <-result; page.err != nil || page.page.Binding != l.b {
		t.Fatal("signed query failed", page.err)
	}
	a := model.FavoriteAdd{FavoriteProof: sign("add", "op1", "note", "0", "摘要", "", ""), Kind: "note", Text: "摘要"}
	req, result = l.start(t, "op1", model.FavoriteQuery{}, a)
	if req.Request.Mode != "add" || req.Request.SenderID != "alice" || req.Request.Text != a.Text {
		t.Fatal("signed write missing native request")
	}
	l.respond(t, req.ID, `{"state":"synced","id":"7"}`, "recorded")
	if added := <-result; added.err != nil || added.receipt.ID != "7" {
		t.Fatal("signed write failed", added.err)
	}
	// A native mention, a follow-up with an attachment, then "收藏上一条".
	after, _, gen, err := l.Inbox(l.b)
	if err != nil || after != 11 {
		t.Fatal("invalid IPC cursor", err)
	}
	room := model.Target{Type: "room", ID: "123@chatroom"}
	created := time.Now().Add(-time.Second).UnixMilli()
	items := []model.Inbound{
		{LocalID: 12, MessageID: "1012", Direction: "incoming", SenderID: "alice", Conversation: room, Kind: "text",
			Text: "@bot", CreatedMS: created, MentionsSelf: true, MentionsVerified: true, NativeMentions: []string{"bot"}},
		{LocalID: 13, MessageID: "1013", Direction: "incoming", SenderID: "alice", Conversation: room, Kind: "image",
			CreatedMS: created + 10, OwnerFollowup: "1012"},
		{LocalID: 14, MessageID: "1014", Direction: "incoming", SenderID: "alice", Conversation: room, Kind: "text",
			Text: "收藏上一条", CreatedMS: created + 20, OwnerFollowup: "1012"},
	}
	if err = l.AcceptInbox(l.b, after, gen, 14, items); err != nil {
		t.Fatal(err)
	}
	page, err := l.Events(model.NativeClient, l.b, 1, 3)
	if err != nil || len(page.Items) != 3 {
		t.Fatal("owner follow-up not accepted", err)
	}
	origin, source := page.Items[2].EventID, page.Items[1].EventID
	msg := model.FavoriteAdd{FavoriteProof: sign("add", "op2", "message", "0", "", origin, source),
		Kind: "message", OriginEventID: origin, SourceEventID: source}
	req, result = l.start(t, "op2", model.FavoriteQuery{}, msg)
	if r := req.Request; r.Mode != "add" || r.Target != room.ID || r.LocalID != 13 || r.MessageID != "1013" ||
		r.SenderID != "alice" || r.OwnerFollowup != "1012" {
		t.Fatal("owner follow-up lost its native source")
	}
	l.respond(t, req.ID, `{"state":"synced","id":"8"}`, "recorded")
	if added := <-result; added.err != nil || added.receipt.ID != "8" {
		t.Fatal("owner follow-up write failed", added.err)
	}
	req, result = l.start(t, "", q, model.FavoriteAdd{})
	l.ConfigureFavorites(nil)
	l.respond(t, req.ID, `{"items":[]}`, "denied")
	if page := <-result; !errors.Is(page.err, model.ErrForbidden) || page.page.Items != nil {
		t.Fatal("signed query returned after revocation", page.err)
	}
}

type favoriteLab struct {
	*ipcLab
	c     *tls.Conn
	b     model.Binding
	event string
}

func newFavoriteLab(t *testing.T) *favoriteLab {
	t.Helper()
	l := &favoriteLab{ipcLab: startIPC(t, t.TempDir())}
	l.connect(t, true)
	b := l.b
	pin := ledger.FavoriteOwner(b, "alice")
	l.ConfigureFavorites(func() string { return pin })
	if err := l.ReplacePeople(model.NativeClient, b, []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	after, _, gen, err := l.Inbox(b)
	if err != nil || after != -1 {
		t.Fatal("missing initial grant watermark", err)
	}
	if err := l.AcceptInbox(b, after, gen, 10, nil); err != nil {
		t.Fatal(err)
	}
	exchange(t, l.c, hookCommand(b, "poll", ""), "inbox")
	item := model.Inbound{LocalID: 11, MessageID: "9223372036854775807", Direction: "incoming",
		Kind: "voice", SenderID: "alice", Conversation: model.Target{Type: "contact", ID: "alice"}}
	m := hookCommand(b, "incoming", "")
	m.Items, _ = json.Marshal([]model.Inbound{item})
	m.After = &item.LocalID
	exchange(t, l.c, m, "recorded")
	page, err := l.Events(model.NativeClient, b, 0, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("missing native event", err)
	}
	l.event = page.Items[0].EventID
	return l
}

func (l *favoriteLab) connect(t *testing.T, enabled bool) {
	t.Helper()
	if l.c != nil {
		l.c.Close()
	}
	l.c = l.pair(t)
	r := exchange(t, l.c, message{Op: "hello", Account: strings.Repeat("b", 64), UID: 99910355, Build: 3240, M3: true, M4: true, Phase2: true, Favorites: enabled}, "bound")
	if r.Favorites != enabled || l.b.Epoch != 0 && l.b != r.Binding {
		t.Fatal("unexpected favorites negotiation or binding")
	}
	l.b = r.Binding
}

func (l *favoriteLab) start(t *testing.T, key string, q model.FavoriteQuery, a model.FavoriteAdd) (hookResponse, <-chan favoriteResult) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	t.Cleanup(cancel)
	done := make(chan favoriteResult, 1)
	go func() {
		if key == "" {
			page, err := l.QueryFavorites(ctx, model.NativeClient, l.b, q)
			done <- favoriteResult{page: page, err: err}
			return
		}
		receipt, err := l.AddFavorite(ctx, model.NativeClient, l.b, key, a)
		done <- favoriteResult{receipt: receipt, err: err}
	}()
	// Wait until the test caller has enqueued its authorized operation before
	// driving the serial peer. No magic sleeps or concurrent reads on the socket.
	for {
		l.mu.Lock()
		pending := l.current != nil && len(l.current.favorites) > 0
		l.mu.Unlock()
		if pending {
			break
		}
		select {
		case invalid := <-done:
			t.Fatal("favorite did not reach native queue", invalid.err)
		case <-ctx.Done():
			t.Fatal("favorite queue timeout")
		case <-time.After(time.Millisecond):
		}
	}
	for {
		r, err := ipcExchange(l.c, hookCommand(l.b, "poll", ""))
		if err != nil {
			t.Fatal("favorite poll failed", err)
		}
		switch r.Op {
		case "idle":
			if ctx.Err() != nil {
				t.Fatal("favorite dispatch timeout")
			}
		case "inbox":
			scan := hookCommand(l.b, "incoming", "")
			scan.Unavailable = true
			exchange(t, l.c, scan, "recorded")
		case "favorites":
			if len(r.ID) != 32 || r.Binding != l.b {
				t.Fatal("favorite work missing request fence")
			}
			return r, done
		default:
			t.Fatalf("unexpected peer operation %q", r.Op)
		}
	}
}

func (l *favoriteLab) respond(t *testing.T, id, body, expect string) {
	t.Helper()
	m := hookCommand(l.b, "favorites", id)
	m.Result = json.RawMessage(body)
	exchange(t, l.c, m, expect)
}

func TestFavoriteIPCReadSanitizedAndCursorBound(t *testing.T) {
	l := newFavoriteLab(t)
	q := model.FavoriteQuery{OriginEventID: l.event, Q: "隔离验收", Kind: "text", Limit: 1}
	req, result := l.start(t, "", q, model.FavoriteAdd{})
	if req.Request.Mode != "query" || req.Request.Q != q.Q || req.Request.Kind != "text" || req.Request.Limit != 1 || req.Request.SenderID != "alice" {
		t.Fatal("wrong query fields")
	}
	l.respond(t, req.ID, `{"items":[],"next_cursor":"100:9"}`, "recorded")
	page := <-result
	if page.err != nil || len(page.page.Items) != 0 || page.page.NextCursor == "" || page.page.NextCursor == "100:9" {
		t.Fatal("missing signed empty-page cursor", page.err)
	}
	q.Cursor = page.page.NextCursor
	for _, change := range []func(*model.FavoriteQuery){
		func(q *model.FavoriteQuery) { q.Q = "changed" },
		func(q *model.FavoriteQuery) { q.Kind = "" },
		func(q *model.FavoriteQuery) { q.Cursor = "A" + q.Cursor },
	} {
		wrong := q
		change(&wrong)
		if _, err := l.QueryFavorites(context.Background(), model.NativeClient, l.b, wrong); !errors.Is(err, model.ErrGap) {
			t.Fatal("tampered cursor accepted", err)
		}
	}
	req, result = l.start(t, "", q, model.FavoriteAdd{})
	if req.Request.After != "100:9" {
		t.Fatal("valid cursor did not resolve")
	}
	l.respond(t, req.ID, `{"items":[{"id":"8","kind":"text","text":"测试收藏","updated_ms":100,"synced":true}]}`, "recorded")
	page = <-result
	if page.err != nil || len(page.page.Items) != 1 || page.page.Items[0].Text != "测试收藏" || !page.page.Items[0].Synced {
		t.Fatal("valid favorite page did not reach caller", page.err)
	}
	for _, body := range []string{
		`{"items":[{"id":"8","kind":"text","text":"allowed","raw_xml":"private","synced":true}]}`,
		`{"items":[{"id":"8","kind":"text","text":"allowed"}]}`,
		`{"items":[{"id":"8","kind":"file","synced":true}]}`,
		`{"items":[],"next_cursor":"100:9"}`,
	} {
		req, result = l.start(t, "", q, model.FavoriteAdd{})
		l.respond(t, req.ID, body, "denied")
		if page = <-result; !errors.Is(page.err, model.ErrOffline) || page.page.Items != nil {
			t.Fatal("malformed favorite payload escaped", page.err)
		}
	}
	req, result = l.start(t, "", q, model.FavoriteAdd{})
	l.ConfigureFavorites(nil)
	l.respond(t, req.ID, `{"items":[{"id":"8","kind":"text","text":"private","synced":true}]}`, "denied")
	if page = <-result; !errors.Is(page.err, model.ErrForbidden) || page.page.Items != nil {
		t.Fatal("removed pin did not revoke in-flight access", page.err)
	}
}

func TestFavoriteIPCLostReceiptOnlyChecksAfterReconnect(t *testing.T) {
	l := newFavoriteLab(t)
	a := model.FavoriteAdd{OriginEventID: l.event, Kind: "message", SourceEventID: l.event}
	pin := ledger.FavoriteOwner(l.b, "alice")
	req, result := l.start(t, "single-use", model.FavoriteQuery{}, a)
	r := req.Request
	if r.Mode != "add" || r.ID != "" || len(r.Key) != 64 || r.Key == "single-use" || r.Kind != "message" ||
		r.Target != "alice" || r.SenderID != "alice" || r.LocalID != 11 || r.MessageID != "9223372036854775807" {
		t.Fatal("wrong first native permit")
	}
	l.c.Close()
	if got := <-result; !errors.Is(got.err, model.ErrOffline) {
		t.Fatal("first operation should be ambiguous after disconnect", got.err)
	}
	l.connect(t, false)
	if _, err := l.AddFavorite(context.Background(), model.NativeClient, l.b, "single-use", a); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("legacy native peer got favorites work", err)
	}
	l.connect(t, true)
	req, result = l.start(t, "single-use", model.FavoriteQuery{}, a)
	if req.Request.Mode != "check" || req.Request.Key != r.Key || req.Request.ID != "" {
		t.Fatal("lost acknowledgement caused a repeated mutation")
	}
	l.respond(t, req.ID, `{"state":"local","id":"9"}`, "recorded")
	if got := <-result; got.err != nil || got.receipt.ID != "9" || got.receipt.State != "local" {
		t.Fatal("late native receipt not recorded", got.err)
	}
	req, result = l.start(t, "single-use", model.FavoriteQuery{}, a)
	if req.Request.ID != "9" || req.Request.Mode != "check" {
		t.Fatal("verified native ID not used for polling")
	}
	l.respond(t, req.ID, `{"state":"synced","id":"9"}`, "recorded")
	if got := <-result; got.err != nil || got.receipt.State != "synced" {
		t.Fatal("missing final sync receipt", got.err)
	}
	l.ConfigureFavorites(func() string { return pin })
	for _, client := range []string{"mac-lab", "friend"} {
		if _, err := l.AddFavorite(context.Background(), client, l.b, "single-use", a); !errors.Is(err, model.ErrForbidden) {
			t.Fatal("unpaired client got favorites access", err)
		}
	}
	if _, err := l.Prepare(l.b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("favorite created an outbound message", err)
	}
}
