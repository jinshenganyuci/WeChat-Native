package bridge

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestFriendRequestsBridge(t *testing.T) {
	l := newFavoriteLab(t)
	l.c.Close()
	l.c = l.pair(t)
	b := l.b
	hello := message{Op: "hello", Account: b.AccountID, UID: 99910355, Build: 3240, M3: true, M4: true, Phase2: true, Applications: true}
	if exchange(t, l.c, hello, "bound").Binding != b {
		t.Fatal("binding")
	}
	l.ConfigureDelivery(func() ledger.DeliveryPolicy {
		return ledger.DeliveryPolicy{OwnerPin: ledger.FavoriteOwner(b, "alice"), KeyHex: strings.Repeat("61", 32)}
	})
	_, _, gen, _ := l.Inbox(b)
	msg := model.Inbound{LocalID: 12, MessageID: "1234", SenderID: "alice", Direction: "incoming", Kind: "text", Text: "通过", Conversation: model.Target{Type: "contact", ID: "alice"}}
	if err := l.AcceptInbox(b, 11, gen, 12, []model.Inbound{msg}); err != nil {
		t.Fatal(err)
	}
	page, err := l.Events(model.NativeClient, b, 1, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal(err)
	}
	q := model.FriendRequest{Owner: "alice", Stamp: time.Now().Unix(), Mode: "approve", Event: page.Items[0].EventID, Code: "123456abcd", Row: 18, Remark: "张三"}
	mac := hmac.New(sha256.New, []byte(strings.Repeat("a", 32)))
	mac.Write([]byte(strings.Join([]string{"wn-friend-v1", b.LedgerID, b.InstallationID, b.AccountID, strconv.FormatInt(b.Epoch, 10), q.Owner, strconv.FormatInt(q.Stamp, 10), q.Mode, q.Event, q.Code, "18", "0", q.Remark}, "\n")))
	q.Signature = hex.EncodeToString(mac.Sum(nil))
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	ready := make(chan friendResult, 1)
	go func() { v, err := l.Applications(ctx, model.NativeClient, b, q); ready <- friendResult{v, err} }()
	l.mu.Lock()
	p := l.current
	l.mu.Unlock()
	select {
	case call := <-p.applications:
		task := p.requestFriend(call)
		if task["op"] != "friend_requests" || task["request"].(reply)["remark"] != "张三" {
			t.Fatal("request mismatch")
		}
		raw, _ := json.Marshal(task)
		if strings.Contains(string(raw), q.Signature) || strings.Contains(string(raw), q.Event) {
			t.Fatal("unnecessary disclosure")
		}
		m := hookCommand(b, "friend_requests", call.id)
		m.Result = json.RawMessage(`{"state":"accepted","target":"new_contact"}`)
		if r, err := p.handle(ctx, m); err != nil || r["op"] != "recorded" {
			t.Fatal("completion", err)
		}
	case v := <-ready:
		t.Fatal(v.err)
	case <-ctx.Done():
		t.Fatal("timeout")
	}
	v := <-ready
	data, _ := json.Marshal(v.page)
	if v.err != nil || v.page.State != "accepted" || v.page.Binding != b || strings.Contains(string(data), "new_contact") {
		t.Fatal("unsafe response", v.err)
	}
}
