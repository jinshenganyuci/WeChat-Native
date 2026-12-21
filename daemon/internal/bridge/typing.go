package bridge

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
)

const (
	typingFresh       = 10 * time.Second
	typingCallTimeout = 2 * time.Second
	typingGap         = 6 * time.Second
	typingLimit       = 64
)

type typingCall struct {
	ctx       context.Context
	id, event string
	active    bool
	result    chan error
}

// Keep the latest origin for each conversation until it ages out, including
// attempted and stopped starts. This prevents late requests from an older
// turn stopping the indicator for a newer turn on the same live connection.
type typingLease struct {
	event          string
	localID        int64
	started, until time.Time
	stopped        bool
}

// Typing offers one ephemeral signal to the authenticated live peer. Unlike
// a send action it uses no durable queue, no permit, and no retry on timeout.
func (s *Service) Typing(ctx context.Context, client string, b model.Binding, eventID string, active bool) (model.Typing, error) {
	if client != model.NativeClient {
		return model.Typing{}, model.ErrForbidden
	}
	s.mu.Lock()
	p, current, last := s.current, s.bound, s.last
	s.mu.Unlock()
	if current != b {
		return model.Typing{}, model.ErrBinding
	}
	if p == nil || ctx.Err() != nil || time.Since(last) >= 14*time.Second {
		return model.Typing{}, model.ErrOffline
	}
	if p.typings == nil {
		return model.Typing{}, model.ErrUnsupported
	}
	if _, err := s.TypingOrigin(client, b, eventID); err != nil {
		return model.Typing{}, err
	}

	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return model.Typing{}, err
	}
	ctx, cancel := context.WithTimeout(ctx, typingCallTimeout)
	defer cancel()
	call := &typingCall{ctx: ctx, id: hex.EncodeToString(nonce[:]), event: eventID,
		active: active, result: make(chan error, 1)}
	select {
	case <-ctx.Done():
		return model.Typing{}, model.ErrOffline
	case <-p.done:
		return model.Typing{}, model.ErrOffline
	case p.typings <- call:
	}
	select {
	case <-ctx.Done():
		return model.Typing{}, model.ErrOffline
	case <-p.done:
		return model.Typing{}, model.ErrOffline
	case err := <-call.result:
		if err != nil {
			return model.Typing{}, err
		}
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.bound != b {
			return model.Typing{}, model.ErrBinding
		}
		if ctx.Err() != nil || s.current != p {
			return model.Typing{}, model.ErrOffline
		}
		if _, err := s.TypingOrigin(client, b, eventID); err != nil {
			return model.Typing{}, err
		}
		return model.Typing{Binding: b, EventID: eventID, Active: active}, nil
	}
}

func (p *peer) requestTyping(call *typingCall) reply {
	s := p.s
	s.mu.Lock()
	defer s.mu.Unlock()
	deny := func(err error) reply {
		call.result <- err
		return reply{"op": "idle"}
	}
	if call.ctx.Err() != nil || s.current != p || s.bound != p.b {
		return deny(model.ErrOffline)
	}
	// Revalidate the native row and grant immediately before issuing the frame.
	src, err := s.TypingOrigin(model.NativeClient, p.b, call.event)
	if err != nil {
		return deny(err)
	}
	now := time.Now()
	for target, lease := range s.typingLeases {
		if !now.Before(lease.until) {
			delete(s.typingLeases, target)
		}
	}
	target := src.Target
	stopUntil := src.ImportedAt.Add(ledger.TypingWindow)
	until := stopUntil
	if call.active {
		until = src.ImportedAt.Add(typingFresh)
		if !now.Before(until) {
			return deny(model.ErrNotFound)
		}
	}
	expires, _ := call.ctx.Deadline()
	if expires.After(until) {
		expires = until
	}
	if !now.Before(expires) || call.ctx.Err() != nil {
		return deny(model.ErrOffline)
	}
	if err := s.claimTyping(target, src.LocalID, call, stopUntil, now); err != nil {
		return deny(err)
	}
	p.typing = call
	p.lastExtra = true
	return reply{"op": "typing", "binding": p.b, "id": call.id, "local_id": src.LocalID,
		"message_id": src.MessageID, "target": target, "active": call.active, "expires": expires.UnixMilli()}
}

func (s *Service) claimTyping(target string, localID int64, call *typingCall, until, now time.Time) error {
	lease, exists := s.typingLeases[target]
	if call.active {
		if exists && (localID <= lease.localID || lease.event == call.event) {
			return model.ErrConflict
		}
		if (exists && now.Sub(lease.started) < typingGap) || (!exists && len(s.typingLeases) >= typingLimit) {
			return model.ErrFull
		}
		s.typingLeases[target] = typingLease{event: call.event, localID: localID, started: now, until: until}
		return nil
	}
	if !exists || lease.event != call.event || lease.localID != localID || lease.stopped {
		return model.ErrNotFound
	}
	lease.stopped = true
	s.typingLeases[target] = lease
	return nil
}

// Called with s.mu held after the peer and binding are checked.
func (p *peer) completeTyping(m message) reply {
	call := p.typing
	if call == nil || m.ID != call.id {
		return reply{"op": "denied"}
	}
	p.typing = nil
	if call.ctx.Err() != nil {
		call.result <- model.ErrOffline
		return reply{"op": "denied"}
	}
	if _, err := p.s.TypingOrigin(model.NativeClient, p.b, call.event); err != nil {
		call.result <- err
		return reply{"op": "denied"}
	}
	switch m.State {
	case "queued":
		call.result <- nil
	case "unavailable":
		call.result <- model.ErrUnsupported
	default:
		call.result <- model.ErrInvalid
		return reply{"op": "denied"}
	}
	return reply{"op": "recorded"}
}
