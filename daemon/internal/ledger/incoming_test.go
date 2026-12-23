package ledger

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

const native = model.NativeClient

func grant(t *testing.T, s *Store, b model.Binding, people ...string) {
	t.Helper()
	if err := s.ReplacePeople(native, b, people); err != nil {
		t.Fatal(err)
	}
	got, err := s.People(native, b)
	if err != nil || !slices.Equal(got, people) {
		t.Fatal("wrong grant after replace", got, err)
	}
}

func incomingDM(id, sender string) model.Inbound {
	return model.Inbound{MessageID: id, Direction: "incoming", SenderID: sender, Kind: "text", Text: "@bot 你好",
		Conversation: model.Target{Type: "contact", ID: sender}}
}

func roomQuestion(id string) model.Inbound {
	m := incomingDM(id, "friend")
	m.Conversation = model.Target{Type: "room", ID: "123@chatroom"}
	m.NativeMentions = []string{"wxid_bot"}
	m.MentionsVerified, m.MentionsSelf = true, true
	return m
}

func oneMessage(t *testing.T, s *Store, b model.Binding, m model.Inbound) string {
	t.Helper()
	before, err := s.Range(native, b)
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Incoming(native, b, m); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, before.Latest, 1)
	if err != nil || len(page.Items) != 1 || page.NextAfter != before.Latest+1 || page.HasMore || page.Items[0].Type != "message" {
		t.Fatalf("expected one new event: %+v %v", page, err)
	}
	e := page.Items[0]
	var got model.Inbound
	if json.Unmarshal(e.Data, &got) != nil || got.MessageID != m.MessageID || got.NativeMentions == nil ||
		got.Conversation != m.Conversation || got.MentionsSelf != m.MentionsSelf || got.Text != m.Text {
		t.Fatal("wrong native evidence", got)
	}
	return e.EventID
}

func submitReply(t *testing.T, s *Store, key string, r model.ActionRequest) model.Action {
	t.Helper()
	a, replay, err := s.Submit(native, key, r)
	if err != nil || replay || a.State != "queued" {
		t.Fatal("expected new reply", a, replay, err)
	}
	return a
}

func denied(t *testing.T, s *Store, client string, r model.ActionRequest) {
	t.Helper()
	if _, _, err := s.Submit(client, "denied", r); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("expected denied", err)
	}
}

func TestIncomingRequiresActorEvidence(t *testing.T) {
	s, b, _ := setup(t)
	grant(t, s, b, "friend")
	for _, mutate := range []func(*model.Inbound){
		func(m *model.Inbound) { m.SenderID = "stranger" },
		func(m *model.Inbound) { m.Direction = "outgoing" },
		func(m *model.Inbound) { m.MentionsSelf = false },
		func(m *model.Inbound) { m.MentionsVerified = false },
		func(m *model.Inbound) { m.MentionsAll = true },
		func(m *model.Inbound) { m.NativeMentions = nil },
		func(m *model.Inbound) { m.NativeMentions = []string{"ALL", "bot"} },
		func(m *model.Inbound) { m.NativeMentions = []string{"bot", "bot"} },
		func(m *model.Inbound) { m.NativeMentions = []string{"friend"} },
		func(m *model.Inbound) { m.Conversation.ID = "@chatroom" },
		func(m *model.Inbound) { m.Conversation.ID = "other" },
		func(m *model.Inbound) { *m = incomingDM("dm", "stranger") },
		func(m *model.Inbound) { *m = incomingDM("dm", "friend"); m.Conversation.ID = "other" },
	} {
		m := roomQuestion("ignored")
		mutate(&m)
		if err := s.Incoming(native, b, m); err != nil {
			t.Fatal(err)
		}
	}
	if r, err := s.Range(native, b); err != nil || r.Latest != 0 {
		t.Fatal("untrusted event reached stream", r, err)
	}
	m := roomQuestion("1")
	if err := s.Incoming(owner, b, m); !errors.Is(err, model.ErrForbidden) {
		t.Fatal(err)
	}
	if err := s.ReplacePeople(owner, b, []string{"friend"}); !errors.Is(err, model.ErrForbidden) {
		t.Fatal(err)
	}
	if _, err := s.People(owner, b); !errors.Is(err, model.ErrForbidden) {
		t.Fatal(err)
	}
	for _, bad := range [][]string{{"all"}, {"filehelper"}, {"abc@chatroom"}, {"gh_reserved"}, {"a/a"}, {"friend", "friend"}, {"a b"}, {strings.Repeat("x", 129)}, make([]string, maxPeople+1)} {
		if err := s.ReplacePeople(native, b, bad); !errors.Is(err, model.ErrInvalid) {
			t.Fatal("invalid person list accepted", err)
		}
	}
	oneMessage(t, s, b, m)
	oneMessage(t, s, b, incomingDM("2", "friend"))
	for _, kind := range []string{"image", "native_gif", "file"} {
		x := incomingDM(kind, "friend")
		x.Kind, x.Text = kind, ""
		oneMessage(t, s, b, x)
	}
	if p, err := s.Events(owner, b, 0, 10); err != nil || len(p.Items) != 0 {
		t.Fatal("message leaked to M2", err)
	}
}

func TestOwnerBotQuoteRequiresPinnedOwnerAndExactMarker(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair = "pair-a"
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	base := model.Inbound{LocalID: 1, MessageID: "501", Direction: "incoming",
		SenderID: "friend", Kind: "quote", Text: "继续",
		Conversation:   model.Target{Type: "room", ID: "123@chatroom"},
		NativeMentions: []string{}, MentionsVerified: false, MentionsSelf: false, MentionsAll: false,
		Quoted:        &model.Quoted{MessageID: "500", Kind: "text", Text: "bot reply", Available: true},
		OwnerBotQuote: "500"}
	if err := s.AcceptInbox(b, 0, gen, 1, []model.Inbound{base}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 1 {
		t.Fatalf("owner bot quote not accepted: %d %v", len(page.Items), err)
	}
	// A granted friend cannot mint the owner marker, and a regular owner
	// quote without the phone proof remains ignored.
	after := int64(1)
	for _, m := range []model.Inbound{
		func() model.Inbound { x := base; x.LocalID, x.MessageID, x.SenderID = 2, "502", "second"; return x }(),
		func() model.Inbound { x := base; x.LocalID, x.MessageID, x.OwnerBotQuote = 3, "503", ""; return x }(),
	} {
		if err := s.AcceptInbox(b, after, gen, m.LocalID, []model.Inbound{m}); err != nil {
			t.Fatal(err)
		}
		after = m.LocalID
	}
	page, err = s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 1 {
		t.Fatalf("forged owner quote reached stream: %d %v", len(page.Items), err)
	}
}

func TestIncomingRollbackRetryAndBinding(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	m := roomQuestion("m")
	if _, err := s.db.Exec("CREATE TEMP TRIGGER fail_marker BEFORE INSERT ON incoming BEGIN SELECT RAISE(ABORT,'injected'); END"); err != nil {
		t.Fatal(err)
	}
	if err := s.Incoming(native, b, m); err == nil {
		t.Fatal("marker error not propagated")
	}
	if _, err := s.db.Exec("DROP TRIGGER fail_marker"); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 24; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := s.Incoming(native, b, m); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if err := s.Ack(native, b, 1); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	if err := s.Incoming(native, b, m); err != nil {
		t.Fatal(err)
	}
	p, err := s.Events(native, b, 0, 20)
	if err != nil || p.NextAfter != 1 || len(p.Items) != 1 {
		t.Fatal("retry consumed sequence", err)
	}
	if got, err := s.Acked(native, b); err != nil || got != 1 {
		t.Fatal("lost ACK", got, err)
	}
	if ids, err := s.People(native, b); err != nil || !slices.Equal(ids, []string{"friend"}) {
		t.Fatal("lost grant", ids, err)
	}
	next, err := s.Rebind(b.InstallationID, b.AccountID)
	if err != nil {
		t.Fatal(err)
	}
	if ids, err := s.People(native, next); err != nil || len(ids) != 0 {
		t.Fatal("inherited grant", err)
	}
	if err := s.ReplacePeople(native, b, []string{"friend"}); !errors.Is(err, model.ErrBinding) {
		t.Fatal("stale binding changed grants", err)
	}
	if err := s.Incoming(native, b, m); !errors.Is(err, model.ErrBinding) {
		t.Fatal("stale binding wrote event", err)
	}
	grant(t, s, next, "friend")
	r := request(next)
	r.Target, r.ReplyToEventID = m.Conversation, p.Items[0].EventID
	denied(t, s, native, r)
	oneMessage(t, s, next, m)
}

func TestRoomReplyScopeAndExpiry(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	grant(t, s, b, "friend", "second")
	msg := roomQuestion("room")
	roomID := oneMessage(t, s, b, msg)
	dmID := oneMessage(t, s, b, incomingDM("dm", "friend"))
	now = now.Add(replyWindow - time.Minute)
	r := request(b)
	r.Deadline, r.Target = now.Add(5*time.Minute), msg.Conversation
	denied(t, s, native, r)
	r.ReplyToEventID = dmID
	denied(t, s, native, r)
	r.Target = model.Target{Type: "contact", ID: "second"}
	denied(t, s, native, r)
	r.Target.ID, r.ReplyToEventID = "unauthorized", ""
	denied(t, s, native, r)
	r.Target.ID = "friend"
	denied(t, s, owner, r)
	r.Target, r.ReplyToEventID = msg.Conversation, roomID
	denied(t, s, owner, r)
	r.Target.ID = "456@chatroom"
	denied(t, s, native, r)
	r.Target = msg.Conversation
	first := submitReply(t, s, "one", r)
	submitReply(t, s, "two", r)
	r.ReplyToEventID = dmID
	if _, _, err := s.Submit(native, "one", r); !errors.Is(err, model.ErrConflict) {
		t.Fatal("reply identity missing from digest", err)
	}
	ready, err := s.Prepare(b)
	if err != nil || ready.Action.ActionID != first.ActionID {
		t.Fatal(err)
	}
	now = now.Add(time.Minute)
	if w, err := s.Permit(b, first.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("expired authorization permitted", err)
	}
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("expired reply prepared", err)
	}
	r.ReplyToEventID = roomID
	denied(t, s, native, r)
}

func TestRevocationRedactsWithoutBreakingReplay(t *testing.T) {
	s, b, _ := setup(t)
	grant(t, s, b, "friend", "second")
	m := roomQuestion("m")
	r := request(b)
	r.Target, r.ReplyToEventID = m.Conversation, oneMessage(t, s, b, m)
	second := incomingDM("second", "second")
	secondID := oneMessage(t, s, b, second)
	grant(t, s, b, "friend", "second")
	issued := authorize(t, s, submitReply(t, s, "issued", r))
	receipt := model.Report{Binding: b, ActionID: issued.Action.ActionID, Permit: issued.Permit, State: "unknown", NativeID: "original"}
	if _, err := s.Report(receipt); err != nil {
		t.Fatal(err)
	}
	first := submitReply(t, s, "first", r)
	direct := request(b)
	direct.Target.ID = "friend"
	denied(t, s, native, direct)
	direct.ReplyToEventID = oneMessage(t, s, b, incomingDM("friend-dm", "friend"))
	submitReply(t, s, "direct", direct)
	if w, err := s.Prepare(b); err != nil || w.Action.ActionID != first.ActionID {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("CREATE TEMP TRIGGER fail_cancel BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'injected'); END"); err != nil {
		t.Fatal(err)
	}
	if err := s.ReplacePeople(native, b, nil); err == nil {
		t.Fatal("cancellation error swallowed")
	}
	if _, err := s.db.Exec("DROP TRIGGER fail_cancel"); err != nil {
		t.Fatal(err)
	}
	if p, err := s.People(native, b); err != nil || len(p) != 2 {
		t.Fatal("partial revocation", p, err)
	}
	grant(t, s, b, "second")
	for _, key := range []string{"first", "direct"} {
		if a, err := s.ByKey(native, b, key); err != nil || a.State != "cancelled" || a.ReasonCode != "target_denied" {
			t.Fatal("active send survived", a, err)
		}
	}
	if w, err := s.Permit(b, first.ActionID); err == nil || w.Permit != "" {
		t.Fatal("revoked send permitted")
	}
	if _, err := s.LookupReconcile(native, b, receipt.ActionID); err != nil {
		t.Fatal("reconciliation blocked by revocation", err)
	}
	receipt.State = "sent"
	if a, err := s.Report(receipt); err != nil || a.State != "sent" {
		t.Fatal("late receipt lost", err)
	}
	if a, replay, err := s.Submit(native, "first", r); err != nil || !replay || a.State != "cancelled" {
		t.Fatal("original result inaccessible", err)
	}
	denied(t, s, native, direct)
	grant(t, s, b, "friend", "second")
	denied(t, s, native, r)
	if err := s.Incoming(native, b, m); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 100)
	if err != nil || len(page.Items) < 2 || page.Items[0].Type != "message.revoked" || string(page.Items[0].Data) != "{}" ||
		page.Items[1].Type != "message" || page.Items[1].EventID != secondID {
		t.Fatalf("wrong history after re-grant: %+v %v", page, err)
	}
	for _, e := range page.Items[2:] {
		if e.EventID == direct.ReplyToEventID && e.Type == "message.revoked" && string(e.Data) == "{}" {
			continue
		}
		if e.Type != "action.changed" {
			t.Fatal("unexpected duplicate message", e.Type)
		}
	}
	direct.Target, direct.ReplyToEventID = second.Conversation, secondID
	authorize(t, s, submitReply(t, s, "preserved", direct))
}

func TestRevokeAgainstPermit(t *testing.T) {
	s, b, _ := setup(t)
	r := request(b)
	r.Target.ID = "friend"
	for i := 0; i < 24; i++ {
		grant(t, s, b, "friend")
		r.ReplyToEventID = oneMessage(t, s, b, incomingDM(fmt.Sprintf("dm-%d", i), "friend"))
		a := submitReply(t, s, fmt.Sprintf("race-%d", i), r)
		if _, err := s.Prepare(b); err != nil {
			t.Fatal(err)
		}
		done := make(chan error, 1)
		go func() { done <- s.ReplacePeople(native, b, nil) }()
		w, issueErr := s.Permit(b, a.ActionID)
		if err := <-done; err != nil {
			t.Fatal(err)
		}
		got, err := s.Get(native, b, a.ActionID)
		if err != nil {
			t.Fatal(err)
		}
		switch got.State {
		case "cancelled":
			if issueErr == nil || w.Permit != "" {
				t.Fatal("cancelled permit escaped")
			}
		case "submitting":
			if issueErr != nil || w.Permit == "" {
				t.Fatal("missing permit", issueErr)
			}
		default:
			t.Fatal("invalid state", got.State)
		}
	}
}

func TestM2MigrationKeepsInFlightAndStreams(t *testing.T) {
	s, b, path := setup(t)
	r := request(b)
	issued := authorize(t, s, mustSubmit(t, s, "before", r))
	if _, err := s.db.Exec("DROP TABLE incoming; DROP TABLE inbox_cursor; DROP TABLE people; PRAGMA user_version=1;"); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	if a, old, err := s.Submit(owner, "before", r); err != nil || !old || a.ActionID != issued.Action.ActionID || a.State != "unknown" {
		t.Fatal("M2 recovery lost", a, old, err)
	}
	if p, err := s.Events(owner, b, 0, 10); err != nil || p.NextAfter != 4 {
		t.Fatal("M2 stream lost", p, err)
	}
	grant(t, s, b, "friend")
	oneMessage(t, s, b, incomingDM("new", "friend"))
	s.now = func() time.Time { return time.Now().Add(8 * 24 * time.Hour) }
	if err := s.Prune(); err != nil {
		t.Fatal(err)
	}
	var n int
	if err := s.db.QueryRow("SELECT COUNT(*) FROM incoming").Scan(&n); err != nil || n != 0 {
		t.Fatal("expired incoming marker retained", n, err)
	}
}

func TestUnaddressedGroupRowsLeaveNoInboxRecordOrAuthority(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair, p.AllowProactiveExternal = "active-pair", true
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	start := roomQuestion("100")
	start.LocalID = 1
	batch := []model.Inbound{start}
	for i, kind := range []string{"text", "image", "video", "file", "voice", "native_gif", "quote"} {
		m := roomQuestion(fmt.Sprint(101 + i))
		m.LocalID, m.Kind = int64(2+i), kind
		m.MentionsSelf, m.MentionsVerified, m.NativeMentions = false, false, nil
		m.Text = "小李，继续发吧"
		if kind == "quote" {
			m.Quoted = &model.Quoted{MessageID: "80", Kind: "image", Available: true}
			m.QuotedMedia = true
		}
		batch = append(batch, m)
	}
	other := roomQuestion("108")
	other.LocalID, other.SenderID = 9, "second"
	batch = append(batch, other)
	scan := s.InboxOwner(b, []string{"second", "friend"})
	if err := s.AcceptScannedInbox(b, 0, gen, 9, batch, scan, true); err != nil {
		t.Fatal(err)
	}
	var saved int
	if err := s.db.QueryRow("SELECT count(*) FROM incoming").Scan(&saved); err != nil || saved != 2 {
		t.Fatal("unaddressed chatter left a locator", saved, err)
	}
	if r, err := s.Range(native, b); err != nil || r.Latest != 2 {
		t.Fatal("unaddressed chatter created an inbox event", r, err)
	}
	if pos, _, _, err := s.Inbox(b); err != nil || pos != 9 {
		t.Fatal("inbox did not advance past ignored messages", pos, err)
	}
}

func TestOwnerQuoteScanRequiresTheSamePairAndPinnedOwner(t *testing.T) {
	for _, change := range []string{"pause", "switch", "owner", "no-owner-at-scan"} {
		t.Run(change, func(t *testing.T) {
			s, b, _ := setup(t)
			p := testDeliveryPolicy(s, b)
			p.ActivePair = "active-pair"
			grant(t, s, b, "friend", "second")
			gen := beginMediaInbox(t, s, b, 0)
			people := []string{"friend", "second"}
			if change == "no-owner-at-scan" {
				p.ActivePair = ""
			}
			scan := s.InboxOwner(b, people)
			q := roomQuestion("101")
			q.Kind, q.LocalID, q.OwnerBotQuote = "quote", 1, "7"
			q.Quoted = &model.Quoted{MessageID: "7", Kind: "text", Text: "早先的答复", Available: true}
			q.NativeMentions, q.MentionsVerified, q.MentionsSelf = nil, false, false
			switch change {
			case "pause":
				p.ActivePair = ""
			case "switch":
				p.ActivePair = "another-pair"
			case "owner":
				p.OwnerPin, q.SenderID = FavoriteOwner(b, "second"), "second"
			case "no-owner-at-scan":
				if scan.ID != "" {
					t.Fatal("inactive pair received owner identity")
				}
				p.ActivePair = "active-pair"
			}
			if err := s.AcceptScannedInbox(b, 0, gen, 1, []model.Inbound{q}, scan, true); err != nil {
				t.Fatal(err)
			}
			if r, err := s.Range(native, b); err != nil || r.Latest != 0 {
				t.Fatal("a changed identity authorized a no-mention quote", r, err)
			}
		})
	}
}

func TestPreviouslyStoredUnaddressedRoomEventCannotReplayOrAuthorizeWork(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair, p.AllowProactiveExternal = "active-pair", true
	grant(t, s, b, "friend")
	gen := beginMediaInbox(t, s, b, 0)
	m := roomQuestion("501")
	m.LocalID, m.Kind, m.Text = 1, "file", ""
	if err := s.AcceptInbox(b, 0, gen, 1, []model.Inbound{m}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("missing test event", err)
	}
	id := page.Items[0].EventID
	r := request(b)
	r.Target, r.ReplyToEventID, r.Content.Type = m.Conversation, id, "quote"
	pending := submitReply(t, s, "reply-before-upgrade", r)
	// Simulate retained data from an older build. Its unaddressed native
	// event must keep its sequence, but lose all access to the original.
	m.LocalID, m.MentionsSelf, m.MentionsVerified, m.NativeMentions = 0, false, false, nil
	payload, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("UPDATE events SET data=? WHERE event_id=?", payload, id); err != nil {
		t.Fatal(err)
	}
	page, err = s.Events(native, b, 0, 1)
	if err != nil || len(page.Items) != 1 || page.NextAfter != 1 || page.Items[0].EventID != id ||
		page.Items[0].Type != "message.revoked" || string(page.Items[0].Data) != "{}" {
		t.Fatal("unaddressed group event replayed on upgrade", err)
	}
	cannotRead(t, s, native, b, id, model.ErrNotFound)
	denied(t, s, native, r)
	cross := deliveryRequest(b, "owner_room", "456@chatroom")
	cross.Delivery.OriginEventID, cross.Delivery.Confirmation = id, strings.Repeat("a", 64)
	denied(t, s, native, signDelivery("denied", cross))
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("already queued reply remained dispatchable", err)
	}
	if got, err := s.Get(native, b, pending.ActionID); err != nil || got.State != "cancelled" {
		t.Fatal("already queued reply was not cancelled", err)
	}
}
