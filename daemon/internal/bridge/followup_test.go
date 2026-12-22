package bridge

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"io"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
)

func TestOwnerFollowupPollAndOriginalFileFetch(t *testing.T) {
	l := startIPC(t, t.TempDir())
	connect := func() (*tls.Conn, model.Binding) {
		c := l.pair(t)
		r := exchange(t, c, message{Op: "hello", Account: strings.Repeat("a", 64), UID: 99910355,
			Build: 3240, M3: true, M4: true, Phase2: true}, "bound")
		return c, r.Binding
	}
	c, b := connect()
	l.ConfigureDelivery(func() ledger.DeliveryPolicy {
		return ledger.DeliveryPolicy{OwnerPin: ledger.FavoriteOwner(b, "alice"), ActivePair: "active-test-pair"}
	})
	if err := l.ReplacePeople(model.NativeClient, b, []string{"alice", "bob"}); err != nil {
		t.Fatal(err)
	}
	before, _, generation, err := l.Inbox(b)
	if err != nil || before != -1 {
		t.Fatal("missing initial watermark", err)
	}
	if err := l.AcceptInbox(b, before, generation, 10, nil); err != nil {
		t.Fatal(err)
	}
	poll := hookCommand(b, "poll", "")
	if scan := exchange(t, c, poll, "inbox"); scan.OwnerWindow.Owner != "alice" || scan.OwnerWindow.Anchor != "" {
		t.Fatal("owner not verified before opening the window", scan.OwnerWindow)
	}
	submit := func(items ...model.Inbound) {
		t.Helper()
		frame := hookCommand(b, "incoming", "")
		frame.Items, err = json.Marshal(items)
		if err != nil {
			t.Fatal(err)
		}
		frame.After = &items[len(items)-1].LocalID
		exchange(t, c, frame, "recorded")
	}
	room := model.Target{Type: "room", ID: "123@chatroom"}
	created := time.Now().Add(-time.Second).UnixMilli()
	submit(model.Inbound{LocalID: 11, MessageID: "301", Direction: "incoming", SenderID: "alice", Conversation: room,
		Kind: "text", Text: "@bot", CreatedMS: created, MentionsSelf: true, MentionsVerified: true, NativeMentions: []string{"bot"}})
	// A TLS reconnect with the same active pairing keeps the anchor. It also
	// lets us request the next poll without waiting for the idle scan interval.
	_ = c.Close()
	c, again := connect()
	if again != b {
		t.Fatal("same account changed its binding")
	}
	w := exchange(t, c, poll, "inbox").OwnerWindow
	if w.Owner != "alice" || w.Room != room.ID || w.Anchor != "301" || w.StartedMS != created || w.WindowMS != 120000 {
		t.Fatal("native poll lost the owner anchor", w)
	}
	file := model.Inbound{LocalID: 12, MessageID: "302", Direction: "incoming", SenderID: "alice", Conversation: room,
		Kind: "file", CreatedMS: created + 10, OwnerFollowup: w.Anchor}
	other := file
	other.LocalID, other.MessageID, other.SenderID = 13, "303", "bob"
	submit(file, other)
	page, err := l.Events(model.NativeClient, b, 0, 10)
	if err != nil || len(page.Items) != 2 {
		t.Fatal("owner's attachment or grant fence was lost", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	done := make(chan fetchResult, 1)
	go func() {
		attachment, err := l.FetchMedia(ctx, model.NativeClient, b, page.Items[1].EventID, io.Discard)
		done <- fetchResult{file: attachment, err: err}
	}()
	for {
		l.mu.Lock()
		queued := l.current != nil && len(l.current.fetches) > 0
		l.mu.Unlock()
		if queued {
			break
		}
		select {
		case got := <-done:
			t.Fatal("owner follow-up did not reach the native worker", got.err)
		case <-ctx.Done():
			t.Fatal("attachment request timed out")
		case <-time.After(time.Millisecond):
		}
	}
	for i := 0; i < 4; i++ {
		r, err := ipcExchange(c, poll)
		if err != nil {
			t.Fatal(err)
		}
		if r.Op == "idle" {
			continue
		}
		if r.Op == "inbox" {
			m := hookCommand(b, "incoming", "")
			m.Unavailable = true
			exchange(t, c, m, "recorded")
			continue
		}
		if r.Op != "fetch" || r.OwnerFollowup != "301" || r.LocalID != 12 || r.MessageID != "302" ||
			r.Target != room.ID || r.SenderID != "alice" || r.Kind != "file" || r.StartDownload == nil || !*r.StartDownload {
			t.Fatal("wrong follow-up source sent to the native worker", r)
		}
		m := hookCommand(b, "attachment", r.ID)
		m.State = "pending"
		exchange(t, c, m, "recorded")
		if got := <-done; got.err != nil || got.file.State != "pending" {
			t.Fatal("follow-up attachment request failed", got)
		}
		return
	}
	t.Fatal("expected native attachment request")
}
