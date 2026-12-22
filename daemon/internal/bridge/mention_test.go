package bridge

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
)

func TestMentionNegotiationAndSinglePermit(t *testing.T) {
	l := startIPC(t, t.TempDir())
	hello := message{Op: "hello", Account: strings.Repeat("c", 64), UID: 99910355, Build: 3240, M3: true, M4: true, Phase2: true, RoomMention: true}
	for i := 0; i < 3; i++ {
		legacy := hello
		switch i {
		case 0:
			legacy.M3 = false
		case 1:
			legacy.M4 = false
		case 2:
			legacy.Phase2 = false
		}
		if bound := exchange(t, l.pair(t), legacy, "bound"); bound.RoomMention {
			t.Fatal("mention negotiated without its base capabilities")
		}
	}
	newHook := l.pair(t)
	bound := exchange(t, newHook, hello, "bound")
	if !bound.RoomMention {
		t.Fatal("mention negotiation was lost")
	}
	assertCapability := func(want bool) {
		t.Helper()
		for _, capability := range l.Capabilities() {
			if capability.Name == "room_mention" {
				if !want || capability.Direction != "send" || !capability.Enabled {
					t.Fatal("unexpected room mention capability", capability)
				}
				return
			}
		}
		if want {
			t.Fatal("supported room mention capability was hidden")
		}
	}
	assertCapability(true)
	b := bound.Binding
	l.ConfigureDelivery(func() ledger.DeliveryPolicy {
		return ledger.DeliveryPolicy{OwnerPin: ledger.FavoriteOwner(b, "alice"), KeyHex: strings.Repeat("a1", 32), AllowExternal: true}
	})
	if err := l.ReplacePeople(model.NativeClient, b, []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	request := model.ActionRequest{
		Binding: b, Target: model.Target{Type: "room", ID: "123@chatroom"}, Action: "send",
		Content:  model.Content{Type: "mention", Text: "@测试成员\u2005你好", MemberID: "alice"},
		Deadline: time.Now().Add(5 * time.Minute).UTC().Truncate(time.Second), OfflinePolicy: "reject",
		Delivery: &model.Delivery{Channel: "webui", OwnerID: "alice", Confirmation: strings.Repeat("b", 64)},
	}
	sign := func(key string) model.ActionRequest {
		r := request
		d := *r.Delivery
		hash := sha256.Sum256([]byte(r.Content.Text))
		fields := []string{"wn-delivery-mention-v1", b.LedgerID, b.InstallationID, b.AccountID, strconv.FormatInt(b.Epoch, 10),
			key, d.Channel, d.OwnerID, "", d.Confirmation, r.Target.Type, r.Target.ID, r.Content.Type,
			hex.EncodeToString(hash[:]), "", "", strconv.FormatInt(r.Deadline.Unix(), 10), r.OfflinePolicy, "", r.Content.MemberID}
		mac := hmac.New(sha256.New, bytes.Repeat([]byte{0xa1}, 32))
		mac.Write([]byte(strings.Join(fields, "\n")))
		d.Signature = hex.EncodeToString(mac.Sum(nil))
		r.Delivery = &d
		return r
	}
	action, replay, err := l.Submit(model.NativeClient, "mention-1", sign("mention-1"))
	if err != nil || replay {
		t.Fatal("negotiated action not accepted", err)
	}
	legacyHook := l.pair(t)
	legacyHello := hello
	legacyHello.RoomMention = false
	if r := exchange(t, legacyHook, legacyHello, "bound"); r.RoomMention || r.Binding != b {
		t.Fatal("wrong compatibility fence")
	}
	assertCapability(false)
	if _, _, err := l.Submit(model.NativeClient, "mention-2", sign("mention-2")); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("original text fallback or unsupported queue", err)
	}
	if prior, replay, err := l.Submit(model.NativeClient, "mention-1", sign("mention-1")); err != nil || !replay || prior != action {
		t.Fatal("same-key replay lost after downgrade", err)
	}
	poll := hookCommand(b, "poll", "")
	scan := hookCommand(b, "incoming", "")
	scan.Unavailable = true
	exchange(t, legacyHook, poll, "inbox")
	exchange(t, legacyHook, scan, "recorded")
	plain, _, err := l.Submit("mac-lab", "legacy", sendRequest(b))
	if err != nil {
		t.Fatal(err)
	}
	if got := exchange(t, legacyHook, poll, "prepare"); got.ID != plain.ActionID || got.Content.Type != "text" || got.MemberID != "" {
		t.Fatal("a downgraded hook received new work or blocked the old path")
	}
	if _, err := l.Cancel("mac-lab", b, plain.ActionID); err != nil {
		t.Fatal(err)
	}
	if got, err := l.Get(model.NativeClient, b, action.ActionID); err != nil || got.State != "queued" {
		t.Fatal("mention got selected on unsupported hook", err)
	}
	newHook = l.pair(t)
	exchange(t, newHook, hello, "bound")
	exchange(t, newHook, poll, "inbox")
	exchange(t, newHook, scan, "recorded")
	if got := exchange(t, newHook, poll, "prepare"); got.ID != action.ActionID || !got.Content.Equal(request.Content) || !got.Controlled {
		t.Fatal("mention content or identity changed")
	}
	permitMessage := hookCommand(b, "permit", action.ActionID)
	permit := exchange(t, newHook, permitMessage, "permit")
	if permit.MemberID != request.Content.MemberID || permit.Target != request.Target.ID || permit.Permit == "" {
		t.Fatal("permit omitted the pinned member or room")
	}
	exchange(t, newHook, permitMessage, "denied")
	report := hookCommand(b, "report", action.ActionID)
	report.Permit, report.Native, report.State = permit.Permit, "771", "unknown"
	exchange(t, newHook, report, "recorded")
	if _, err := l.Reconcile(model.NativeClient, b, action.ActionID); err != nil {
		t.Fatal(err)
	}
	if got := exchange(t, newHook, poll, "query"); got.ID != action.ActionID || got.Native != "771" || !got.Content.Equal(request.Content) || got.Permit != permit.Permit {
		t.Fatal("receipt lookup lost the original mention information")
	}
	exchange(t, newHook, permitMessage, "denied")
}

func TestCronBatchMentionIPCThroughDowngradeAndReceiptRecovery(t *testing.T) {
	l := startIPC(t, t.TempDir())
	hello := message{Op: "hello", Account: strings.Repeat("c", 64), UID: 99910355, Build: 3240, M3: true, M4: true,
		Phase2: true, RoomMention: true, RoomMentionBatch: true}
	checkCaps := func(batch bool) {
		t.Helper()
		caps := map[string]bool{}
		for _, c := range l.Capabilities() {
			if c.Name == "owner_dm_direct" || c.Name == "owner_room_direct" || c.Name == "room_mention_batch" || c.Name == "room_mention_cron" {
				if c.Direction != "send" || !c.Enabled || caps[c.Name] {
					t.Fatal("unexpected capability", c)
				}
				caps[c.Name] = true
			}
		}
		if !caps["owner_dm_direct"] || !caps["owner_room_direct"] || caps["room_mention_batch"] != batch || caps["room_mention_cron"] != batch {
			t.Fatal("incorrect negotiated capabilities", caps)
		}
	}
	withoutBase := hello
	withoutBase.RoomMention = false
	if exchange(t, l.pair(t), withoutBase, "bound").RoomMentionBatch {
		t.Fatal("negotiated batch without the base capability")
	}
	checkCaps(false)
	bound := exchange(t, l.pair(t), hello, "bound")
	if !bound.RoomMentionBatch {
		t.Fatal("batch support not negotiated")
	}
	checkCaps(true)
	b := bound.Binding
	l.ConfigureDelivery(func() ledger.DeliveryPolicy {
		return ledger.DeliveryPolicy{OwnerPin: ledger.FavoriteOwner(b, "alice"), KeyHex: strings.Repeat("a1", 32), AllowProactiveExternal: true}
	})
	if err := l.ReplacePeople(model.NativeClient, b, []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	r := model.ActionRequest{
		Binding: b, Target: model.Target{Type: "room", ID: "123@chatroom"}, Action: "send",
		Content:  model.Content{Type: "mention", Text: "@甲\u2005@乙\u2005", MemberIDs: []string{"wxid_a", "wxid_b"}},
		Deadline: time.Now().Add(5 * time.Minute).UTC().Truncate(time.Second), OfflinePolicy: "reject",
		Delivery: &model.Delivery{Channel: "cron", OwnerID: "alice", Confirmation: strings.Repeat("b", 64)},
	}
	const key = "batch-3"
	hash := sha256.Sum256([]byte(r.Content.Text))
	fields := []string{"wn-delivery-mention-v2", b.LedgerID, b.InstallationID, b.AccountID, strconv.FormatInt(b.Epoch, 10),
		key, "cron", "alice", "", r.Delivery.Confirmation, r.Target.Type, r.Target.ID, "mention", hex.EncodeToString(hash[:]),
		"", "", strconv.FormatInt(r.Deadline.Unix(), 10), "reject", "", "wxid_a", "wxid_b"}
	mac := hmac.New(sha256.New, bytes.Repeat([]byte{0xa1}, 32))
	mac.Write([]byte(strings.Join(fields, "\n")))
	r.Delivery.Signature = hex.EncodeToString(mac.Sum(nil))
	a, replay, err := l.Submit(model.NativeClient, key, r)
	if err != nil || replay {
		t.Fatal("batch mention not accepted", err)
	}
	legacy := hello
	legacy.RoomMentionBatch = false
	exchange(t, l.pair(t), legacy, "bound")
	checkCaps(false)
	if _, _, err := l.Submit(model.NativeClient, "another-batch", r); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("legacy hook offered a batch operation", err)
	}
	if prior, replay, err := l.Submit(model.NativeClient, key, r); err != nil || !replay || prior != a {
		t.Fatal("replay failed after downgrade", err)
	}
	hook := l.pair(t)
	exchange(t, hook, hello, "bound")
	poll := hookCommand(b, "poll", "")
	scan := hookCommand(b, "incoming", "")
	scan.Unavailable = true
	exchange(t, hook, poll, "inbox")
	exchange(t, hook, scan, "recorded")
	if prep := exchange(t, hook, poll, "prepare"); prep.ID != a.ActionID || !prep.Content.Equal(r.Content) {
		t.Fatal("batch preparation lost recipients")
	}
	msg := hookCommand(b, "permit", a.ActionID)
	permit := exchange(t, hook, msg, "permit")
	if permit.MemberID != "" || !slices.Equal(permit.MemberIDs, r.Content.MemberIDs) || permit.Permit == "" {
		t.Fatal("batch permit lost recipients")
	}
	exchange(t, hook, msg, "denied")
	report := hookCommand(b, "report", a.ActionID)
	report.Permit, report.Native, report.State = permit.Permit, "772", "unknown"
	exchange(t, hook, report, "recorded")
	exchange(t, l.pair(t), legacy, "bound")
	if _, err := l.Reconcile(model.NativeClient, b, a.ActionID); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("receipt lookup reached a legacy hook", err)
	}
	hook = l.pair(t)
	exchange(t, hook, hello, "bound")
	exchange(t, hook, poll, "inbox")
	exchange(t, hook, scan, "recorded")
	if _, err := l.Reconcile(model.NativeClient, b, a.ActionID); err != nil {
		t.Fatal(err)
	}
	if q := exchange(t, hook, poll, "query"); q.ID != a.ActionID || q.Native != "772" || !q.Content.Equal(r.Content) || q.Permit != permit.Permit {
		t.Fatal("batch receipt lost original member list")
	}
	exchange(t, hook, msg, "denied")
	report.State = "sent"
	exchange(t, hook, report, "recorded")
	if final, replay, err := l.Submit(model.NativeClient, key, r); err != nil || !replay || final.ActionID != a.ActionID || final.State != "sent" {
		t.Fatal("retry failed to recover batch receipt", err)
	}
}

func TestOwnerCapabilitiesFollowCurrentPeer(t *testing.T) {
	l := startIPC(t, t.TempDir())
	hello := message{Op: "hello", Account: strings.Repeat("c", 64), UID: 99910355, Build: 3240,
		M3: true, M4: true, Phase2: true, Favorites: true}
	for _, flags := range [][2]bool{{false, true}, {true, true}, {true, false}} {
		hello.M3, hello.Favorites = flags[0], flags[1]
		exchange(t, l.pair(t), hello, "bound")
		want := map[string]bool{
			"owner_room_direct/send": hello.M3,
			"favorites_owner/read":   hello.M3 && hello.Favorites,
			"favorites_owner/send":   hello.M3 && hello.Favorites,
		}
		for _, c := range l.Capabilities() {
			if c.Name == "owner_room_direct" || c.Name == "favorites_owner" {
				k := c.Name + "/" + c.Direction
				if !c.Enabled || !want[k] || c.MaxBytes != 0 || len(c.MIMETypes) != 0 {
					t.Fatal("stale, duplicate or unexpected owner capability", c)
				}
				delete(want, k)
			}
		}
		for name, required := range want {
			if required {
				t.Fatal("missing owner capability", name)
			}
		}
	}
}
