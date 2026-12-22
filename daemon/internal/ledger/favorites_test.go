package ledger

import (
	"errors"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func favoriteEvents(t *testing.T, s *Store, b model.Binding) []model.Event {
	t.Helper()
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	text := incomingDM("104", "friend")
	text.LocalID = 4
	room := roomQuestion("103")
	room.LocalID = 3
	other := incomingDM("102", "second")
	other.LocalID = 2
	messages := []model.Inbound{mediaDM("101", 1, "voice"), other, room, text}
	if err := s.AcceptInbox(b, 0, gen, 4, messages); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != len(messages) {
		t.Fatal("expected authorized inbox items", err)
	}
	return page.Items
}

func TestFavoriteOwnerOnlyCurrentPrivateNativeInbox(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	events := favoriteEvents(t, s, b)
	pin := FavoriteOwner(b, "friend")
	if len(pin) != 64 || strings.ToLower(pin) != pin {
		t.Fatal("owner pin must use lower hex")
	}
	voice, text := events[0].EventID, events[3].EventID
	auth, err := s.AuthorizeFavorite(native, b, pin, voice, text)
	if err != nil || auth.Admin != "friend" || auth.Source.LocalID != 4 || auth.Source.MessageID != "104" {
		t.Fatal("correct owner private inbox receipts rejected", err)
	}
	for _, test := range []struct{ client, pin, origin, source string }{
		{owner, pin, voice, text},
		{native, "", voice, ""},
		{native, FavoriteOwner(b, "second"), voice, ""},
		{native, pin, text, events[1].EventID},
		{native, pin, events[1].EventID, ""},
		{native, pin, events[2].EventID, ""},
		{native, pin, voice, events[2].EventID},
		{native, pin, strings.Repeat("0", 48), ""},
		{native, pin, oneMessage(t, s, b, incomingDM("105", "friend")), ""},
	} {
		if auth, err := s.AuthorizeFavorite(test.client, b, test.pin, test.origin, test.source); !errors.Is(err, model.ErrForbidden) || auth.Admin != "" {
			t.Fatal("unauthorized origin/source unexpectedly resolved", err)
		}
	}
	grant(t, s, b, "second")
	if _, err := s.AuthorizeFavorite(native, b, pin, voice, text); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("revoked origin still readable", err)
	}
	grant(t, s, b, "friend", "second")
	beginMediaInbox(t, s, b, 4)
	if _, err := s.AuthorizeFavorite(native, b, pin, voice, ""); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("regrant restored stale origin", err)
	}
	gen := func() int64 {
		_, _, gen, err := s.Inbox(b)
		if err != nil {
			t.Fatal(err)
		}
		return gen
	}()
	if err := s.AcceptInbox(b, 4, gen, 5, []model.Inbound{mediaDM("106", 5, "voice")}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 5, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("new voice event missing", err)
	}
	fresh := page.Items[0].EventID
	if _, err := s.AuthorizeFavorite(native, b, pin, fresh, ""); err != nil {
		t.Fatal("fresh voice event should grant authority", err)
	}
	now = now.Add(replyWindow)
	if _, err := s.AuthorizeFavorite(native, b, pin, fresh, ""); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("expired origin authorized", err)
	}
}

func TestFavoriteClaimOnlyChecksAfterAmbiguousCommit(t *testing.T) {
	s, b, path := setup(t)
	events := favoriteEvents(t, s, b)
	pin, idem := FavoriteOwner(b, "friend"), "favorite-1"
	add := model.FavoriteAdd{OriginEventID: events[3].EventID, Kind: "message", SourceEventID: events[0].EventID}
	claim, err := s.ClaimFavorite(native, b, pin, idem, add)
	if err != nil || !claim.Add || claim.Authority.Source.LocalID != 1 || claim.ID != "" || len(claim.NativeKey) != 64 {
		t.Fatal("missing first permit", err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	again, err := s.ClaimFavorite(native, b, pin, idem, add)
	if err != nil || again.Add || again.ID != "" || again.NativeKey != claim.NativeKey {
		t.Fatal("durable retry authorized another write", err)
	}
	if alternate, err := s.ClaimFavorite(native, b, pin, "new-key", add); !errors.Is(err, model.ErrConflict) || alternate.Add {
		t.Fatal("changing the key reissued an ambiguous write after reopen", err)
	}
	updated := model.FavoriteAdd{OriginEventID: add.OriginEventID, Kind: "text", Text: "不同的收藏"}
	if _, err := s.ClaimFavorite(native, b, pin, idem, updated); !errors.Is(err, model.ErrConflict) {
		t.Fatal("same idempotency key accepted different data", err)
	}
	for _, state := range []string{"local", "synced", "local"} {
		receipt := model.FavoriteReceipt{Binding: b, State: state, ID: "7"}
		actual, err := s.RecordFavorite(native, b, pin, idem, add, receipt)
		if err != nil || actual.ID != "7" || actual.State == "" {
			t.Fatal("read-only check receipt rejected", err)
		}
		if state == "synced" && actual.State != "synced" {
			t.Fatal("missing synchronization confirmation")
		}
	}
	bad := model.FavoriteReceipt{Binding: b, State: "local", ID: "8"}
	if _, err := s.RecordFavorite(native, b, pin, idem, add, bad); !errors.Is(err, model.ErrConflict) {
		t.Fatal("unexpected receipt replaced verified native ID", err)
	}
	again, err = s.ClaimFavorite(native, b, pin, idem, add)
	if err != nil || again.Add || again.ID != "7" {
		t.Fatal("verified result missing or permit duplicated", err)
	}
	state, _ := s.Range(native, b)
	if state.Latest != int64(len(events)) {
		t.Fatal("favorite data published to event stream")
	}
	next, err := s.Rebind(b.InstallationID, b.AccountID)
	if err != nil {
		t.Fatal(err)
	}
	fresh := favoriteEvents(t, s, next)
	add.OriginEventID, add.SourceEventID = fresh[3].EventID, fresh[0].EventID
	if _, err := s.ClaimFavorite(native, next, FavoriteOwner(next, "friend"), idem, add); !errors.Is(err, model.ErrConflict) {
		t.Fatal("same-account rebind restored a consumed idempotency key", err)
	}
}

func TestFavoriteConcurrentDifferentKeysSingleClaim(t *testing.T) {
	s, b, _ := setup(t)
	events := favoriteEvents(t, s, b)
	pin := FavoriteOwner(b, "friend")
	add := model.FavoriteAdd{OriginEventID: events[3].EventID, Kind: "text", Text: "测试收藏"}
	type outcome struct {
		claim FavoriteClaim
		err   error
	}
	done := make(chan outcome, 2)
	for _, key := range []string{"first", "second"} {
		go func(k string) {
			claim, err := s.ClaimFavorite(native, b, pin, k, add)
			done <- outcome{claim, err}
		}(key)
	}
	permits := 0
	for i := 0; i < 2; i++ {
		result := <-done
		if result.err == nil && result.claim.Add {
			permits++
		} else if !errors.Is(result.err, model.ErrConflict) || result.claim.Add {
			t.Fatal("duplicate must be denied with a conflict", result.err)
		}
	}
	if permits != 1 {
		t.Fatal("expected exactly one dispatch", permits)
	}
	add.OriginEventID = events[0].EventID
	if claim, err := s.ClaimFavorite(native, b, pin, "fresh-event", add); err != nil || !claim.Add {
		t.Fatal("a fresh administrator event must retain its own authority", err)
	}
}

// Keep these independent digest vectors identical to the Python client's tests.
func TestFavoriteSignatureInteroperability(t *testing.T) {
	secret := make([]byte, 32)
	for i := range secret {
		secret[i] = byte(i)
	}
	b := model.Binding{LedgerID: "l", InstallationID: "i", AccountID: "a", Epoch: 1}
	proof := model.FavoriteProof{OwnerID: "owner", Timestamp: 1800000000}
	q := model.FavoriteQuery{FavoriteProof: proof, Kind: "text", Q: "进度", Limit: 10, Cursor: "p2"}
	a := model.FavoriteAdd{FavoriteProof: proof, OriginEventID: strings.Repeat("a", 48), Kind: "note", Text: "进度\n第二行"}
	if favoriteMAC(secret, b, "", q, model.FavoriteAdd{}) != "8c325585f6ef21b9ee6fd1aec9f01028f794f720b4ff7ef59c7fd159bb27edbc" ||
		favoriteMAC(secret, b, "fk1", model.FavoriteQuery{}, a) != "6e58607acbb5518085b30e9078eeee1dc0d32ea19d5dadd29d63c67c94bf179f" {
		t.Fatal("favorite HMAC disagrees with the paired client")
	}
}

func TestSignedFavoriteOwnerAndInboxAuthority(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	events := favoriteEvents(t, s, b)
	pin := FavoriteOwner(b, "friend")
	policy := DeliveryPolicy{OwnerPin: pin, KeyHex: strings.Repeat("61", 32)}
	s.ConfigureDelivery(func() DeliveryPolicy { return policy })
	secret := []byte(strings.Repeat("a", 32))
	now = now.Add(2 * time.Hour)
	proof := model.FavoriteProof{OwnerID: "friend", Timestamp: now.Unix()}
	dm, room, other := events[3].EventID, events[2].EventID, events[1].EventID
	sign := func(q model.FavoriteQuery) model.FavoriteQuery {
		q.Signature = favoriteMAC(secret, b, "", q, model.FavoriteAdd{})
		return q
	}
	check := func(q model.FavoriteQuery, ok bool) {
		t.Helper()
		auth, err := s.AuthorizeFavoriteRequest(native, b, pin, "", q, model.FavoriteAdd{})
		if ok && (err != nil || auth.Admin != "friend") || !ok && (!errors.Is(err, model.ErrForbidden) || auth.Admin != "") {
			t.Fatal("incorrect owner decision", err)
		}
	}
	for _, origin := range []string{"", dm, room} {
		q := sign(model.FavoriteQuery{FavoriteProof: proof, OriginEventID: origin, Limit: 10, Q: "关键词"})
		check(q, true)
		q.Q = "another"
		check(q, false)
		q = sign(q)
		q.Cursor = "p2"
		check(q, false)
		q.OriginEventID = other
		check(sign(q), false)
		q.OwnerID = "second"
		check(sign(q), false)
	}
	q := sign(model.FavoriteQuery{FavoriteProof: proof, ID: "9"})
	check(q, true)
	for _, offset := range []int64{-301, 301} {
		wrong := q
		wrong.Timestamp += offset
		check(sign(wrong), false)
	}
	if _, err := s.AuthorizeFavoriteRequest("mac-lab", b, pin, "", q, model.FavoriteAdd{}); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("foreign client accepted", err)
	}
	policy.KeyHex = strings.Repeat("62", 32)
	check(q, false)
	policy.KeyHex = strings.Repeat("61", 32)
	policy.OwnerPin = FavoriteOwner(b, "second")
	check(q, false)
	policy.OwnerPin = pin
	for index, pair := range [][2]string{{room, room}, {room, dm}, {dm, room}, {room, other}, {"", other}, {"", room}} {
		add := model.FavoriteAdd{FavoriteProof: proof, OriginEventID: pair[0], SourceEventID: pair[1], Kind: "message"}
		add.Signature = favoriteMAC(secret, b, "one", model.FavoriteQuery{}, add)
		auth, err := s.AuthorizeFavoriteRequest(native, b, pin, "one", model.FavoriteQuery{}, add)
		if index == 0 || index == 5 {
			if err != nil || auth.Source.LocalID != 3 || auth.Source.Conversation.ID != "123@chatroom" {
				t.Fatal("owner group original missing", err)
			}
		} else if !errors.Is(err, model.ErrForbidden) {
			t.Fatal("cross-chat or other sender's original accepted", err)
		}
	}
	grant(t, s, b, "second")
	check(q, false)
}

func TestSignedFavoriteReissueAndRevocation(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	grant(t, s, b, "friend")
	pin := FavoriteOwner(b, "friend")
	policy := DeliveryPolicy{OwnerPin: pin, KeyHex: strings.Repeat("61", 32)}
	s.ConfigureDelivery(func() DeliveryPolicy { return policy })
	sign := func(key, text string) model.FavoriteAdd {
		a := model.FavoriteAdd{Kind: "note", Text: text}
		a.OwnerID, a.Timestamp = "friend", now.Unix()
		a.Signature = favoriteMAC([]byte(strings.Repeat("a", 32)), b, key, model.FavoriteQuery{}, a)
		return a
	}
	a := sign("key1", "本周总结")
	if _, err := s.ClaimFavorite(native, b, pin, "key2", a); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("tampered key accepted", err)
	}
	first, err := s.ClaimFavorite(native, b, pin, "key1", a)
	if err != nil || !first.Add || first.Authority.Admin != "friend" {
		t.Fatal("first signed write not permitted", err)
	}
	receipt := model.FavoriteReceipt{Binding: b, ID: "12", State: "local"}
	if _, err = s.RecordFavorite(native, b, pin, "key1", a, receipt); err != nil {
		t.Fatal("cannot record first signed receipt", err)
	}
	now = now.Add(10 * time.Minute)
	if _, err := s.ClaimFavorite(native, b, pin, "key1", a); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("expired signature accepted", err)
	}
	retry := sign("key1", a.Text)
	claim, err := s.ClaimFavorite(native, b, pin, "key1", retry)
	if err != nil || claim.Add || claim.ID != "12" || first.NativeKey != claim.NativeKey {
		t.Fatal("fresh signature must recover original receipt without repeating write", err)
	}
	if _, err := s.ClaimFavorite(native, b, pin, "key1", sign("key1", "changed")); !errors.Is(err, model.ErrConflict) {
		t.Fatal("same key with changed body accepted", err)
	}
	for key, text := range map[string]string{"key2": "本周总结", "key3": "下周工作"} {
		a := sign(key, text)
		claim, err := s.ClaimFavorite(native, b, pin, key, a)
		if err != nil || !claim.Add {
			t.Fatal("distinct signed operation incorrectly merged", err)
		}
	}
	policy.KeyHex = ""
	if _, err := s.RecordFavorite(native, b, pin, "key1", retry, receipt); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("rotated credentials did not revoke pending write", err)
	}
}
