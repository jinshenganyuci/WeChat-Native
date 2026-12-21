package bridge

import (
	"context"
	"encoding/hex"
	"errors"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestTypingClaimsAreOneShotAndOrdered(t *testing.T) {
	s := &Service{typingLeases: make(map[string]typingLease)}
	now := time.Now()
	until := now.Add(time.Minute)
	check := func(event string, row int64, active bool, at time.Time, want error) {
		t.Helper()
		err := s.claimTyping("alice", row, &typingCall{event: event, active: active}, until, at)
		if !errors.Is(err, want) {
			t.Fatalf("claim %v for %s at row %d: got %v, want %v", active, event, row, err, want)
		}
	}
	check("first", 10, false, now, model.ErrNotFound)
	check("first", 10, true, now, nil)
	check("first", 10, true, now, model.ErrConflict)
	check("second", 11, true, now, model.ErrFull)
	check("first", 10, false, now, nil)
	check("first", 10, false, now, model.ErrNotFound)
	check("second", 11, true, now.Add(typingGap), nil)
	check("first", 10, false, now.Add(typingGap), model.ErrNotFound)
	check("first", 10, true, now.Add(typingGap), model.ErrConflict)
	check("second", 11, false, now.Add(typingGap), nil)
}

func TestTypingNegotiationAndDispatch(t *testing.T) {
	l := newCapture(t, "file")
	ctx := context.Background()
	advertised := func() bool {
		for _, c := range l.Capabilities() {
			if c.Name == "typing" {
				if c.Direction != "send" || !c.Enabled || c.MaxBytes != 0 || len(c.MIMETypes) != 0 {
					t.Fatal("invalid typing capability", c)
				}
				return true
			}
		}
		return false
	}
	if advertised() {
		t.Fatal("legacy hook advertised typing")
	}
	if _, err := l.Typing(ctx, model.NativeClient, l.b, l.event, true); !errors.Is(err, model.ErrUnsupported) {
		t.Fatal("legacy hook allowed typing", err)
	}
	l.c = l.pair(t)
	bound := exchange(t, l.c, message{Op: "hello", Account: l.b.AccountID, UID: 99910355, Build: 3240, M3: true, M4: true, Typing: true}, "bound")
	if bound.Binding != l.b || !bound.Typing || !advertised() {
		t.Fatal("typing handshake did not preserve binding and capability")
	}
	if _, err := l.Typing(ctx, model.NativeClient, l.b, "11", true); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("typing accepted a raw native row", err)
	}
	exchange(t, l.c, hookCommand(l.b, "poll", ""), "inbox")
	m := hookCommand(l.b, "incoming", "")
	m.Unavailable = true
	exchange(t, l.c, m, "recorded")
	for _, active := range []bool{true, false} {
		type typingResult struct {
			signal model.Typing
			err    error
		}
		done := make(chan typingResult, 1)
		go func() {
			signal, err := l.Typing(ctx, model.NativeClient, l.b, l.event, active)
			done <- typingResult{signal, err}
		}()
		var wire hookResponse
		for attempt := 0; attempt < 3; attempt++ {
			var err error
			wire, err = ipcExchange(l.c, hookCommand(l.b, "poll", ""))
			if err != nil || (wire.Op != "typing" && wire.Op != "idle") {
				t.Fatal("typing poll", wire.Op, err)
			}
			if wire.Op == "typing" {
				break
			}
		}
		decoded, err := hex.DecodeString(wire.ID)
		now := time.Now()
		if wire.Op != "typing" || err != nil || len(decoded) != 16 || wire.Binding != l.b ||
			wire.LocalID != 11 || wire.MessageID != "9223372036854775807" || wire.Target != "alice" ||
			wire.Active == nil || *wire.Active != active || wire.Expires <= now.UnixMilli() ||
			wire.Expires > now.Add(typingCallTimeout).UnixMilli() {
			t.Fatal("incorrect binding or native typing origin on the wire", wire)
		}
		wrong := hookCommand(l.b, "typing", "unrelated")
		wrong.State = "queued"
		exchange(t, l.c, wrong, "denied")
		ack := hookCommand(l.b, "typing", wire.ID)
		ack.State = "queued"
		exchange(t, l.c, ack, "recorded")
		want := model.Typing{Binding: l.b, EventID: l.event, Active: active}
		if got := <-done; got.err != nil || got.signal != want {
			t.Fatal("typing response did not match origin", got)
		}
		exchange(t, l.c, ack, "denied")
	}
	if _, err := l.Prepare(l.b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("typing created a durable send", err)
	}
}
