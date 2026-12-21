package ledger

import (
	"bytes"
	"errors"
	"mobileprobe/internal/model"
	"testing"
)

func TestInboxGrantsAndAtomicPage(t *testing.T) {
	s, b, _ := setup(t)
	grant(t, s, b, "alice")
	pos, ids, g, e := s.Inbox(b)
	if e != nil || pos != -1 || len(ids) != 1 {
		t.Fatal(pos, ids, g, e)
	}
	if err := s.AcceptInbox(b, pos, g, 50, nil); err != nil {
		t.Fatal(err)
	}
	grant(t, s, b, "alice", "bob")
	if err := s.AcceptInbox(b, 50, g, 100, nil); !errors.Is(err, model.ErrConflict) {
		t.Fatal(err)
	}
	pos, _, g, e = s.Inbox(b)
	if e != nil || pos != -1 {
		t.Fatal(e, pos)
	}
	if err := s.AcceptInbox(b, -1, g, 80, nil); err != nil {
		t.Fatal(err)
	}
	a, early, ok := incomingDM("a", "alice"), incomingDM("b", "bob"), incomingDM("c", "bob")
	a.LocalID = 51
	early.LocalID = 70
	ok.LocalID = 81
	if err := s.AcceptInbox(b, 50, g, 79, []model.Inbound{a, early, ok}); !errors.Is(err, model.ErrInvalid) {
		t.Fatal(err)
	}
	if page, e := s.Events(native, b, 0, 10); e != nil || len(page.Items) != 0 {
		t.Fatal(e)
	}
	if err := s.AcceptInbox(b, 50, g, 81, []model.Inbound{a, early, ok}); err != nil {
		t.Fatal(err)
	}
	page, e := s.Events(native, b, 0, 10)
	if e != nil || len(page.Items) != 2 || bytes.Contains(page.Items[0].Data, []byte("local_id")) || !bytes.Contains(page.Items[1].Data, []byte(`"message_id":"c"`)) {
		t.Fatal(page, e)
	}
	if pos, _, _, e := s.Inbox(b); e != nil || pos != 81 {
		t.Fatal(e, pos)
	}
}
