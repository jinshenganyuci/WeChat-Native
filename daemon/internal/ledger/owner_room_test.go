package ledger

import (
	"errors"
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
	r := request(b)
	r.Target, r.ReplyToEventID, r.Deadline = mine.Conversation, page.Items[0].EventID, now.Add(2*time.Hour)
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
		{"source-expired", func() { now = now.Add(replyWindow) }},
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
