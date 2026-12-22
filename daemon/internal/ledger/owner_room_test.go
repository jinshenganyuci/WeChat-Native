package ledger

import (
	"errors"
	"strconv"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestOwnerRoomReplyPolicy(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	now := time.Now().UTC().Truncate(time.Second)
	s.now = func() time.Time { return now }
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	mine, other := roomQuestion("101"), roomQuestion("102")
	mine.LocalID, other.LocalID, other.SenderID = 1, 2, "second"
	dm := incomingDM("103", "second")
	dm.LocalID = 3
	unverified := roomQuestion("104")
	unverified.LocalID, unverified.MentionsVerified = 4, false
	if err := s.AcceptInbox(b, 0, gen, 4, []model.Inbound{mine, other, dm, unverified}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 3 {
		t.Fatalf("expected three verified inbox events: %d, %v", len(page.Items), err)
	}
	imported := roomQuestion("105")
	imported.LocalID = 5 // Incoming must strip this locator instead of trusting it.
	importedEvent := oneMessage(t, s, b, imported)
	// Finish a long-running task near the end of the event's lifetime.
	now = now.Add(replyWindow - time.Minute)
	r := request(b)
	r.Target, r.ReplyToEventID, r.Deadline = mine.Conversation, page.Items[0].EventID, now.Add(5*time.Minute)
	denied(t, s, native, r)
	p.AllowOwnerRoomReplies = true

	for _, tc := range []struct {
		name   string
		target model.Target
		event  string
	}{
		{"different room", model.Target{Type: "room", ID: "456@chatroom"}, r.ReplyToEventID},
		{"non-owner in room", mine.Conversation, page.Items[1].EventID},
		{"non-owner direct conversation", dm.Conversation, page.Items[2].EventID},
		{"direct message as room evidence", mine.Conversation, page.Items[2].EventID},
		{"imported without native locator", mine.Conversation, importedEvent},
		{"no inbound event", mine.Conversation, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bad := r
			bad.Target, bad.ReplyToEventID = tc.target, tc.event
			denied(t, s, native, bad)
		})
	}
	denied(t, s, owner, r)
	denied(t, s, native, signDelivery("denied", deliveryRequest(b, "cron", mine.Conversation.ID)))

	a := submitReply(t, s, "owner-room", r)
	w := authorize(t, s, a)
	if w.QuoteMessageID != "" || w.Request.Target != mine.Conversation {
		t.Fatal("plain reply changed target or acquired a quote")
	}
	receipt := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, NativeID: "71", State: "submitting"}
	if got, err := s.Report(receipt); err != nil || got.State != "submitting" {
		t.Fatalf("bind native message: %s, %v", got.State, err)
	}
	receipt.State = "sent"
	if got, err := s.Report(receipt); err != nil || got.State != "sent" {
		t.Fatalf("record delivery: %s, %v", got.State, err)
	}
	quoted := r
	quoted.Content.Type = "quote"
	if got := authorize(t, s, submitReply(t, s, "owner-quote", quoted)); got.QuoteMessageID != mine.MessageID {
		t.Fatal("quote lost its original room message")
	}

	for _, tc := range []struct {
		key    string
		revoke func()
	}{
		{"switch-off", func() { p.AllowOwnerRoomReplies = false }},
		{"owner-change", func() { p.OwnerPin = FavoriteOwner(b, "second") }},
		{"source-expired", func() { now = now.Add(time.Minute) }},
	} {
		t.Run(tc.key, func(t *testing.T) {
			previousPolicy, previousTime := *p, now
			defer func() { *p, now = previousPolicy, previousTime }()
			a := submitReply(t, s, tc.key, r)
			if w, err := s.Prepare(b); err != nil || w.Action.ActionID != a.ActionID || w.Action.State != "preparing" {
				t.Fatalf("prepare: %s, %v", w.Action.State, err)
			}
			tc.revoke()
			if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
				t.Fatalf("expected permit rejection: %s, %v", w.Action.State, err)
			}
			denied(t, s, native, r)
		})
	}
	grant(t, s, b, "second")
	grant(t, s, b, "friend", "second")
	denied(t, s, native, r)
}

func TestOwnerRoomDirectSendsAcrossChatsWithReceipts(t *testing.T) {
	s, b, _ := setup(t)
	policy := testDeliveryPolicy(s, b)
	events := favoriteEvents(t, s, b)
	origin := events[2]
	// A late result still has a valid origin. Only the send itself gets a new deadline.
	now := origin.OccurredAt.Add(6 * 24 * time.Hour)
	s.now = func() time.Time { return now }
	file := deliveryRequest(b, "owner_room", "wxid_target")
	file.Content = model.Content{Type: "file", MediaID: "m_example", SHA256: strings.Repeat("a", 64)}
	follow := deliveryRequest(b, "owner_room", "wxid_target")
	follow.Content.Text = "这是最新版。"
	batch := batchRequest(b)
	batch.Target.ID = "another@chatroom"
	requests := []model.ActionRequest{deliveryRequest(b, "owner_room", "friend"),
		deliveryRequest(b, "owner_room", "filehelper"), file, follow, mentionRequest(b), batch}
	current := model.HookSupport{Phase2: true, RoomMention: true, RoomMentionBatch: true}
	var previous string
	for i, r := range requests {
		if i == 2 {
			policy.AllowProactiveExternal = true
		}
		r.Deadline = now.Add(5 * time.Minute).Truncate(time.Second)
		r.Delivery.Channel = "owner_room"
		r.Delivery.OriginEventID = origin.EventID
		r.Delivery.Confirmation = strings.Repeat("b", 64)
		r.DependsOnActionID = previous
		key := "owner-group-" + strconv.Itoa(i)
		signed := signDelivery(key, r)
		a := submitReply(t, s, key, signed)
		prep, err := s.PrepareCompatible(b, current)
		if err != nil || prep.Action.ActionID != a.ActionID || !prep.Request.Content.Equal(r.Content) || prep.Request.Target != r.Target {
			t.Fatal("signed owner room action lost content or recipient", i, err)
		}
		w, err := s.Permit(b, a.ActionID)
		if err != nil || w.Permit == "" || w.QuoteMessageID != "" {
			t.Fatal("missing direct action permit", i, err)
		}
		if _, err := s.Report(model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit,
			NativeID: strconv.Itoa(1000 + i), State: "sent"}); err != nil {
			t.Fatal("owner delivery receipt rejected", err)
		}
		if got, replay, err := s.Submit(native, key, signed); err != nil || !replay || got.ActionID != a.ActionID || got.State != "sent" {
			t.Fatal("retry did not recover the original receipt", i, err)
		}
		previous = a.ActionID
	}
}

func TestOwnerRoomDirectRequiresRealOwnerEventAtEachStage(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	mine, other, dm := roomQuestion("201"), roomQuestion("202"), incomingDM("203", "friend")
	mine.LocalID, mine.Text = 1, "继续发吧"
	other.LocalID, other.SenderID, dm.LocalID = 2, "second", 3
	if err := s.AcceptInbox(b, 0, gen, 3, []model.Inbound{mine, other, dm}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 3 {
		t.Fatal("missing test inbox events", err)
	}
	origin := page.Items[0]
	r := deliveryRequest(b, "owner_room", "external@chatroom")
	r.Delivery.OriginEventID, r.Delivery.Confirmation = origin.EventID, strings.Repeat("a", 64)
	p.AllowOwnerRoomReplies = true
	denied(t, s, native, signDelivery("denied", r))
	p.AllowOwnerRoomReplies, p.AllowProactiveExternal = false, true
	denied(t, s, owner, signDelivery("denied", r))
	imported := oneMessage(t, s, b, roomQuestion("204"))
	for _, source := range []string{"", strings.Repeat("0", 48), page.Items[1].EventID, page.Items[2].EventID, imported} {
		bad := signDelivery("denied", r)
		bad.Delivery.OriginEventID = source
		denied(t, s, native, signDelivery("denied", bad))
	}
	for _, proof := range []string{"", strings.Repeat("0", 63), strings.Repeat("A", 64), origin.EventID + ":11223344"} {
		bad := signDelivery("denied", r)
		bad.Delivery.Confirmation = proof
		denied(t, s, native, signDelivery("denied", bad))
	}
	bad := signDelivery("denied", r)
	bad.Delivery.Channel = "owner_dm"
	denied(t, s, native, signDelivery("denied", bad))
	bad = signDelivery("denied", r)
	bad.Target.ID = "another@chatroom"
	denied(t, s, native, bad)
	bad = signDelivery("denied", r)
	bad.Delivery.OwnerID = "second"
	denied(t, s, native, signDelivery("denied", bad))
	now := origin.OccurredAt.Add(7*24*time.Hour - time.Minute)
	s.now = func() time.Time { return now }
	r.Deadline = now.Add(5 * time.Minute).Truncate(time.Second)
	for _, tc := range []struct {
		key    string
		revoke func()
	}{
		{"external-off", func() { p.AllowProactiveExternal = false }},
		{"owner-rotated", func() { p.OwnerPin = FavoriteOwner(b, "second") }},
		{"event-expired", func() { now = now.Add(time.Minute) }},
	} {
		t.Run(tc.key, func(t *testing.T) {
			previous, clock := *p, now
			defer func() { *p, now = previous, clock }()
			a := submitReply(t, s, tc.key, signDelivery(tc.key, r))
			if w, err := s.Prepare(b); err != nil || w.Action.ActionID != a.ActionID {
				t.Fatal("could not prepare signed owner command", err)
			}
			tc.revoke()
			if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
				t.Fatal("invalid source reached the WeChat sender", err)
			}
			denied(t, s, native, signDelivery("denied", r))
		})
	}
	a := submitReply(t, s, "revoked", signDelivery("revoked", r))
	grant(t, s, b, "second")
	grant(t, s, b, "friend", "second")
	if got, err := s.Get(native, b, a.ActionID); err != nil || got.State != "cancelled" {
		t.Fatal("revoked owner retained a queued command", err)
	}
	denied(t, s, native, signDelivery("denied", r))
}

func TestOwnerRoomFollowupAuthorizesOnlyTheVerifiedSender(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair, p.AllowProactiveExternal = "current-pair", true
	now := time.Now().UTC().Truncate(time.Second)
	s.now = func() time.Time { return now }
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	start := roomQuestion("301")
	start.LocalID, start.CreatedMS = 1, now.UnixMilli()
	if err := s.AcceptInbox(b, 0, gen, 1, []model.Inbound{start}); err != nil {
		t.Fatal(err)
	}
	now = now.Add(10 * time.Second)
	other := roomQuestion("302")
	other.LocalID, other.CreatedMS, other.SenderID = 2, now.UnixMilli(), "second"
	next := model.Inbound{LocalID: 3, MessageID: "303", CreatedMS: now.UnixMilli(), Direction: "incoming",
		Kind: "text", Text: "继续发吧", Conversation: start.Conversation, SenderID: start.SenderID, OwnerFollowup: start.MessageID}
	if err := s.AcceptInbox(b, 1, gen, 3, []model.Inbound{other, next}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 3 {
		t.Fatal("missing authenticated followup", err)
	}
	// Completing an accepted command may take longer than the conversation
	// window. The model's words play no part in granting the permit.
	now = now.Add(2 * time.Hour)
	r := deliveryRequest(b, "owner_room", "wxid_target")
	r.Deadline = now.Add(5 * time.Minute)
	r.Delivery.OriginEventID, r.Delivery.Confirmation = page.Items[1].EventID, strings.Repeat("b", 64)
	denied(t, s, native, signDelivery("denied", r))
	r.Delivery.OriginEventID = page.Items[2].EventID
	a := submitReply(t, s, "followup", signDelivery("followup", r))
	if w := authorize(t, s, a); w.Request.Target != r.Target {
		t.Fatal("authorized followup lost its destination")
	}
}
