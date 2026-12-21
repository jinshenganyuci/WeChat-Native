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
