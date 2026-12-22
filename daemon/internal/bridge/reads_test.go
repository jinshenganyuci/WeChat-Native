package bridge

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func connectNative(t *testing.T, l *ipcLab, letter string) (*tls.Conn, model.Binding) {
	t.Helper()
	c := l.pair(t)
	b := exchange(t, c, message{Op: "hello", Account: strings.Repeat(letter, 64), UID: 99910355, Build: 3240, M3: true}, "bound").Binding
	return c, b
}

func fetchPage(l *ipcLab, b model.Binding, room, query, cursor string) <-chan directoryResult {
	ch := make(chan directoryResult, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		page, err := l.Directory(ctx, model.NativeClient, b, room, query, cursor, 50)
		ch <- directoryResult{page: page, err: err}
	}()
	return ch
}

func TestDirectoryPublicRoomNamesOnly(t *testing.T) {
	p := &peer{}
	request := &directoryCall{room: "123@chatroom", limit: 2}
	items := json.RawMessage(`[
		{"target":{"type":"contact","id":"wxid_a"},"is_friend":true,"nickname":"好友","room_nickname":"星河","remark":"内部","display_name":"内部"},
		{"target":{"type":"contact","id":"wxid_b"},"is_friend":true,"nickname":"好友2","remark":"内部","display_name":"内部"}
	]`)
	result := p.readPage(request, message{Items: items})
	if result.err != nil || len(result.page.Items) != 2 {
		t.Fatal("bad room page", result.err)
	}
	first, next := result.page.Items[0], result.page.Items[1]
	if first.DisplayName != "星河" || first.RoomNickname != "星河" || next.DisplayName != "好友2" ||
		first.Remark != "" || next.Remark != "" {
		t.Fatal("room labels must never contain private remarks")
	}
	request.room = ""
	if p.readPage(request, message{Items: items}).err == nil {
		t.Fatal("accepted a room-specific label in the global directory")
	}
}

func TestDirectoryPairedPagination(t *testing.T) {
	l := startIPC(t, t.TempDir())
	c, b := connectNative(t, l, "a")
	if _, err := l.Directory(context.Background(), "mac-lab", b, "", "", "", 1); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("legacy client may not read contacts", err)
	}
	const room = "123@chatroom"
	ch := fetchPage(l, b, room, "好友", "")
	probe := hookCommand(b, "poll", "")
	r := exchange(t, c, probe, "directory")
	if r.Binding != b || string(r.After) != `""` || r.Room != room || r.Q != "好友" || r.Limit != 50 {
		t.Fatal("incorrect request", r)
	}
	page := hookCommand(b, "page", "")
	page.NextCursor = "wxid_a"
	page.Items = json.RawMessage(`[{"target":{"type":"contact","id":"wxid_a"},"is_friend":false,"nickname":"好友"}]`)
	exchange(t, c, page, "recorded")
	result := <-ch
	cursor := result.page.NextCursor
	if result.err != nil || cursor == "" || cursor == page.NextCursor || result.page.Binding != b || len(result.page.Items) != 1 || result.page.Items[0].CachedAt.IsZero() {
		t.Fatal("incorrect page", result)
	}
	for _, args := range [][3]string{{"", "好友", cursor}, {room, "", cursor}, {room, "好友", cursor + "a"}} {
		if _, err := l.Directory(context.Background(), model.NativeClient, b, args[0], args[1], args[2], 50); !errors.Is(err, model.ErrGap) {
			t.Fatal("accepted cursor from a different query", err)
		}
	}
	ch = fetchPage(l, b, room, "好友", cursor)
	r = exchange(t, c, probe, "directory")
	if string(r.After) != `"wxid_a"` {
		t.Fatal("bad cursor decoding")
	}
	exchange(t, c, page, "recorded")
	if result = <-ch; !errors.Is(result.err, model.ErrOffline) || len(result.page.Items) != 0 {
		t.Fatal("accepted repeated or out-of-order results", result)
	}
	ch = fetchPage(l, b, room, "好友", cursor)
	exchange(t, c, probe, "directory")
	_, next := connectNative(t, l, "b")
	if result = <-ch; result.err == nil || len(result.page.Items) != 0 {
		t.Fatal("query survived account change")
	}
	if _, err := l.Directory(context.Background(), model.NativeClient, next, room, "好友", cursor, 50); !errors.Is(err, model.ErrGap) {
		t.Fatal("cross-account cursor accepted", err)
	}
}

func TestIncomingRequiresOutstandingPairedRequest(t *testing.T) {
	l := startIPC(t, t.TempDir())
	c, b := connectNative(t, l, "b")
	m := hookCommand(b, "incoming", "")
	m.Items = json.RawMessage("[]")
	_, err := ipcExchange(c, m)
	rejected(t, err)
	legacy, b := l.connect(t, strings.Repeat("b", 64))
	if _, err := l.Directory(context.Background(), model.NativeClient, b, "", "", "", 1); !errors.Is(err, model.ErrOffline) {
		t.Fatal("legacy adapter unexpectedly offered directory reads")
	}
	_, err = ipcExchange(legacy, m)
	rejected(t, err)
}

func TestInboxIPCAndGrantFence(t *testing.T) {
	l := startIPC(t, t.TempDir())
	c, b := connectNative(t, l, "c")
	grant := func(ids ...string) {
		t.Helper()
		if err := l.ReplacePeople(model.NativeClient, b, ids); err != nil {
			t.Fatal(err)
		}
	}
	grant("alice")
	probe := hookCommand(b, "poll", "")
	scan := exchange(t, c, probe, "inbox")
	if scan.Binding != b || string(scan.After) != "-1" || len(scan.People) != 1 || scan.People[0] != "alice" {
		t.Fatal("bad baseline")
	}
	next := int64(50)
	m := hookCommand(b, "incoming", "")
	m.After = &next
	m.Items = json.RawMessage("[]")
	exchange(t, c, m, "recorded")
	exchange(t, c, probe, "idle")
	scan = exchange(t, c, probe, "inbox")
	if string(scan.After) != "50" {
		t.Fatal("bad offset")
	}
	// Bigger than the original 16 KiB frame, below both message and IPC limits.
	item := model.Inbound{LocalID: 51, MessageID: "500", SenderID: "alice", Direction: "incoming", Kind: "text",
		Conversation: model.Target{Type: "contact", ID: "alice"}, Text: strings.Repeat("测", 7300)}
	next = 51
	m.Items, _ = json.Marshal([]model.Inbound{item})
	exchange(t, c, m, "recorded")
	page, err := l.Events(model.NativeClient, b, 0, 50)
	if err != nil || len(page.Items) != 1 || page.Items[0].Type != "message" {
		t.Fatal("missing inbound", err)
	}
	req := sendRequest(b)
	req.Target = item.Conversation
	req.ReplyToEventID = page.Items[0].EventID
	a, _, err := l.Submit(model.NativeClient, "first", req)
	if err != nil {
		t.Fatal(err)
	}
	prep := exchange(t, c, probe, "prepare")
	if prep.ID != a.ActionID || prep.Target != "alice" || !prep.Controlled {
		t.Fatal("mismatched controlled target")
	}
	grant()
	exchange(t, c, hookCommand(b, "permit", a.ActionID), "denied")
	page, err = l.Events(model.NativeClient, b, 0, 50)
	if err != nil || page.Items[0].Type != "message.revoked" {
		t.Fatal("old content survived revocation")
	}
}

func TestPermitEchoAndRoomEvidence(t *testing.T) {
	l := startIPC(t, t.TempDir())
	c, b := connectNative(t, l, "d")
	if err := l.ReplacePeople(model.NativeClient, b, []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	probe := hookCommand(b, "poll", "")
	exchange(t, c, probe, "inbox")
	m := hookCommand(b, "incoming", "")
	m.Unavailable = true
	exchange(t, c, m, "recorded")
	if pos, _, _, err := l.Inbox(b); err != nil || pos != -1 {
		t.Fatal("unavailable advanced cursor", err)
	}
	req := sendRequest(b)
	req.Target = model.Target{Type: "contact", ID: "alice"}
	if err := l.Incoming(model.NativeClient, b, model.Inbound{MessageID: "110", SenderID: "alice",
		Conversation: req.Target, Direction: "incoming", Kind: "text", Text: "test"}); err != nil {
		t.Fatal(err)
	}
	page, err := l.Events(model.NativeClient, b, 0, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("expected a fresh private message", err)
	}
	req.ReplyToEventID = page.Items[0].EventID
	declined, _, err := l.Submit(model.NativeClient, "no-longer-friend", req)
	if err != nil {
		t.Fatal(err)
	}
	exchange(t, c, probe, "prepare")
	exchange(t, c, hookCommand(b, "decline", "other"), "denied")
	refusal := hookCommand(b, "decline", declined.ActionID)
	for _, invalid := range []string{"room_member_changed", "private reason"} {
		refusal.Reason = invalid
		exchange(t, c, refusal, "denied")
	}
	refusal.Reason = "not_a_friend"
	if got := exchange(t, c, refusal, "recorded"); got.State != "cancelled" {
		t.Fatal("unpermitted decline did not cancel the preparation")
	}
	if got, err := l.ByKey(model.NativeClient, b, "no-longer-friend"); err != nil || got.ReasonCode != "not_a_friend" {
		t.Fatal("directory refusal confused with client cancellation", err)
	}
	a, _, err := l.Submit(model.NativeClient, "personal", req)
	if err != nil {
		t.Fatal(err)
	}
	exchange(t, c, probe, "prepare")
	got := exchange(t, c, hookCommand(b, "permit", a.ActionID), "permit")
	if got.Target != req.Target.ID || !got.Controlled || got.Permit == "" {
		t.Fatal("permit lacked target evidence")
	}
	exchange(t, c, hookCommand(b, "decline", a.ActionID), "denied")
	p := peer{m3: true, b: b}
	req.ReplyToEventID = ""
	req.Target = model.Target{Type: "room", ID: "abc@chatroom"}
	w := model.Work{Action: a, Request: req, Client: model.NativeClient}
	if p.validWork(w) {
		t.Fatal("room without originating event")
	}
	w.Request.ReplyToEventID = "event"
	if !p.validWork(w) {
		t.Fatal("valid room shape rejected")
	}
	w.Client = "mac-lab"
	if p.validWork(w) {
		t.Fatal("legacy client-controlled room accepted")
	}
}
