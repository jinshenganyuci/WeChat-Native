package ledger

import (
	"encoding/json"
	"errors"
	"fmt"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestPreSubmitFailureRequiresClosedGateEvidence(t *testing.T) {
	s, b, _ := setup(t)
	for _, timeout := range []bool{false, true} {
		key := fmt.Sprintf("pre-submit-timeout-%t", timeout)
		req := request(b)
		a := mustSubmit(t, s, key, req)
		w := authorize(t, s, a)
		r := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, State: "failed", ReasonCode: ReasonPreSubmitFailed}
		for _, mutate := range []func(*model.Report){
			func(m *model.Report) { m.ReasonCode = "" },
			func(m *model.Report) { m.State = "unknown" },
			func(m *model.Report) { m.NativeID = "123" },
			func(m *model.Report) { m.Permit += "x" },
			func(m *model.Report) { m.Binding.AccountID = "other" },
		} {
			bad := r
			mutate(&bad)
			if _, err := s.Report(bad); err == nil {
				t.Fatal("invalid pre-submit proof accepted")
			}
		}
		if timeout {
			pending := r
			pending.State, pending.ReasonCode = "unknown", "receipt_timeout"
			if got, err := s.Report(pending); err != nil || got.State != "unknown" {
				t.Fatal(got, err)
			}
		}
		for i := 0; i < 2; i++ {
			if got, err := s.Report(r); err != nil || got.State != "failed" || got.ReasonCode != ReasonPreSubmitFailed {
				t.Fatal(got, err)
			}
		}
		if got, replay, err := s.Submit(owner, key, req); err != nil || !replay || got.State != "failed" || got.ActionID != a.ActionID {
			t.Fatal("failure reentered dispatch", got, replay, err)
		}
		if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
			t.Fatal("failure became dispatchable", err)
		}
		if got, err := s.Permit(b, a.ActionID); err == nil || got.Permit != "" {
			t.Fatal("failure received a second permit")
		}
		if _, err := s.LookupReconcile(owner, b, a.ActionID); !errors.Is(err, model.ErrNotFound) {
			t.Fatal("failure became eligible for a native query", err)
		}
	}
}

func TestNativeRecordCannotBeReclassifiedAsPreSubmitFailure(t *testing.T) {
	s, b, _ := setup(t)
	a := mustSubmit(t, s, "known-native-record", request(b))
	w := authorize(t, s, a)
	r := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, State: "unknown", NativeID: "123"}
	if _, err := s.Report(r); err != nil {
		t.Fatal(err)
	}
	bad := r
	bad.State, bad.NativeID, bad.ReasonCode = "failed", "", ReasonPreSubmitFailed
	if _, err := s.Report(bad); !errors.Is(err, model.ErrConflict) {
		t.Fatal("pre-submit failure overrode a native record", err)
	}
	if got, err := s.LookupReconcile(owner, b, a.ActionID); err != nil || got.NativeID != r.NativeID || got.Action.State != "unknown" {
		t.Fatal(got, err)
	}
	r.State = "sent"
	if got, err := s.Report(r); err != nil || got.State != "sent" {
		t.Fatal(got, err)
	}
}

func TestLateReceiptChecksOriginalPermitAndNativeRecord(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	for i := 0; i < 100; i++ {
		a := mustSubmit(t, s, fmt.Sprintf("unknown-%d", i), request(b))
		w := authorize(t, s, a)
		r := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, NativeID: fmt.Sprintf("message-%d", i), State: "unknown"}
		if a, err := s.Report(r); err != nil || a.State != "unknown" {
			t.Fatal(a, err)
		}
		if due, err := s.PendingReconcile(b, 10); err != nil || len(due) != 0 {
			t.Fatal("premature reconciliation", err)
		}
		now = now.Add(5 * time.Second)
		due, err := s.PendingReconcile(b, 10)
		if err != nil || len(due) != 1 || due[0].NativeID != r.NativeID || due[0].Permit != w.Permit || due[0].Action.State != "unknown" {
			t.Fatal("missing reconciliation", err)
		}
		if _, err := s.Report(r); err != nil {
			t.Fatal(err)
		}
		if w, err := s.Permit(b, a.ActionID); err == nil || w.Permit != "" {
			t.Fatal("unknown received second permit")
		}
		if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
			t.Fatal("unknown reentered queue", err)
		}
		now = now.Add(29 * time.Second)
		if due, err := s.PendingReconcile(b, 10); err != nil || len(due) != 0 {
			t.Fatal("repeated check too soon", err)
		}
		now = now.Add(time.Second)
		if due, err := s.PendingReconcile(b, 10); err != nil || len(due) != 1 {
			t.Fatal("missing follow-up check", err)
		}
		r.State = "sent"
		if i%2 == 1 {
			r.State = "failed"
		}
		for _, mutate := range []func(*model.Report){
			func(r *model.Report) { r.Permit += "x" },
			func(r *model.Report) { r.Binding.Epoch++ },
			func(r *model.Report) { r.Binding.AccountID = "B" },
			func(r *model.Report) { r.Binding.InstallationID = "unknown" },
			func(r *model.Report) { r.NativeID += "x" },
			func(r *model.Report) { r.NativeID = "" },
		} {
			bad := r
			mutate(&bad)
			if _, err := s.Report(bad); err == nil {
				t.Fatal("incorrect evidence accepted")
			}
		}
		if terminal, err := s.Report(r); err != nil || terminal.State != r.State || terminal.ActionID != a.ActionID {
			t.Fatal(terminal, err)
		}
		if _, err := s.Report(r); err != nil {
			t.Fatal("identical terminal evidence should replay", err)
		}
		r.State = "unknown"
		if _, err := s.Report(r); err == nil {
			t.Fatal("terminal state regressed")
		}
		events, err := s.Range(owner, b)
		if err != nil || events.Latest != int64((i+1)*5) {
			t.Fatal("non-transition created events", events, err)
		}
	}
}

func TestInterruptedWithoutIDAndSweep(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	r := request(b)
	r.Deadline = now.Add(time.Second)
	permitted := mustSubmit(t, s, "permitted", r)
	w := authorize(t, s, permitted)
	waiting := mustSubmit(t, s, "waiting", r)
	now = now.Add(21 * time.Second)
	if err := s.Sweep(); err != nil {
		t.Fatal(err)
	}
	for _, a := range []model.Action{permitted, waiting} {
		got, err := s.Get(owner, b, a.ActionID)
		if err != nil || (a == permitted && got.State != "unknown") || (a == waiting && got.State != "expired") {
			t.Fatal(got, err)
		}
	}
	now = now.Add(time.Minute)
	if due, err := s.PendingReconcile(b, 1); err != nil || len(due) != 0 {
		t.Fatal("cannot check without record", err)
	}
	if _, err := s.LookupReconcile(owner, b, permitted.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("unexpected work", err)
	}
	late := model.Report{State: "submitting", Permit: w.Permit, Binding: b, ActionID: permitted.ActionID, NativeID: "123"}
	if a, err := s.Report(late); err != nil || a.State != "unknown" {
		t.Fatal(a, err)
	}
	if due, err := s.PendingReconcile(b, 1); err != nil || len(due) != 1 || due[0].NativeID != "123" {
		t.Fatal("missing delayed native record", err)
	}
	other := mustSubmit(t, s, "second", request(b))
	w2 := authorize(t, s, other)
	if _, err := s.Report(model.Report{State: "sent", Permit: w2.Permit, ActionID: other.ActionID, Binding: b, NativeID: "123"}); !errors.Is(err, model.ErrConflict) {
		t.Fatal("record reuse accepted", err)
	}
	now = now.Add(31 * 24 * time.Hour)
	if err := s.Sweep(); err != nil {
		t.Fatal(err)
	}
	if err := s.Prune(); err != nil {
		t.Fatal(err)
	}
	if due, err := s.PendingReconcile(b, 1); err != nil || len(due) != 0 {
		t.Fatal("old unknown should not be scheduled", err)
	}
	manual, err := s.LookupReconcile(owner, b, permitted.ActionID)
	if err != nil || manual.Request.Content.Text != r.Content.Text || manual.NativeID != "123" || manual.Action.State != "unknown" {
		t.Fatal("prune destroyed open evidence", err)
	}
	if replay, ok, err := s.Submit(owner, "waiting", r); err != nil || !ok || replay.State != "expired" || replay.ActionID != waiting.ActionID {
		t.Fatal("pruned request lost idempotency proof", err)
	}
	r.Content.Text += "changed"
	if _, _, err := s.Submit(owner, "waiting", r); !errors.Is(err, model.ErrConflict) {
		t.Fatal("pruned key no longer detects conflicts", err)
	}
}

func TestReplayWatermarkAndRetention(t *testing.T) {
	s, b, path := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	act := mustSubmit(t, s, "first", request(b))
	w := authorize(t, s, act)
	if _, err := s.Report(model.Report{State: "unknown", Permit: w.Permit, NativeID: "123", ActionID: act.ActionID, Binding: b}); err != nil {
		t.Fatal(err)
	}
	request2 := request(b)
	request2.Deadline = now.Add(10 * 24 * time.Hour)
	if _, _, err := s.Submit("other", "first", request2); err != nil {
		t.Fatal(err)
	}
	first, err := s.Events(owner, b, 0, 2)
	if err != nil || first.NextAfter != 2 || !first.HasMore || len(first.Items) != 2 {
		t.Fatal(first, err)
	}
	for i, e := range first.Items {
		var item model.Action
		if json.Unmarshal(e.Data, &item) != nil || item.State != []string{"queued", "preparing"}[i] || item.ActionID != act.ActionID || e.Type != "action.changed" {
			t.Fatal("mutable event replay")
		}
	}
	if err := s.Ack(owner, b, first.NextAfter); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(owner, b, 1); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(owner, b, 5); !errors.Is(err, model.ErrInvalid) {
		t.Fatal("ack advanced beyond head", err)
	}
	if n, err := s.Acked("other", b); err != nil || n != 0 {
		t.Fatal("foreign ACK leaked", err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	s.now = func() time.Time { return now }
	acked, err := s.Acked(owner, b)
	if err != nil || acked != 2 {
		t.Fatal("stale ACK or restart rewound cursor", acked, err)
	}
	again, err := s.Events(owner, b, 0, 2)
	if err != nil || len(again.Items) != 2 || again.Items[0].EventID != first.Items[0].EventID || again.Items[1].EventID != first.Items[1].EventID {
		t.Fatal("event identity changed", err)
	}
	rest, err := s.Events(owner, b, acked, 2)
	if err != nil || rest.NextAfter != 4 || rest.HasMore || len(rest.Items) != 2 {
		t.Fatal("lost or leaked events", err)
	}
	now = now.Add(8 * 24 * time.Hour)
	mustSubmit(t, s, "still-here", request2)
	if err := s.Prune(); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Events(owner, b, 3, 10); !errors.Is(err, model.ErrGap) {
		t.Fatal("old cursor accepted", err)
	}
	if err := s.Ack(owner, b, 3); !errors.Is(err, model.ErrGap) {
		t.Fatal("old ack accepted", err)
	}
	bounds, err := s.Range(owner, b)
	if err != nil || bounds.MinAfter != 4 || bounds.Latest != 5 {
		t.Fatal(bounds, err)
	}
	last, err := s.Events(owner, b, bounds.MinAfter, 10)
	if err != nil || len(last.Items) != 1 || last.Items[0].Seq != 5 {
		t.Fatal("failed retention recovery", err)
	}
	if bounds, err := s.Range("other", b); err != nil || bounds.MinAfter != 1 || bounds.Latest != 1 {
		t.Fatal("empty stream lost watermark", bounds, err)
	}
}

func TestPositiveDependencyAndCapacity(t *testing.T) {
	s, b, _ := setup(t)
	one := mustSubmit(t, s, "one", request(b))
	w := authorize(t, s, one)
	next := request(b)
	next.DependsOnActionID = one.ActionID
	two := mustSubmit(t, s, "two", next)
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("dependency ignored", err)
	}
	if _, err := s.Report(model.Report{Binding: b, ActionID: one.ActionID, State: "sent", NativeID: "111", Permit: w.Permit}); err != nil {
		t.Fatal(err)
	}
	if x, err := s.Prepare(b); err != nil || x.Action.ActionID != two.ActionID {
		t.Fatal("dependency never unblocked", err)
	}
	for i := 1; i < maxQueued; i++ {
		mustSubmit(t, s, fmt.Sprintf("key-%d", i), request(b))
	}
	if _, _, err := s.Submit(owner, "full", request(b)); !errors.Is(err, model.ErrFull) {
		t.Fatal("queue limit", err)
	}
	if prior, replayed, err := s.Submit(owner, "two", next); err != nil || !replayed || prior.ActionID != two.ActionID {
		t.Fatal("replay blocked by limit", err)
	}
}
