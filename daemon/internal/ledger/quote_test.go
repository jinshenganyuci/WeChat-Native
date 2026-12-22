package ledger

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestQuotedPreviewIsSeparateAndBounded(t *testing.T) {
	s, b, _ := setup(t)
	grant(t, s, b, "friend")
	m := incomingDM("55", "friend")
	m.Kind, m.Text = "quote", "answer"
	for _, q := range []*model.Quoted{
		nil,
		{MessageID: "55", Kind: "unknown"},
		{MessageID: "042", Kind: "unknown"},
		{MessageID: "9223372036854775808", Kind: "unknown"},
		{MessageID: "42", Kind: "unknown", Text: "private"},
		{MessageID: "42", Kind: "unknown", Available: true},
		{MessageID: "42", Kind: "video", Available: true, Text: "path"},
		{MessageID: "42", Kind: "text", Available: true, Text: strings.Repeat("字", 8001)},
	} {
		m.Quoted = q
		if err := s.Incoming(native, b, m); !errors.Is(err, model.ErrInvalid) {
			t.Fatal("invalid preview accepted", err)
		}
	}
	m.Kind = "text"
	m.Quoted = &model.Quoted{MessageID: "42", Kind: "unknown"}
	if err := s.Incoming(native, b, m); !errors.Is(err, model.ErrInvalid) {
		t.Fatal("preview attached to ordinary message", err)
	}
	m.Kind = "quote"
	oneMessage(t, s, b, m)
	p, err := s.Events(native, b, 0, 1)
	if err != nil || len(p.Items) != 1 {
		t.Fatal(err)
	}
	var body struct {
		Quoted map[string]any
		Text   string
	}
	if json.Unmarshal(p.Items[0].Data, &body) != nil || body.Text != "answer" || body.Quoted["available"] != false ||
		body.Quoted["kind"] != "unknown" || body.Quoted["message_id"] != "42" || len(body.Quoted) != 3 {
		t.Fatal("unavailable quote leaked text or changed reply")
	}
}

func TestQuoteAuthorizationAndLateReceipt(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend", "other")
	m := roomQuestion("9223372036854775807")
	m.Kind = "quote"
	m.Quoted = &model.Quoted{MessageID: "65", Kind: "text", Text: "original", Available: true}
	r := request(b)
	r.Content.Type = "quote"
	r.Target = m.Conversation
	if _, _, err := s.Submit(native, "missing", r); !errors.Is(err, model.ErrInvalid) {
		t.Fatal("quote without event accepted", err)
	}
	r.ReplyToEventID = oneMessage(t, s, b, m)
	denied(t, s, owner, r)
	for _, target := range []model.Target{
		{Type: "contact", ID: "filehelper"},
		{Type: "contact", ID: "friend"},
		{Type: "room", ID: "other@chatroom"},
	} {
		bad := r
		bad.Target = target
		denied(t, s, native, bad)
	}
	bad := r
	bad.ReplyToEventID = oneMessage(t, s, b, roomQuestion("not-a-native-id"))
	denied(t, s, native, bad)
	a := submitReply(t, s, "quote", r)
	bad.ReplyToEventID = oneMessage(t, s, b, roomQuestion("87"))
	if _, _, err := s.Submit(native, "quote", bad); !errors.Is(err, model.ErrConflict) {
		t.Fatal("source missing from idempotency hash", err)
	}
	w := authorize(t, s, a)
	if w.QuoteMessageID != m.MessageID {
		t.Fatal("wrong source, quoted the nested preview")
	}
	report := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, NativeID: "1234", State: "unknown"}
	if _, err := s.Report(report); err != nil {
		t.Fatal(err)
	}
	grant(t, s, b, "other")
	grant(t, s, b, "friend", "other")
	denied(t, s, native, r)
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	now := time.Now().UTC().Add(2 * time.Hour)
	s.now = func() time.Time { return now }
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("unknown became dispatchable", err)
	}
	if _, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrConflict) {
		t.Fatal("second permit granted", err)
	}
	if prior, replay, err := s.Submit(native, "quote", r); err != nil || !replay || prior.State != "unknown" {
		t.Fatal("same-key recovery failed", err)
	}
	checks, err := s.PendingReconcile(b, 1)
	if err != nil || len(checks) != 1 || checks[0].QuoteMessageID != m.MessageID || checks[0].Permit != w.Permit {
		t.Fatal("automatic read lost source", err)
	}
	if q, err := s.LookupReconcile(native, b, a.ActionID); err != nil || q.QuoteMessageID != m.MessageID {
		t.Fatal("manual read lost source", err)
	}
	now = now.Add(8 * 24 * time.Hour)
	if err := s.Prune(); err != nil {
		t.Fatal(err)
	}
	if _, err := s.LookupReconcile(native, b, a.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("pruned source still available", err)
	}
	if prior, err := s.Get(native, b, a.ActionID); err != nil || prior.State != "unknown" {
		t.Fatal("pruning changed unknown status", err)
	}
}

func TestQuoteFreshnessCheckedAtPermit(t *testing.T) {
	s, b, _ := setup(t)
	grant(t, s, b, "friend")
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	m := incomingDM("10", "friend")
	m.Kind, m.Text = "video", ""
	r := request(b)
	r.ReplyToEventID = oneMessage(t, s, b, m)
	r.Target, r.Content.Type = m.Conversation, "quote"
	now = now.Add(replyWindow - time.Minute)
	r.Deadline = now.Add(5 * time.Minute)
	a := submitReply(t, s, "fresh", r)
	if w, err := s.Prepare(b); err != nil || w.QuoteMessageID != m.MessageID {
		t.Fatal("could not quote a video event", err)
	}
	now = now.Add(time.Minute)
	if _, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("expired quote permitted", err)
	}
	denied(t, s, native, r)
}

func TestGrantedFriendQuoteOnlyAuthorizesReplyInTheOriginRoom(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair = "active-pair"
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	m := roomQuestion("201")
	m.SenderID, m.LocalID, m.Kind = "second", 1, "quote"
	m.Quoted = &model.Quoted{MessageID: "198", Kind: "file", Available: true}
	if err := s.AcceptInbox(b, 0, gen, 1, []model.Inbound{m}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("missing native room quote", err)
	}
	r := request(b)
	r.Target, r.Content.Type, r.ReplyToEventID = m.Conversation, "quote", page.Items[0].EventID
	p.ActivePair = ""
	denied(t, s, native, r)
	p.ActivePair = "active-pair"
	denied(t, s, owner, r)
	bad := r
	bad.Target.ID = "different@chatroom"
	denied(t, s, native, bad)
	bad.Target = model.Target{Type: "contact", ID: "second"}
	denied(t, s, native, bad)
	m.MessageID = "202"
	bad.Target, bad.ReplyToEventID = r.Target, oneMessage(t, s, b, m)
	denied(t, s, native, bad)
	// A native reply does not require legacy global delivery or the owner's
	// proactive send permission. The nested media never becomes the target.
	a := submitReply(t, s, "friend-quote", r)
	w := authorize(t, s, a)
	if w.QuoteMessageID != "201" || w.Request.Target != r.Target {
		t.Fatal("wrong group or nested reference used")
	}
	if _, err := s.Report(model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit,
		NativeID: "43", State: "sent"}); err != nil {
		t.Fatal(err)
	}
	p.AllowProactiveExternal = true
	cross := deliveryRequest(b, "owner_room", "another@chatroom")
	cross.Delivery.OriginEventID, cross.Delivery.Confirmation = r.ReplyToEventID, strings.Repeat("a", 64)
	denied(t, s, native, signDelivery("denied", cross))
	r.Content.Type = "text"
	next := submitReply(t, s, "friend-more", r)
	grant(t, s, b, "friend")
	if got, err := s.Get(native, b, next.ActionID); err != nil || got.State != "cancelled" {
		t.Fatal("revoked friend retained queued reply", err)
	}
	grant(t, s, b, "friend", "second")
	denied(t, s, native, r)
}
