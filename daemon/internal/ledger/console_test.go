package ledger

import (
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestConsoleProjectionAndRevocation(t *testing.T) {
	s, b, _ := setup(t)
	r := request(b)
	r.Target.ID = "wxid_private_contact"
	if err := s.ReplacePeople(model.NativeClient, b, []string{r.Target.ID}); err != nil {
		t.Fatal(err)
	}
	r.ReplyToEventID = oneMessage(t, s, b, incomingDM("private-id", r.Target.ID))
	a, _, err := s.Submit(model.NativeClient, "private-key", r)
	if err != nil {
		t.Fatal(err)
	}
	w := authorize(t, s, a)
	report := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, State: "unknown", ReasonCode: "private_reason"}
	if _, err = s.Report(report); err != nil {
		t.Fatal(err)
	}
	item, err := s.ConsoleTask(b, a.ActionID)
	if err != nil || item.CanReconcile || !item.Permitted || item.Confirmed || item.Reason != "other" {
		t.Fatal("unproven task was eligible or unredacted", err)
	}
	report.NativeID = "private-native-id"
	if _, err = s.Report(report); err != nil {
		t.Fatal(err)
	}
	item, err = s.ConsoleTask(b, a.ActionID)
	if err != nil || !item.CanReconcile || len(item.Timeline) != 4 || item.Timeline[3].State != "unknown" {
		t.Fatal("missing original timeline or eligibility", err)
	}
	data, err := json.Marshal(item)
	if err != nil {
		t.Fatal(err)
	}
	for _, secret := range []string{b.AccountID, b.LedgerID, b.InstallationID, "private", "exact spaces", w.Permit} {
		if strings.Contains(string(data), secret) {
			t.Fatal("task projection exposed private data")
		}
	}
	other := mustSubmit(t, s, "other", request(b))
	if _, err = s.ConsoleTask(b, other.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("other client visible", err)
	}
	snap, err := s.ConsoleSnapshot(b)
	if err != nil || snap.Counts["all"] != 1 || snap.Counts["unknown"] != 1 || snap.PeopleCount != 1 || snap.LastActivityAt == nil || snap.LastSentAt != nil {
		t.Fatal("unexpected console counts", err)
	}
	if err := s.ReplacePeople(model.NativeClient, b, nil); err != nil {
		t.Fatal(err)
	}
	item, err = s.ConsoleTask(b, a.ActionID)
	if err != nil || item.CanReconcile {
		t.Fatal("revocation did not block a manual reconcile", err)
	}
	newBinding, err := s.Rebind(b.InstallationID, b.AccountID)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.ConsoleTask(newBinding, a.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("previous epoch was visible", err)
	}
	if _, err = s.ConsoleSnapshot(b); !errors.Is(err, model.ErrBinding) {
		t.Fatal("stale binding", err)
	}
}

func TestConsoleFilterAndBounds(t *testing.T) {
	s, b, _ := setup(t)
	for _, k := range []string{"first", "second", "third"} {
		a, _, err := s.Submit("mac-lab", k, request(b))
		if err != nil {
			t.Fatal(err)
		}
		if k == "first" {
			w := authorize(t, s, a)
			_, err = s.Report(model.Report{ActionID: a.ActionID, Binding: b, Permit: w.Permit, State: "sent", NativeID: "verified"})
			if err != nil {
				t.Fatal(err)
			}
		}
	}
	page, err := s.ConsoleTasks(b, "pending", 0, 1)
	if err != nil || len(page.Items) != 1 || !page.HasMore || page.Items[0].Target != "filehelper" {
		t.Fatal("bad pending page", err)
	}
	next, err := s.ConsoleTasks(b, "pending", 1, 1)
	if err != nil || len(next.Items) != 1 || next.HasMore || page.Items[0].ID == next.Items[0].ID {
		t.Fatal("bad next page", err)
	}
	if _, err := s.ConsoleTasks(b, "invalid", 0, 1); !errors.Is(err, model.ErrInvalid) {
		t.Fatal("accepted unknown filter")
	}
	if _, err := s.ConsoleTasks(b, "sent", 0, 21); !errors.Is(err, model.ErrInvalid) {
		t.Fatal("accepted oversize limit")
	}
	now := time.Now().Add(2 * time.Hour)
	s.now = func() time.Time { return now }
	if err := s.Sweep(); err != nil {
		t.Fatal(err)
	}
	snap, err := s.ConsoleSnapshot(b)
	if err != nil || snap.Counts["failed"] != 2 || snap.Counts["sent"] != 1 || snap.Counts["pending"] != 0 || snap.LastSentAt == nil {
		t.Fatal("bad terminal totals", err)
	}
}
