package bridge

import (
	"context"
	"errors"
	"io"
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

func TestVoiceTranscriptUsesOneTriggerAndNoAudio(t *testing.T) {
	l := newCapture(t, "voice")
	ctx := context.Background()
	voice := 0
	for _, c := range l.Capabilities() {
		if c.Name == "voice" {
			voice++
			if !c.Enabled || c.Direction != "receive" || c.MaxBytes != 0 || len(c.MIMETypes) != 0 {
				t.Fatal("obsolete audio capability advertised", c)
			}
		}
	}
	if voice != 1 {
		t.Fatal("missing voice transcription")
	}
	if _, err := l.FetchMedia(ctx, model.NativeClient, l.b, l.event, io.Discard); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("raw audio still available", err)
	}
	if _, err := l.Transcript(ctx, "mac-lab", l.b, l.event); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("wrong client reached the adapter", err)
	}
	if _, err := l.Transcript(ctx, model.NativeClient, l.b, "11"); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("raw locator accepted as an event id", err)
	}
	id, done := l.start(t, ctx, nil)
	m := hookCommand(l.b, "transcript", id)
	m.State = "pending"
	exchange(t, l.c, m, "recorded")
	if res := <-done; res.err != nil || res.file.State != "pending" || res.text != "" {
		t.Fatal("unexpected pending result", res)
	}
	id, done = l.start(t, ctx, nil)
	m.ID, m.State = id, "ready"
	m.Text = textPtr("语音测试，听得清楚。")
	exchange(t, l.c, m, "recorded")
	if res := <-done; res.err != nil || res.file.State != "ready" || res.text != *m.Text {
		t.Fatal("transcript was not delivered", res)
	}
	page, err := l.Events(model.NativeClient, l.b, 0, 10)
	if err != nil || len(page.Items) != 1 || page.Items[0].EventID != l.event {
		t.Fatal("transcript created a second message event", err)
	}
	if _, err := l.Prepare(l.b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("transcript created outgoing work", err)
	}
}

func textPtr(s string) *string { return &s }

func TestVoiceTranscriptInvalidOrRevoked(t *testing.T) {
	l := newCapture(t, "voice")
	ctx := context.Background()
	for _, tc := range []struct{ state, text string }{
		{"ready", ""}, {"ready", "\u3000"}, {"ready", "voice\ntext"},
		{"ready", strings.Repeat("字", 8001)}, {"pending", "leak"}, {"too_large", ""},
	} {
		id, done := l.start(t, ctx, nil)
		m := hookCommand(l.b, "transcript", id)
		m.State, m.Text = tc.state, textPtr(tc.text)
		exchange(t, l.c, m, "denied")
		if res := <-done; !errors.Is(res.err, model.ErrInvalid) || res.text != "" {
			t.Fatal("invalid result was delivered", res.err)
		}
	}
	id, done := l.start(t, ctx, nil)
	if err := l.ReplacePeople(model.NativeClient, l.b, nil); err != nil {
		t.Fatal(err)
	}
	m := hookCommand(l.b, "transcript", id)
	m.State, m.Text = "ready", textPtr("revoked")
	exchange(t, l.c, m, "denied")
	if res := <-done; !errors.Is(res.err, model.ErrNotFound) || res.text != "" {
		t.Fatal("revoked result was delivered", res)
	}
}

func TestVoiceTranscriptDisconnectAndLegacy(t *testing.T) {
	l := newCapture(t, "voice")
	ctx := context.Background()
	_, done := l.start(t, ctx, nil)
	l.c.Close()
	if res := <-done; !errors.Is(res.err, model.ErrOffline) {
		t.Fatal("disconnect did not invalidate the request", res)
	}
	l.c = l.pair(t)
	hello := message{Op: "hello", Account: l.b.AccountID, UID: 99910355, Build: 3240, M3: true, M4: true, Phase2: true}
	bound := exchange(t, l.c, hello, "bound")
	if !bound.Phase2 || bound.VoiceText || l.b != bound.Binding {
		t.Fatal("legacy negotiation changed the binding or enabled transcripts")
	}
	if _, err := l.Transcript(ctx, model.NativeClient, l.b, l.event); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("old hook got a transcript request", err)
	}
	l.c = l.pair(t)
	hello.VoiceText = true
	exchange(t, l.c, hello, "bound")
	exchange(t, l.c, hookCommand(l.b, "poll", ""), "inbox")
	scan := hookCommand(l.b, "incoming", "")
	scan.Unavailable = true
	exchange(t, l.c, scan, "recorded")
	id, done := l.start(t, ctx, nil)
	m := hookCommand(l.b, "transcript", id)
	m.State = "unavailable"
	exchange(t, l.c, m, "recorded")
	if res := <-done; res.err != nil || res.file.State != "unavailable" || res.text != "" {
		t.Fatal("expected a read-only retry", res)
	}
}
