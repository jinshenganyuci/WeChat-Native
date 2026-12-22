package ledger

import (
	"bytes"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func followup(source model.Inbound, local int64, id string) model.Inbound {
	m := roomQuestion(id)
	m.LocalID, m.CreatedMS, m.OwnerFollowup = local, source.CreatedMS, source.MessageID
	m.NativeMentions, m.MentionsSelf, m.MentionsVerified = nil, false, false
	m.Text = "继续发吧"
	return m
}

func ownerBotQuote(source model.Inbound, local int64, id string) model.Inbound {
	m := roomQuestion(id)
	m.LocalID, m.CreatedMS = local, source.CreatedMS
	m.Kind, m.Text = "quote", "继续"
	m.NativeMentions, m.MentionsSelf, m.MentionsVerified = nil, false, false
	m.Quoted = &model.Quoted{MessageID: source.MessageID, Kind: "text", Text: "bot reply", Available: true}
	m.OwnerBotQuote = source.MessageID
	return m
}

func TestOwnerBotQuoteRequiresThePinnedOwnerAndExactReference(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair = "pair-a"
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	now := time.Now().UTC().Truncate(time.Second)
	source := roomQuestion("501")
	source.LocalID, source.CreatedMS = 1, now.UnixMilli()
	quote := ownerBotQuote(source, 2, "502")
	if err := s.AcceptInbox(b, 0, gen, 2, []model.Inbound{quote}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 1 {
		t.Fatalf("owner quote was not accepted: %d, %v", len(page.Items), err)
	}
	var got model.Inbound
	if err := json.Unmarshal(page.Items[0].Data, &got); err != nil || got.OwnerBotQuote != source.MessageID ||
		got.Quoted == nil || got.Quoted.MessageID != source.MessageID || got.MentionsSelf || got.MentionsVerified ||
		len(got.NativeMentions) != 0 {
		t.Fatalf("owner quote evidence changed: %+v, %v", got, err)
	}

	bad := []model.Inbound{
		ownerBotQuote(source, 3, "503"),
		ownerBotQuote(source, 4, "504"),
		ownerBotQuote(source, 5, "505"),
		ownerBotQuote(source, 6, "506"),
	}
	bad[0].SenderID = "second"
	bad[1].OwnerBotQuote = "504"
	bad[1].Quoted.MessageID = "other"
	bad[2].MentionsSelf, bad[2].MentionsVerified = true, true
	bad[3].OwnerFollowup = source.MessageID
	if err := s.AcceptInbox(b, 2, gen, 6, bad); err != nil {
		t.Fatal(err)
	}
	if page, err := s.Events(native, b, 1, 10); err != nil || len(page.Items) != 0 {
		t.Fatalf("forged owner quote reached stream: %d, %v", len(page.Items), err)
	}
}

func TestOwnerFollowupInFlightScanCannotTransferToAnotherPair(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair = "first-lease"
	grant(t, s, b, "friend")
	gen := beginMediaInbox(t, s, b, 0)
	scan, err := s.OwnerRoomWindow(b, []string{"friend"})
	encoded, marshalErr := json.Marshal(scan)
	if err != nil || marshalErr != nil || scan.Owner != "friend" || bytes.Contains(encoded, []byte(p.ActivePair)) {
		t.Fatal("invalid scan scope", err, marshalErr)
	}
	p.ActivePair = "second-lease"
	start := roomQuestion("601")
	start.LocalID, start.CreatedMS = 1, time.Now().UnixMilli()
	items := []model.Inbound{start, followup(start, 2, "602"), ownerBotQuote(roomQuestion("599"), 3, "603")}
	if err := s.AcceptScannedInbox(b, 0, gen, 3, items, scan, true); err != nil {
		t.Fatal(err)
	}
	if r, err := s.Range(native, b); err != nil || r.Latest != 1 {
		t.Fatal("continued or admitted a no-mention owner quote under another pairing", r, err)
	}
	if next, err := s.OwnerRoomWindow(b, []string{"friend"}); err != nil || next.Anchor != "" {
		t.Fatal("carried the old conversation to the new pairing", err)
	}
}

func TestOwnerFollowupCannotAuthorizeQuoteOfAnotherMember(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair = "pair-a"
	grant(t, s, b, "friend")
	gen := beginMediaInbox(t, s, b, 0)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	start := roomQuestion("701")
	start.LocalID, start.CreatedMS = 1, now.UnixMilli()
	q := followup(start, 2, "702")
	q.Kind = "quote"
	q.Quoted = &model.Quoted{MessageID: "700", Kind: "file", Available: true}
	if err := s.AcceptInbox(b, 0, gen, 2, []model.Inbound{start, q}); err != nil {
		t.Fatal(err)
	}
	if r, err := s.Range(native, b); err != nil || r.Latest != 1 {
		t.Fatal("owner follow-up authorized a quote without @", r, err)
	}
}

func TestOwnerFollowupUsesOriginalMentionAndNeverRelaysOtherPeople(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair, p.AllowOwnerRoomReplies = "pair-a", true
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	now := time.Now().UTC().Truncate(time.Second)
	s.now = func() time.Time { return now }
	source := roomQuestion("301")
	source.LocalID, source.CreatedMS = 1, now.UnixMilli()
	first := followup(source, 2, "302")
	attachment := followup(source, 3, "303")
	attachment.Kind, attachment.Text = "file", ""
	if err := s.AcceptInbox(b, 0, gen, 3, []model.Inbound{source, first, attachment}); err != nil {
		t.Fatal(err)
	}
	check := func(room, anchor string) {
		t.Helper()
		w, err := s.OwnerRoomWindow(b, []string{"second", "friend"})
		if err != nil || w.Owner != "friend" || w.Room != room || w.Anchor != anchor || w.WindowMS != 120000 {
			t.Fatalf("unexpected owner window: %+v, %v", w, err)
		}
	}
	check(source.Conversation.ID, source.MessageID)
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 3 {
		t.Fatal(len(page.Items), err)
	}
	var got model.Inbound
	for i, row := range page.Items {
		if bytes.Contains(row.Data, []byte("created_ms")) || bytes.Contains(row.Data, []byte("pair-a")) ||
			bytes.Contains(row.Data, []byte("local_id")) {
			t.Fatal("private scan information leaked")
		}
		if i != 0 && (json.Unmarshal(row.Data, &got) != nil || got.OwnerFollowup != source.MessageID ||
			got.MentionsSelf || got.MentionsVerified || len(got.NativeMentions) != 0) {
			t.Fatal("followup misrepresented as a mention")
		}
	}
	fileID := page.Items[2].EventID
	if media, err := s.InboundMedia(native, b, fileID); err != nil || media.LocalID != attachment.LocalID || media.OwnerFollowup != "301" {
		t.Fatal("followup file not readable", media, err)
	}
	// A mere message import, even with the correct anchor, cannot continue a room.
	if err := s.Incoming(native, b, followup(source, 4, "304")); err != nil {
		t.Fatal(err)
	}
	bad := []model.Inbound{
		followup(source, 4, "304"), followup(source, 5, "305"), followup(source, 6, "306"),
		followup(source, 7, "307"), followup(source, 8, "308"), followup(source, 9, "309"),
		followup(source, 10, "310"), followup(source, 11, "311"), followup(source, 12, "312"),
	}
	bad[0].SenderID = "second"
	bad[1].Conversation.ID = "999@chatroom"
	bad[2].OwnerFollowup = first.MessageID
	bad[3].MentionsSelf = true
	bad[4].MentionsAll = true
	bad[5].NativeMentions = []string{"other"}
	bad[6].CreatedMS--
	bad[7].CreatedMS += 120000
	bad[8].OwnerFollowup = ""
	if err := s.AcceptInbox(b, 3, gen, 12, bad); err != nil {
		t.Fatal(err)
	}
	check(source.Conversation.ID, "301")
	now = now.Add(119 * time.Second)
	last := followup(source, 13, "313")
	last.CreatedMS = now.UnixMilli()
	if err := s.AcceptInbox(b, 12, gen, 13, []model.Inbound{last}); err != nil {
		t.Fatal(err)
	}
	now = now.Add(time.Second)
	late := followup(source, 14, "314")
	late.CreatedMS = now.UnixMilli()
	if err := s.AcceptInbox(b, 13, gen, 14, []model.Inbound{late}); err != nil {
		t.Fatal(err)
	}
	check("", "")
	if r, err := s.Range(native, b); err != nil || r.Latest != 4 {
		t.Fatal("unexpected continuation count", r, err)
	}
	// Expiring the window does not invalidate a file the owner already sent.
	if _, err := s.InboundMedia(native, b, fileID); err != nil {
		t.Fatal(err)
	}
	grant(t, s, b, "second")
	cannotRead(t, s, native, b, fileID, model.ErrNotFound)
}

func TestOwnerFollowupStopsOnRevocationRebindingRoomSwitchOrExplicitClose(t *testing.T) {
	for _, change := range []string{"revoke", "pair", "owner", "room", "stop", "rollback", "old"} {
		t.Run(change, func(t *testing.T) {
			s, b, _ := setup(t)
			p := testDeliveryPolicy(s, b)
			p.ActivePair = "pair-a"
			grant(t, s, b, "friend", "second")
			gen := beginMediaInbox(t, s, b, 0)
			now := time.Now().UTC().Truncate(time.Second)
			s.now = func() time.Time { return now }
			source := roomQuestion("401")
			source.LocalID, source.CreatedMS = 1, now.UnixMilli()
			if change == "old" {
				source.CreatedMS -= 180000
			}
			if change == "rollback" {
				if err := s.AcceptInbox(b, 0, gen, 1, []model.Inbound{source, source}); !errors.Is(err, model.ErrInvalid) {
					t.Fatal(err)
				}
				w, err := s.OwnerRoomWindow(b, []string{"friend", "second"})
				if err != nil || w.Anchor != "" {
					t.Fatal("failed scan opened a continuation", err)
				}
				return
			}
			if err := s.AcceptInbox(b, 0, gen, 1, []model.Inbound{source}); err != nil {
				t.Fatal(err)
			}
			want := ""
			rows := []model.Inbound{}
			switch change {
			case "revoke":
				grant(t, s, b, "second")
				grant(t, s, b, "friend", "second")
				gen = beginMediaInbox(t, s, b, 1)
			case "pair":
				p.ActivePair = "pair-b"
			case "owner":
				p.OwnerPin = FavoriteOwner(b, "second")
			case "room":
				next := roomQuestion("402")
				next.LocalID, next.CreatedMS, next.Conversation.ID = 2, now.UnixMilli(), "999@chatroom"
				rows, want = append(rows, next), "402"
			case "stop":
				end := followup(source, 2, "402")
				end.Text = "/结束跟进"
				rows = append(rows, end)
			}
			last := followup(source, 3, "403")
			last.CreatedMS = now.UnixMilli()
			if err := s.AcceptInbox(b, 1, gen, 3, append(rows, last)); err != nil {
				t.Fatal(err)
			}
			w, err := s.OwnerRoomWindow(b, []string{"friend", "second"})
			if err != nil || w.Anchor != want {
				t.Fatal("wrong window after change", w, err)
			}
			count := int64(1)
			if change == "room" {
				count++
			}
			if r, err := s.Range(native, b); err != nil || r.Latest != count {
				t.Fatal("unexpected continuation", r, err)
			}
		})
	}
}
