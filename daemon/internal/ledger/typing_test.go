package ledger

import (
	"errors"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestTypingOriginFencesLifetimeRoomAndRevocation(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 5)
	dm := incomingDM("2001", "friend")
	dm.LocalID = 6
	room := roomQuestion("2002")
	room.LocalID = 7
	if err := s.AcceptInbox(b, 5, g, 7, []model.Inbound{dm, room}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 2 {
		t.Fatal(len(page.Items), err)
	}
	directID, roomID := page.Items[0].EventID, page.Items[1].EventID
	got, err := s.TypingOrigin(native, b, directID)
	if err != nil || got.LocalID != dm.LocalID || got.MessageID != dm.MessageID ||
		got.Target != dm.Conversation.ID || !got.ImportedAt.Equal(now) {
		t.Fatal("invalid resolved typing origin", err)
	}
	for _, tc := range []struct {
		client string
		id     string
		err    error
	}{{owner, directID, model.ErrForbidden}, {native, roomID, model.ErrForbidden}, {native, dm.MessageID, model.ErrNotFound}} {
		got, err := s.TypingOrigin(tc.client, b, tc.id)
		if !errors.Is(err, tc.err) || got.LocalID != 0 || got.MessageID != "" {
			t.Fatal("unauthorized typing origin", err)
		}
	}
	now = now.Add(TypingWindow)
	if _, err := s.TypingOrigin(native, b, directID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("event was authorized beyond typing lifetime", err)
	}
	now = now.Add(-TypingWindow + time.Second)
	grant(t, s, b)
	grant(t, s, b, "friend")
	beginMediaInbox(t, s, b, 7)
	if _, err := s.TypingOrigin(native, b, directID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("revoked event could signal after a new grant", err)
	}
}
