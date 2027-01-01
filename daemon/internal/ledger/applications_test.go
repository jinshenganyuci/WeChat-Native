package ledger

import (
	"errors"
	"mobileprobe/internal/model"
	"strings"
	"testing"
	"time"
)

func TestApplicationsRequireLiveDirectOwnerAndOneDecision(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	events := favoriteEvents(t, s, b)
	pin := FavoriteOwner(b, "friend")
	s.ConfigureDelivery(func() DeliveryPolicy { return DeliveryPolicy{KeyHex: strings.Repeat("61", 32), OwnerPin: pin} })
	key := []byte(strings.Repeat("a", 32))
	q := model.FriendRequest{Mode: "scan", Owner: "friend", Stamp: now.Unix(), After: -1}
	sign := func() { q.Signature = friendMAC(key, b, q) }
	sign()
	if _, err := s.FriendPermit(native, b, q, true); err != nil {
		t.Fatal(err)
	}
	if _, err := s.FriendPermit("mac-lab", b, q, true); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("non-native")
	}
	q.After = 0
	q.Mode = "approve"
	q.Code = "abcdef0123"
	q.Row = 5
	q.Remark = "张三-报账"
	for _, e := range events[:3] {
		q.Event = e.EventID
		sign()
		if _, err := s.FriendPermit(native, b, q, true); !errors.Is(err, model.ErrForbidden) {
			t.Fatal("voice, friend or group", err)
		}
	}
	q.Event = events[3].EventID
	sign()
	q.Remark += "x"
	if _, err := s.FriendPermit(native, b, q, true); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("mutated signed remark")
	}
	sign()
	if r, err := s.FriendPermit(native, b, q, true); err != nil || r.Replay != "" {
		t.Fatal(err)
	}
	if r, err := s.FriendPermit(native, b, q, true); err != nil || r.Replay != "unknown" {
		t.Fatal("redispatched after lost reply", err)
	}
	if err := s.FinishFriend(b, q, "accepted", "new_friend"); err != nil {
		t.Fatal(err)
	}
	if r, err := s.FriendPermit(native, b, q, true); err != nil || r.Replay != "accepted" {
		t.Fatal("receipt", err)
	}
	q.Mode = "remark"
	sign()
	if _, err := s.FriendPermit(native, b, q, true); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("event reused with a second action")
	}
	_, _, gen, _ := s.Inbox(b)
	msg := incomingDM("109", "friend")
	msg.LocalID = 5
	if err := s.AcceptInbox(b, 4, gen, 5, []model.Inbound{msg}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 4, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal(err)
	}
	q.Event = page.Items[0].EventID
	q.Row = 6
	sign()
	if _, err := s.FriendPermit(native, b, q, true); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("remark on unrelated user")
	}
	q.Row = 5
	sign()
	if r, err := s.FriendPermit(native, b, q, true); err != nil || r.Target != "new_friend" {
		t.Fatal("wrong remark target", err)
	}
	people, _ := s.People(native, b)
	if len(people) != 2 {
		t.Fatal("modified whitelist")
	}
	grant(t, s, b, "second")
	if _, err := s.FriendPermit(native, b, q, true); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("revoked owner")
	}
}
