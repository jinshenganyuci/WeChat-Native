package bridge

import (
	"context"
	"errors"
	"io"
	"slices"
	"strings"
	"testing"

	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

func TestVideoFetchPermissions(t *testing.T) {
	l := newCapture(t, "video")
	n := 0
	for _, c := range l.Capabilities() {
		if !model.RequiresPhase2(c.Name) || !c.Enabled {
			continue
		}
		n++
		if c.Name == "video" && (c.MaxBytes != media.MaxVideoBytes || !slices.Contains(c.MIMETypes, "video/mp4")) {
			t.Fatal("wrong MIME or byte limit", c)
		}
		if c.Name == "voice" {
			t.Fatal("new voice capability offered to a legacy hook")
		}
	}
	if n != 4 {
		t.Fatal("missing negotiated capabilities", n)
	}
	id, result := l.start(t, context.Background(), io.Discard)
	m := fileHeader(l.b, id, media.MaxVideoBytes+1)
	m.MIME = "video/mp4"
	exchange(t, l.c, m, "denied")
	if got := <-result; !errors.Is(got.err, model.ErrInvalid) {
		t.Fatal("oversized attachment accepted", got)
	}
	id, result = l.start(t, context.Background(), io.Discard)
	m.ID, m.Size = id, media.MaxVideoBytes
	exchange(t, l.c, m, "recorded")
	l.c.Close()
	if got := <-result; !errors.Is(got.err, model.ErrOffline) {
		t.Fatal("partial attachment delivered", got)
	}
}

func TestQuoteIPCAndRecovery(t *testing.T) {
	l := newCapture(t, "voice")
	r := sendRequest(l.b)
	r.Target.ID, r.ReplyToEventID, r.Content.Type = "alice", l.event, "quote"
	a, _, err := l.Submit(model.NativeClient, "quote", r)
	if err != nil {
		t.Fatal(err)
	}
	poll := hookCommand(l.b, "poll", "")
	prep := exchange(t, l.c, poll, "prepare")
	if prep.ID != a.ActionID || !prep.Content.Equal(r.Content) || prep.Target != "alice" || !prep.Controlled || prep.QuoteMessageID != "9223372036854775807" {
		t.Fatal("prepare did not use the authorized native source")
	}
	permit := exchange(t, l.c, hookCommand(l.b, "permit", a.ActionID), "permit")
	if permit.QuoteMessageID != prep.QuoteMessageID || permit.Permit == "" {
		t.Fatal("permit changed source")
	}
	report := hookCommand(l.b, "report", a.ActionID)
	report.Permit, report.Native, report.State = permit.Permit, "111", "unknown"
	exchange(t, l.c, report, "recorded")
	if err := l.ReplacePeople(model.NativeClient, l.b, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := l.Reconcile(model.NativeClient, l.b, a.ActionID); err != nil {
		t.Fatal(err)
	}
	query := exchange(t, l.c, poll, "query")
	if query.QuoteMessageID != prep.QuoteMessageID || query.Permit != permit.Permit || query.Native != "111" {
		t.Fatal("query changed correlation identity")
	}
	exchange(t, l.c, hookCommand(l.b, "permit", a.ActionID), "denied")
	report.State = "sent"
	if res := exchange(t, l.c, report, "recorded"); res.State != "sent" {
		t.Fatal("late receipt ignored")
	}
}

func TestLateMediaQueryNeedsNoUpload(t *testing.T) {
	for _, kind := range []string{"video"} {
		t.Run(kind, func(t *testing.T) {
			l := newCapture(t, kind)
			r := sendRequest(l.b)
			r.Target.ID, r.ReplyToEventID = "alice", l.event
			r.Content = model.Content{Type: kind, MediaID: "m_expired", SHA256: strings.Repeat("b", 64)}
			// Seed the journal directly to simulate a previously authorized
			// send whose private upload no longer exists on disk.
			a, _, err := l.Store.Submit(model.NativeClient, "lost-upload", r)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := l.Prepare(l.b); err != nil {
				t.Fatal(err)
			}
			w, err := l.Permit(l.b, a.ActionID)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = l.Report(model.Report{Binding: l.b, ActionID: a.ActionID, Permit: w.Permit, NativeID: "101", State: "unknown"}); err != nil {
				t.Fatal(err)
			}
			if _, err = l.Reconcile(model.NativeClient, l.b, a.ActionID); err != nil {
				t.Fatal(err)
			}
			q := exchange(t, l.c, hookCommand(l.b, "poll", ""), "query")
			if !q.Content.Equal(r.Content) || q.Permit != w.Permit || q.Native != "101" || q.QuoteMessageID != "" {
				t.Fatal("expired upload prevented read-only receipt verification")
			}
			exchange(t, l.c, hookCommand(l.b, "permit", a.ActionID), "denied")
		})
	}
}

func TestDowngradePreservesQueuedPhase2AndLegacyTraffic(t *testing.T) {
	l := newCapture(t, "video")
	r := sendRequest(l.b)
	r.Target.ID, r.ReplyToEventID, r.Content.Type = "alice", l.event, "quote"
	a, _, err := l.Submit(model.NativeClient, "new", r)
	if err != nil {
		t.Fatal(err)
	}
	c := l.pair(t)
	bound := exchange(t, c, message{Op: "hello", Account: l.b.AccountID, UID: 99910355, Build: 3240, M3: true, M4: true}, "bound")
	if bound.Phase2 || bound.Binding != l.b {
		t.Fatal("incorrect downgrade")
	}
	for _, cap := range l.Capabilities() {
		if model.RequiresPhase2(cap.Name) {
			t.Fatal("new capability advertised on M4", cap.Name)
		}
	}
	if _, _, err := l.Submit(model.NativeClient, "other", r); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("new action accepted with old peer", err)
	}
	if prev, replay, err := l.Submit(model.NativeClient, "new", r); err != nil || !replay || prev.ActionID != a.ActionID {
		t.Fatal("same-key lookup broken on downgrade", err)
	}
	if _, err := l.FetchMedia(context.Background(), model.NativeClient, l.b, l.event, io.Discard); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("old peer received a video read", err)
	}
	if _, start, err := l.ClaimDownload(model.NativeClient, l.b, l.event); err != nil || !start {
		t.Fatal("unsupported read consumed download grant", err)
	}
	legacy, _, err := l.Submit("mac-lab", "legacy", sendRequest(l.b))
	if err != nil {
		t.Fatal(err)
	}
	poll := hookCommand(l.b, "poll", "")
	exchange(t, c, poll, "inbox")
	scan := hookCommand(l.b, "incoming", "")
	scan.Unavailable = true
	exchange(t, c, scan, "recorded")
	if prep := exchange(t, c, poll, "prepare"); prep.ID != legacy.ActionID || prep.QuoteMessageID != "" {
		t.Fatal("legacy request blocked by unsupported task")
	}
	if got, err := l.Get(model.NativeClient, l.b, a.ActionID); err != nil || got.State != "queued" {
		t.Fatal("unsupported task was mutated", err)
	}
}
