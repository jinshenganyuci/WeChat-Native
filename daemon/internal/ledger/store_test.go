package ledger

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

const owner = "paired-client"

func openTest(t *testing.T, path string) *Store {
	t.Helper()
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	// Exercise the full authorized reply matrix against synthetic contacts.
	s.ConfigureDelivery(func() DeliveryPolicy { return DeliveryPolicy{AllowExternal: true} })
	return s
}

func setup(t *testing.T) (*Store, model.Binding, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "mobile #1 ?.sqlite")
	s := openTest(t, path)
	empty, err := s.Current()
	if err != nil || empty.Epoch != 0 || empty.LedgerID == "" {
		t.Fatalf("initial identity %+v, %v", empty, err)
	}
	b, err := s.Bind("clone999", "accountA")
	if err != nil || b.LedgerID != empty.LedgerID || b.Epoch != 1 {
		t.Fatalf("initial bind %+v, %v", b, err)
	}
	return s, b, path
}

func request(b model.Binding) model.ActionRequest {
	return model.ActionRequest{
		Binding: b, Action: "send",
		Target:   model.Target{ID: "filehelper", Type: "contact"},
		Content:  model.Content{Type: "text", Text: "测试\n exact spaces "},
		Deadline: time.Now().UTC().Add(time.Hour),
	}
}

func mustSubmit(t *testing.T, s *Store, key string, r model.ActionRequest) model.Action {
	t.Helper()
	a, replay, err := s.Submit(owner, key, r)
	if err != nil || replay || a.State != "queued" {
		t.Fatalf("submit %q: %+v replay=%t err=%v", key, a, replay, err)
	}
	return a
}

func authorize(t *testing.T, s *Store, a model.Action) model.Work {
	t.Helper()
	prep, err := s.Prepare(a.Binding)
	if err != nil || prep.Action.ActionID != a.ActionID || prep.Permit != "" || prep.Action.State != "preparing" {
		t.Fatalf("prepare %s: %v", prep.Action.State, err)
	}
	w, err := s.Permit(a.Binding, a.ActionID)
	if err != nil || w.Action.State != "submitting" || w.Permit == "" {
		t.Fatalf("permit %s: %v", w.Action.State, err)
	}
	return w
}

func TestConcurrentRetriesSingleDurableTask(t *testing.T) {
	s, b, _ := setup(t)
	r := request(b)
	const callers = 50
	type response struct {
		a      model.Action
		replay bool
		err    error
	}
	results := make(chan response, callers)
	start := make(chan struct{})
	for i := 0; i < callers; i++ {
		go func() {
			<-start
			a, replay, err := s.Submit(owner, "same-key", r)
			results <- response{a, replay, err}
		}()
	}
	close(start)
	var id string
	fresh := 0
	for i := 0; i < callers; i++ {
		res := <-results
		if res.err != nil || res.a.ActionID == "" || (id != "" && res.a.ActionID != id) {
			t.Fatalf("divergent results %+v", res)
		}
		id = res.a.ActionID
		if !res.replay {
			fresh++
		}
	}
	if fresh != 1 {
		t.Fatalf("fresh=%d", fresh)
	}
	alternate := r
	alternate.Deadline = r.Deadline.In(time.FixedZone("caller", -7*3600))
	alternate.OfflinePolicy = "reject"
	a, replay, err := s.SubmitReady(owner, "same-key", alternate, false)
	if err != nil || a.ActionID != id || !replay {
		t.Fatalf("retry while offline %v %v", a, err)
	}
	alternate.Content.Text += " "
	if _, _, err := s.Submit(owner, "same-key", alternate); !errors.Is(err, model.ErrConflict) {
		t.Fatalf("content conflict %v", err)
	}
	if _, _, err := s.SubmitReady(owner, "new-key", r, false); !errors.Is(err, model.ErrOffline) {
		t.Fatalf("offline rejection %v", err)
	}
	alternate.OfflinePolicy = "queue_until_deadline"
	if _, _, err := s.SubmitReady(owner, "offline", alternate, false); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Get("other", b, id); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("foreign GET %v", err)
	}
	if _, err := s.Cancel("other", b, id); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("foreign cancel %v", err)
	}
	if _, err := s.ByKey("other", b, "same-key"); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("foreign key %v", err)
	}
	if result, replay, err := s.Submit("other", "same-key", r); err != nil || replay || result.ActionID == id {
		t.Fatalf("independent client %v %v", result, err)
	}
}

func TestIdentityIsolationAndSecondOpen(t *testing.T) {
	s, a, path := setup(t)
	if other, err := Open(path); err == nil {
		other.Close()
		t.Fatal("second daemon gained write access")
	}
	first := mustSubmit(t, s, "one", request(a))
	w := authorize(t, s, first)
	stale := mustSubmit(t, s, "wait", request(a))
	if _, err := s.Prepare(a); err != nil {
		t.Fatal(err)
	}
	if same, err := s.Bind("clone999", "accountA"); err != nil || same != a {
		t.Fatal("continuous binding rolled")
	}
	b, err := s.Bind("clone999", "accountB")
	if err != nil || b.Epoch != 2 {
		t.Fatal(b, err)
	}
	if _, err := s.Permit(a, stale.ActionID); !errors.Is(err, model.ErrBinding) {
		t.Fatalf("old identity granted: %v", err)
	}
	if _, err := s.Permit(b, stale.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("foreign row found: %v", err)
	}
	if _, err := s.Report(model.Report{Binding: a, ActionID: first.ActionID, Permit: w.Permit, NativeID: "native1", State: "sent"}); !errors.Is(err, model.ErrBinding) {
		t.Fatalf("accepted foreign report: %v", err)
	}
	if _, err := s.Events(owner, a, 0, 10); !errors.Is(err, model.ErrBinding) {
		t.Fatalf("foreign event page: %v", err)
	}
	if page, err := s.Events(owner, b, 0, 10); err != nil || len(page.Items) != 0 {
		t.Fatal("old events crossed accounts")
	}
	next := request(b)
	next.DependsOnActionID = first.ActionID
	if _, _, err := s.Submit(owner, "dep", next); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("cross-binding dependency: %v", err)
	}
	mustSubmit(t, s, "one", request(b))
	back, err := s.Bind("clone999", "accountA")
	if err != nil || back.Epoch != 3 {
		t.Fatal(back, err)
	}
	if _, _, err := s.Submit(owner, "one", request(back)); !errors.Is(err, model.ErrConflict) {
		t.Fatalf("same-account key reused after ABA: %v", err)
	}
	if _, err := s.Prepare(back); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("resumed stale work %v", err)
	}
	if _, err := s.Get(owner, back, stale.ActionID); !errors.Is(err, model.ErrNotFound) {
		t.Fatalf("old task visible %v", err)
	}
	fresh, err := s.Rebind(back.InstallationID, back.AccountID)
	if err != nil || fresh.Epoch != 4 {
		t.Fatal(fresh, err)
	}
	replaced, err := s.Bind("new-install", back.AccountID)
	if err != nil || replaced.Epoch != 5 {
		t.Fatal(replaced, err)
	}
	mustSubmit(t, s, "one", request(replaced))
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	if current, err := s.Current(); err != nil || current != replaced {
		t.Fatal(current, err)
	}
	newDB := openTest(t, filepath.Join(t.TempDir(), "fresh.db"))
	recreated, err := newDB.Bind(a.InstallationID, a.AccountID)
	if err != nil || recreated.LedgerID == a.LedgerID {
		t.Fatal("ledger continuity lost without detection")
	}
	if _, _, err := newDB.Submit(owner, "one", request(a)); !errors.Is(err, model.ErrBinding) {
		t.Fatalf("old ledger replay %v", err)
	}
}

func TestValidationDependenciesAndExpiry(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	for _, mutate := range []func(*model.ActionRequest){
		func(r *model.ActionRequest) { r.Target.ID = "other" },
		func(r *model.ActionRequest) { r.Target.Type = "room" },
		func(r *model.ActionRequest) { r.Content.Text = " " },
		func(r *model.ActionRequest) { r.Content.MediaID = "media" },
		func(r *model.ActionRequest) { r.Content.Type = "file"; r.Content.Text = "" },
		func(r *model.ActionRequest) { r.Content.Type = "voice" },
		func(r *model.ActionRequest) { r.Deadline = now },
		func(r *model.ActionRequest) { r.Action = "other" },
		func(r *model.ActionRequest) { r.OfflinePolicy = "send_anyway" },
	} {
		r := request(b)
		mutate(&r)
		if _, _, err := s.Submit(owner, "bad", r); err == nil {
			t.Fatal("invalid request accepted")
		}
	}
	r := request(b)
	r.Deadline = now.Add(time.Minute)
	first := mustSubmit(t, s, "first", r)
	dep := request(b)
	dep.DependsOnActionID = first.ActionID
	dependent := mustSubmit(t, s, "dependent", dep)
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	now = r.Deadline
	if v, err := s.Permit(b, first.ActionID); !errors.Is(err, model.ErrExpired) || v.Permit != "" {
		t.Fatal("deadline was ignored")
	}
	if a, replay, err := s.Submit(owner, "first", r); err != nil || !replay || a.State != "expired" {
		t.Fatal("expired retry", a, err)
	}
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal(err)
	}
	if a, err := s.Get(owner, b, dependent.ActionID); err != nil || a.State != "failed" || a.ReasonCode != "dependency_failed" {
		t.Fatal(a, err)
	}
	for _, kind := range []string{"image", "native_gif", "file", "video"} {
		m := request(b)
		m.Content = model.Content{Type: kind, MediaID: "m1", SHA256: strings.Repeat("f", 64)}
		mustSubmit(t, s, kind, m)
		m.Content.SHA256 = strings.Repeat("0", 64)
		if _, _, err := s.Submit(owner, kind, m); !errors.Is(err, model.ErrConflict) {
			t.Fatal("digest not included", err)
		}
	}
}

func TestPermitCancellationRace(t *testing.T) {
	s, b, _ := setup(t)
	for i := 0; i < 100; i++ {
		a := mustSubmit(t, s, fmt.Sprintf("race-%d", i), request(b))
		if _, err := s.Prepare(b); err != nil {
			t.Fatal(err)
		}
		var wg sync.WaitGroup
		var w model.Work
		var cancelled model.Action
		var pErr, cErr error
		wg.Add(2)
		go func() { defer wg.Done(); w, pErr = s.Permit(b, a.ActionID) }()
		go func() { defer wg.Done(); cancelled, cErr = s.Cancel(owner, b, a.ActionID) }()
		wg.Wait()
		if cErr != nil {
			t.Fatal(cErr)
		}
		switch cancelled.State {
		case "cancelled":
			if w.Permit != "" || !errors.Is(pErr, model.ErrConflict) {
				t.Fatal("cancelled but permit leaked")
			}
		case "submitting":
			if w.Permit == "" || pErr != nil {
				t.Fatal("missing permit", pErr)
			}
			if _, err := s.Report(model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, State: "unknown"}); err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatalf("impossible state %s", cancelled.State)
		}
		if w, err := s.Permit(b, a.ActionID); w.Permit != "" || !errors.Is(err, model.ErrConflict) {
			t.Fatal("permit reissued")
		}
	}
}

// A child exits without closing SQLite. The next opener must replay the WAL,
// preserve the permit fence and record one durable unknown transition.
func TestWALCrashRecovery(t *testing.T) {
	if os.Getenv("M2_LEDGER_CRASH_CHILD") == "yes" {
		s := openTest(t, filepath.Join(os.Getenv("M2_LEDGER_TMP"), "crash.sqlite"))
		b, err := s.Bind("clone999", "accountA")
		if err != nil {
			t.Fatal(err)
		}
		w := authorize(t, s, mustSubmit(t, s, "permitted", request(b)))
		if _, err := s.Report(model.Report{Binding: b, ActionID: w.Action.ActionID, Permit: w.Permit, NativeID: "123", State: "submitting"}); err != nil {
			t.Fatal(err)
		}
		mustSubmit(t, s, "prepared", request(b))
		if _, err := s.Prepare(b); err != nil {
			t.Fatal(err)
		}
		mustSubmit(t, s, "queued", request(b))
		os.Exit(71)
	}
	dir := t.TempDir()
	cmd := exec.Command(os.Args[0], "-test.run=^TestWALCrashRecovery$")
	cmd.Env = append(os.Environ(), "M2_LEDGER_CRASH_CHILD=yes", "M2_LEDGER_TMP="+dir)
	out, err := cmd.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != 71 {
		t.Fatalf("child %v %s", err, out)
	}
	path := filepath.Join(dir, "crash.sqlite")
	if fi, err := os.Stat(path + "-wal"); err != nil || fi.Size() == 0 {
		t.Fatal("missing WAL after crash", err)
	}
	s := openTest(t, path)
	b, err := s.Current()
	if err != nil {
		t.Fatal(err)
	}
	a, err := s.ByKey(owner, b, "permitted")
	if err != nil || a.State != "unknown" || a.ReasonCode != "daemon_restart" {
		t.Fatal(a, err)
	}
	if w, err := s.Permit(b, a.ActionID); err == nil || w.Permit != "" {
		t.Fatal("crash re-granted permit")
	}
	w, err := s.LookupReconcile(owner, b, a.ActionID)
	if err != nil || w.NativeID != "123" {
		t.Fatal("missing native correlation after crash", err)
	}
	late := model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, NativeID: w.NativeID, State: "sent"}
	if sent, err := s.Report(late); err != nil || sent.State != "sent" {
		t.Fatal(sent, err)
	}
	for _, key := range []string{"prepared", "queued"} {
		prev, err := s.ByKey(owner, b, key)
		if err != nil {
			t.Fatal(err)
		}
		next, err := s.Prepare(b)
		if err != nil || next.Action.ActionID != prev.ActionID || next.Permit != "" {
			t.Fatal("wrong resumed work", err)
		}
		if _, err := s.Cancel(owner, b, prev.ActionID); err != nil {
			t.Fatal(err)
		}
	}
}

func TestDurabilityOnWriteFailure(t *testing.T) {
	s, b, _ := setup(t)
	var pages int64
	if err := s.db.QueryRow("PRAGMA page_count").Scan(&pages); err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec(fmt.Sprintf("PRAGMA max_page_count=%d", pages)); err != nil {
		t.Fatal(err)
	}
	r := request(b)
	r.Content.Text = strings.Repeat("文", 8000)
	if a, _, err := s.Submit(owner, "full", r); !errors.Is(err, syscall.ENOSPC) || a.ActionID != "" {
		t.Fatal("expected database full", err)
	}
	if _, err := s.ByKey(owner, b, "full"); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("failed write persisted", err)
	}
	if _, err := s.db.Exec("PRAGMA max_page_count=100000"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("CREATE TEMP TRIGGER fail_evt BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'injected'); END"); err != nil {
		t.Fatal(err)
	}
	if a, _, err := s.Submit(owner, "rollback", r); err == nil || a.ActionID != "" {
		t.Fatal("uncommitted result returned")
	}
	if _, err := s.db.Exec("DROP TRIGGER fail_evt"); err != nil {
		t.Fatal(err)
	}
	a := mustSubmit(t, s, "rollback", r)
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("CREATE TEMP TRIGGER fail_evt BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT,'injected'); END"); err != nil {
		t.Fatal(err)
	}
	if w, err := s.Permit(b, a.ActionID); err == nil || w.Permit != "" {
		t.Fatal("permit escaped failed transaction")
	}
	if got, err := s.Get(owner, b, a.ActionID); err != nil || got.State != "preparing" {
		t.Fatal(got, err)
	}
	if _, err := s.db.Exec("DROP TRIGGER fail_evt"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Permit(b, a.ActionID); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(owner, b, 0, 10)
	if err != nil || len(page.Items) != 3 {
		t.Fatal("wrong event count after rollback", err)
	}
	for i, e := range page.Items {
		var got model.Action
		if json.Unmarshal(e.Data, &got) != nil || got.ActionID != a.ActionID || got.State != []string{"queued", "preparing", "submitting"}[i] || e.Seq != int64(i+1) {
			t.Fatalf("wrong event %d", i)
		}
	}
}
