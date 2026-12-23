package bridge

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"slices"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
)

func TestRoomNegotiationNonFriendIPCAndRevokedFetch(t *testing.T) {
	l := startIPC(t, t.TempDir())
	const room = "123@chatroom"
	rooms := []string{room}
	c := l.pair(t)
	hello := message{Op: "hello", Account: strings.Repeat("b", 64), UID: 99910355, Build: 3240, M3: true, M4: true, Phase2: true, QuotedMedia: true}
	bound := exchange(t, c, hello, "bound")
	b := bound.Binding
	l.ConfigureDelivery(func() ledger.DeliveryPolicy { return ledger.DeliveryPolicy{ActivePair: "test-pair"} })
	if err := l.ReplaceGrants(model.NativeClient, b, nil, rooms); !errors.Is(err, model.ErrUnsupported) || bound.RoomGrants {
		t.Fatal("legacy hook enabled groups", err)
	}
	c = l.pair(t)
	hello.RoomGrants = true
	bound = exchange(t, c, hello, "bound")
	if !bound.RoomGrants || bound.Binding != b {
		t.Fatal("negotiation changed binding")
	}
	if !slices.ContainsFunc(l.Capabilities(), func(v model.Capability) bool { return v.Enabled && v.Name == "room_grants" && v.Direction == "receive" }) {
		t.Fatal("missing room capability")
	}
	if err := l.ReplaceGrants(model.NativeClient, b, nil, rooms); err != nil {
		t.Fatal(err)
	}
	poll := hookCommand(b, "poll", "")
	scan := exchange(t, c, poll, "inbox")
	if scan.People == nil || len(scan.People) != 0 || !slices.Equal(scan.Rooms, rooms) || string(scan.After) != "-1" {
		t.Fatal("wrong inbox scope", scan)
	}
	in := hookCommand(b, "incoming", "")
	baseline := int64(5)
	in.After = &baseline
	in.Items = json.RawMessage("[]")
	exchange(t, c, in, "recorded")
	exchange(t, c, poll, "idle")
	if next := exchange(t, c, poll, "inbox"); string(next.After) != "5" || !slices.Equal(next.Rooms, rooms) {
		t.Fatal("room baseline lost")
	}
	q := model.Inbound{LocalID: 6, MessageID: "206", Kind: "quote", Text: "@机器人 分析文件", Direction: "incoming", SenderID: "stranger",
		Conversation: model.Target{Type: "room", ID: room}, MentionsSelf: true, MentionsVerified: true, NativeMentions: []string{"bot"},
		QuotedMedia: true, Quoted: &model.Quoted{Kind: "file", MessageID: "99", Available: true}}
	in.Items, _ = json.Marshal([]model.Inbound{q})
	in.After = &q.LocalID
	exchange(t, c, in, "recorded")
	page, err := l.Events(model.NativeClient, b, 0, 10)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("public event missing", err)
	}
	var m model.Inbound
	if err = json.Unmarshal(page.Items[0].Data, &m); err != nil || !m.RoomGrant || !m.QuotedMedia {
		t.Fatal("media scope lost", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	result := make(chan fetchResult, 1)
	go func() {
		file, err := l.FetchMedia(ctx, model.NativeClient, b, page.Items[0].EventID, io.Discard)
		result <- fetchResult{file: file, err: err}
	}()
	r := pollForFetch(t, ctx, c, b, result)
	if !r.RoomGrant || r.LocalID != q.LocalID || r.SenderID != q.SenderID || r.Target != room || r.Kind != "file" || r.QuotedMessageID != "99" {
		t.Fatal("unscoped public fetch", r)
	}
	if err := l.ReplaceGrants(model.NativeClient, b, nil, []string{}); err != nil {
		t.Fatal(err)
	}
	exchange(t, c, fileHeader(b, r.ID, 10), "denied")
	if got := <-result; !errors.Is(got.err, model.ErrNotFound) {
		t.Fatal("revoked transfer continued", got.err)
	}
}
