package ledger

import (
	"bytes"
	"encoding/json"
	"errors"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

const publicRoom = "123@chatroom"

func roomSetup(t *testing.T, people ...string) (*Store, model.Binding, *DeliveryPolicy, int64) {
	t.Helper()
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.ActivePair = "test-pair"
	if err := s.ReplaceGrants(native, b, people, []string{publicRoom}); err != nil {
		t.Fatal(err)
	}
	gen := beginMediaInbox(t, s, b, 0)
	return s, b, p, gen
}

func groupMessage(id int64, sender string) model.Inbound {
	m := roomQuestion(strconv.FormatInt(1000+id, 10))
	m.LocalID, m.SenderID = id, sender
	return m
}

func TestRoomAdmissionAlwaysShadowsIndividualAndAdministrator(t *testing.T) {
	s, b, p, g := roomSetup(t, "friend", "second")
	p.AllowProactiveExternal, p.AllowOwnerRoomReplies = true, true
	items := []model.Inbound{groupMessage(1, "visitor"), groupMessage(2, "friend"), groupMessage(3, "second")}
	quoted := groupMessage(4, "friend")
	quoted.Kind, quoted.OwnerBotQuote = "quote", "55"
	quoted.Quoted = &model.Quoted{MessageID: "55", Kind: "text", Text: "机器人发过的回答", Available: true}
	quoted.MentionsSelf, quoted.MentionsVerified, quoted.NativeMentions = false, false, nil
	items = append(items, quoted)
	fake := quoted
	fake.LocalID, fake.MessageID, fake.SenderID = 5, "1005", "visitor"
	plain := groupMessage(6, "friend")
	plain.MentionsSelf, plain.MentionsVerified, plain.NativeMentions = false, false, nil
	forged := groupMessage(7, "friend")
	forged.RoomGrant = true
	outside := groupMessage(8, "visitor")
	outside.Conversation.ID = "other@chatroom"
	dm := incomingDM("1009", "visitor")
	dm.LocalID = 9
	other := groupMessage(10, "friend")
	other.Conversation.ID = "other@chatroom"
	private := incomingDM("1011", "friend")
	private.LocalID = 11
	items = append(items, fake, plain, forged, outside, dm, other, private)
	scan := s.InboxOwner(b, []string{"friend", "second"})
	if err := s.AcceptScannedInbox(b, 0, g, 11, items, scan, true); err != nil {
		t.Fatal(err)
	}
	for _, raw := range []model.Inbound{groupMessage(12, "friend"), groupMessage(13, "visitor")} {
		if err := s.Incoming(native, b, raw); err != nil {
			t.Fatal(err)
		}
	}
	page, err := s.Events(native, b, 0, 30)
	if err != nil || len(page.Items) != 6 {
		t.Fatal("wrong room admissions", len(page.Items), err)
	}
	for i, id := range []string{"1001", "1002", "1003", "1004", "1010", "1011"} {
		var got model.Inbound
		if json.Unmarshal(page.Items[i].Data, &got) != nil || got.MessageID != id || got.RoomGrant != (i < 4) || got.LocalID != 0 {
			t.Fatal("wrong grant", i, got)
		}
		if i >= 4 && bytes.Contains(page.Items[i].Data, []byte("room_grant")) {
			t.Fatal("ordinary event changed shape")
		}
	}
	// Even a correctly signed command from this sender must prove a private
	// owner event. Public @ and public owner quotes never authorize it.
	for _, i := range []int{0, 1, 2, 3, 4, 5} {
		id := page.Items[i].EventID
		r := deliveryRequest(b, "owner_room", "third@chatroom")
		r.Delivery.OriginEventID, r.Delivery.Confirmation = id, strings.Repeat("e", 64)
		if i == 5 {
			r.Delivery.Channel = "owner_dm"
		}
		q := model.FavoriteQuery{FavoriteProof: model.FavoriteProof{OwnerID: "friend", Timestamp: time.Now().Unix()}, OriginEventID: id, Limit: 10, Q: "查询"}
		q.Signature = favoriteMAC(bytes.Repeat([]byte{0xa1}, 32), b, "", q, model.FavoriteAdd{})
		_, err := s.AuthorizeFavoriteRequest(native, b, p.OwnerPin, "", q, model.FavoriteAdd{})
		if i < 4 {
			denied(t, s, native, signDelivery("denied", r))
			if !errors.Is(err, model.ErrForbidden) {
				t.Fatal("public favorite leaked", i, err)
			}
		} else {
			key := "outside-" + strconv.Itoa(i)
			submitReply(t, s, key, signDelivery(key, r))
			if err != nil {
				t.Fatal("unrelated owner controls lost", i, err)
			}
		}
	}
}

func TestRoomMemberReplyBoundToOneCurrentEvent(t *testing.T) {
	for _, kind := range []string{"text", "quote", "image", "native_gif", "file", "video"} {
		t.Run(kind, func(t *testing.T) {
			s, b, p, g := roomSetup(t)
			m := groupMessage(1, "visitor")
			if err := s.AcceptInbox(b, 0, g, 1, []model.Inbound{m}); err != nil {
				t.Fatal(err)
			}
			page, err := s.Events(native, b, 0, 10)
			if err != nil || len(page.Items) != 1 {
				t.Fatal("member did not reach group", err)
			}
			r := request(b)
			r.Target, r.ReplyToEventID, r.Content.Type = m.Conversation, page.Items[0].EventID, kind
			if kind != "text" && kind != "quote" {
				r.Content = model.Content{Type: kind, MediaID: "m_verified", SHA256: strings.Repeat("b", 64)}
			}
			for _, legacy := range []bool{false, true} {
				p.AllowExternal = legacy
				for _, bad := range []model.Target{{Type: "room", ID: "other@chatroom"}, {Type: "contact", ID: "visitor"}, {Type: "contact", ID: "friend"}, {Type: "contact", ID: "filehelper"}} {
					x := r
					x.Target = bad
					denied(t, s, native, x)
				}
			}
			p.AllowExternal = false
			p.ActivePair = ""
			denied(t, s, native, r)
			p.ActivePair = "test-pair"
			w := authorize(t, s, submitReply(t, s, "reply", r))
			if (kind == "quote") != (w.QuoteMessageID == m.MessageID) || w.Request.Target != m.Conversation {
				t.Fatal("incorrect original/target", w)
			}
		})
	}
}

func TestRoomMediaRecheckAndRevocation(t *testing.T) {
	s, b, _, g := roomSetup(t, "friend", "second")
	items := []model.Inbound{groupMessage(1, "second"), groupMessage(2, "stranger")}
	items[0].Kind, items[0].Text = "image", ""
	items[1].Kind, items[1].Text = "voice", ""
	for i, kind := range []string{"image", "native_gif", "file", "video"} {
		q := groupMessage(int64(i+3), "stranger")
		q.Kind, q.QuotedMedia = "quote", true
		q.Quoted = &model.Quoted{MessageID: "88", Kind: kind, Available: true}
		items = append(items, q)
	}
	if err := s.AcceptScannedInbox(b, 0, g, 6, items, s.InboxOwner(b, []string{"friend", "second"}), true); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 6 {
		t.Fatal("wrong media admissions", err)
	}
	// Removing a personal grant cannot affect an independent room turn.
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{publicRoom}); err != nil {
		t.Fatal(err)
	}
	for i, id := range page.Items {
		claim := s.ClaimDownload
		if i == 1 {
			claim = s.ClaimTranscript
		}
		m, start, err := claim(native, b, id.EventID)
		if err != nil || !m.RoomGrant || m.LocalID != items[i].LocalID || start != (m.Kind != "native_gif") || m.QuotedMedia != (i >= 2) {
			t.Fatal("invalid native request", m, start, err)
		}
		if _, again, err := claim(native, b, id.EventID); err != nil || again {
			t.Fatal("duplicate claim", err)
		}
	}
	r := request(b)
	r.Target, r.ReplyToEventID = items[0].Conversation, page.Items[0].EventID
	a := submitReply(t, s, "pending", r)
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{}); err != nil {
		t.Fatal(err)
	}
	if w, err := s.Permit(b, a.ActionID); err == nil || w.Permit != "" {
		t.Fatal("revoked permit")
	}
	if val, err := s.Get(native, b, a.ActionID); err != nil || val.State != "cancelled" {
		t.Fatal("prepared action survived", val, err)
	}
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{publicRoom}); err != nil {
		t.Fatal(err)
	}
	beginMediaInbox(t, s, b, 6)
	denied(t, s, native, r)
	redacted, err := s.Events(native, b, 0, 6)
	if err != nil || len(redacted.Items) != 6 {
		t.Fatal(err)
	}
	for i, m := range redacted.Items {
		if m.Type != "message.revoked" || string(m.Data) != "{}" || m.EventID != page.Items[i].EventID {
			t.Fatal("replayed stale event", i, m)
		}
		cannotRead(t, s, native, b, m.EventID, model.ErrNotFound)
	}
}

func TestRoomScopeTransitionWatermarksAndUpgrade(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 0)
	if err := s.AcceptInbox(b, 0, g, 1, []model.Inbound{groupMessage(1, "friend")}); err != nil {
		t.Fatal(err)
	}
	// Simulate a 0.14.1 database with one retained owner room message.
	if _, err := s.db.Exec("DROP TABLE room_sources; DROP TABLE room_grants; PRAGMA user_version=6"); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	p := testDeliveryPolicy(s, b)
	p.ActivePair, p.AllowProactiveExternal = "test-pair", true
	if ids, rooms, err := s.Grants(native, b); err != nil || !slices.Equal(ids, []string{"friend"}) || len(rooms) != 0 {
		t.Fatal("migration lost grants", err)
	}
	oldPage, err := s.Events(native, b, 0, 1)
	if err != nil || len(oldPage.Items) != 1 {
		t.Fatal("migration lost history", err)
	}
	r := deliveryRequest(b, "owner_room", "other@chatroom")
	r.Delivery.OriginEventID, r.Delivery.Confirmation = oldPage.Items[0].EventID, strings.Repeat("e", 64)
	a := submitReply(t, s, "old", signDelivery("old", r))
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{publicRoom}); err != nil {
		t.Fatal(err)
	}
	if val, err := s.Get(native, b, a.ActionID); err != nil || val.State != "cancelled" {
		t.Fatal("old owner cross-send survived room grant", err)
	}
	if err := s.ReplacePeople(native, b, nil); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("legacy client erased room scope", err)
	}
	if err := s.AcceptInbox(b, 1, g, 3, nil); !errors.Is(err, model.ErrConflict) {
		t.Fatal("old personal page survived", err)
	}
	g = beginMediaInbox(t, s, b, 3)
	first := incomingDM("1002", "friend")
	first.LocalID = 2
	if err := s.AcceptInbox(b, 1, g, 4, []model.Inbound{first, groupMessage(3, "friend"), groupMessage(4, "friend")}); err != nil {
		t.Fatal(err)
	}
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{}); err != nil {
		t.Fatal(err)
	}
	if err := s.AcceptInbox(b, 4, g, 6, nil); !errors.Is(err, model.ErrConflict) {
		t.Fatal("in-flight public page survived revocation", err)
	}
	g = beginMediaInbox(t, s, b, 6)
	second := incomingDM("1005", "friend")
	second.LocalID = 5
	if err := s.AcceptInbox(b, 4, g, 7, []model.Inbound{second, groupMessage(6, "friend"), groupMessage(7, "friend")}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 30)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, e := range page.Items {
		if e.Type != "message" {
			continue
		}
		var m model.Inbound
		if json.Unmarshal(e.Data, &m) != nil || m.RoomGrant {
			t.Fatal("wrong route")
		}
		got = append(got, m.MessageID)
	}
	if !slices.Equal(got, []string{"1002", "1005", "1007"}) {
		t.Fatal("transition leaked backlog or dropped DMs", got)
	}
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{publicRoom}); err != nil {
		t.Fatal(err)
	}
	next, err := s.Rebind(b.InstallationID, b.AccountID)
	if err != nil {
		t.Fatal(err)
	}
	if ids, rooms, err := s.Grants(native, next); err != nil || len(ids)+len(rooms) != 0 {
		t.Fatal("grants crossed account epoch", err)
	}
}

func TestRoomGrantBoundToActiveHermesPair(t *testing.T) {
	s, b, p, g := roomSetup(t, "friend")
	m := groupMessage(1, "visitor")
	m.Kind, m.Text = "file", ""
	if err := s.AcceptInbox(b, 0, g, 1, []model.Inbound{m}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 1)
	if err != nil || len(page.Items) != 1 || page.Items[0].Type != "message" {
		t.Fatal("missing room message", err)
	}
	id := page.Items[0].EventID
	r := request(b)
	r.Target, r.ReplyToEventID = m.Conversation, id
	for _, lease := range []string{"", "other-pair"} {
		p.ActivePair = lease
		if _, people, rooms, _, err := s.InboxGrants(b); err != nil || len(rooms) > 0 || len(people) > 0 {
			t.Fatal("changed lease continued polling old scopes", err)
		}
		if err := s.AcceptInbox(b, 1, g, 2, []model.Inbound{groupMessage(2, "friend")}); !errors.Is(err, model.ErrConflict) {
			t.Fatal("accepted stale room scan", err)
		}
		if page, err := s.Events(native, b, 0, 1); err != nil || len(page.Items) != 1 || page.Items[0].Type != "message.revoked" || string(page.Items[0].Data) != "{}" {
			t.Fatal("another lease saw old content", err)
		}
		cannotRead(t, s, native, b, id, model.ErrNotFound)
		denied(t, s, native, r)
	}
	if err := s.ReplaceGrants(native, b, []string{"friend"}, []string{publicRoom}); err != nil {
		t.Fatal(err)
	}
	g2 := beginMediaInbox(t, s, b, 4)
	if g == g2 {
		t.Fatal("lease change preserved stale generation")
	}
	cannotRead(t, s, native, b, id, model.ErrNotFound)
	denied(t, s, native, r)
	if err := s.AcceptInbox(b, 1, g2, 5, []model.Inbound{groupMessage(3, "friend"), groupMessage(5, "visitor")}); err != nil {
		t.Fatal(err)
	}
	if page, err := s.Events(native, b, 1, 10); err != nil || len(page.Items) != 1 || !bytes.Contains(page.Items[0].Data, []byte("1005")) {
		t.Fatal("unexpected new pair admissions", err)
	}
}

func TestRoomGrantRejectsInvalidSets(t *testing.T) {
	s, b, _, g := roomSetup(t, "friend")
	for _, rooms := range [][]string{{"filehelper"}, {"friend"}, {"@chatroom"}, {"1@chatroom", "1@chatroom"}, make([]string, maxRooms+1)} {
		if err := s.ReplaceGrants(native, b, nil, rooms); !errors.Is(err, model.ErrInvalid) {
			t.Fatal(err)
		}
	}
	if err := s.ReplaceGrants(owner, b, nil, []string{}); !errors.Is(err, model.ErrForbidden) {
		t.Fatal(err)
	}
	if _, _, err := s.Grants(owner, b); !errors.Is(err, model.ErrForbidden) {
		t.Fatal(err)
	}
	if after, people, rooms, gen, err := s.InboxGrants(b); err != nil || gen != g || after != 0 || !slices.Equal(people, []string{"friend"}) || !slices.Equal(rooms, []string{publicRoom}) {
		t.Fatal("invalid room update changed state", err)
	}
}
