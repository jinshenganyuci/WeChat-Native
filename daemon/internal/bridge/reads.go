package bridge

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/model"
)

func isHelper(target model.Target) bool {
	return target == (model.Target{Type: "contact", ID: "filehelper"})
}

// The ledger verifies current authority at prepare and permit. These checks
// additionally fence the wire format and preserve read-only receipt recovery
// after revocation, which must never require a new permit.
func (p *peer) validWork(w model.Work) bool {
	r := w.Request
	if r.Binding != p.b || w.Action.Binding != p.b || r.Action != "send" || r.Content.Type == "voice" {
		return false
	}
	if !p.support.Supports(r) {
		return false
	}
	if r.Content.Type == "mention" && (!r.Delivery.MentionChannel() || r.ReplyToEventID != "" ||
		!model.ValidRoomMention(r.Target, r.Content)) {
		return false
	}
	if r.Content.Type == "quote" {
		if r.ReplyToEventID == "" || !nativePattern.MatchString(w.QuoteMessageID) || isHelper(r.Target) {
			return false
		}
	} else if w.QuoteMessageID != "" {
		return false
	}
	if isHelper(r.Target) {
		return r.ReplyToEventID == ""
	}
	if !p.m3 || w.Client != model.NativeClient {
		return false
	}
	return (r.Target.Type == "contact" && model.ValidPerson(r.Target.ID)) ||
		(r.Target.Type == "room" && model.ValidRoom(r.Target.ID) && (r.ReplyToEventID != "" || r.Delivery != nil))
}

type inboxScan struct {
	after, generation int64
	owner             ledger.QuoteOwner
}

func (p *peer) nextRead() (reply, error) {
	if !time.Now().Before(p.nextScan) {
		after, people, rooms, generation, err := p.s.InboxGrants(p.b)
		if err != nil {
			return nil, err
		}
		// An old Hook cannot filter the scoped rooms safely. Keep the cursor
		// intact until it reconnects with support or the rooms are revoked.
		if (len(people) > 0 || len(rooms) > 0) && (len(rooms) == 0 || p.roomGrants) {
			owner := p.s.InboxOwner(p.b, people)
			p.scan = &inboxScan{after: after, generation: generation, owner: owner}
			p.lastExtra = true
			return reply{"op": "inbox", "binding": p.b, "after": after, "people": people, "phase2": p.support.Phase2,
				"rooms": rooms, "owner_id": owner.ID}, nil
		}
		// No authorization means no native message query, even for a watermark.
		p.nextScan = time.Time{}
	}
	select {
	case call := <-p.applications:
		return p.requestFriend(call), nil
	case call := <-p.favorites:
		return p.requestFavorite(call), nil
	case call := <-p.fetches:
		return p.requestFetch(call), nil
	case call := <-p.directory:
		if call.ctx.Err() == nil {
			return p.directoryRequest(call), nil
		}
	default:
	}
	return nil, nil
}

// The peer protocol is serial. Only the operation requested on this exact
// live peer can complete. The caller holds s.mu through publication or commit.
func (p *peer) completeRead(m message) (reply, error) {
	if !p.m3 {
		return nil, model.ErrInvalid
	}
	switch {
	case p.page != nil && m.Op == "page":
		call := p.page
		p.page = nil
		if call.ctx.Err() == nil {
			call.result <- p.readPage(call, m)
		}
	case p.scan != nil && m.Op == "incoming":
		scan := p.scan
		p.scan = nil
		p.nextScan = time.Now().Add(2500 * time.Millisecond)
		if !m.Unavailable {
			var items []model.Inbound
			if m.After == nil || json.Unmarshal(m.Items, &items) != nil || items == nil {
				return nil, model.ErrInvalid
			}
			for _, item := range items {
				if !p.support.Phase2 && model.RequiresPhase2(item.Kind) {
					return nil, model.ErrUnsupported
				}
			}
			err := p.s.AcceptScannedInbox(p.b, scan.after, scan.generation, *m.After, items, scan.owner, p.quotedMedia)
			if err != nil && !errors.Is(err, model.ErrConflict) {
				return nil, err
			}
			// Reload grants promptly on a policy race and drain busy pages
			// without imposing an idle interval on the backlog.
			if err != nil || scan.after < 0 || len(items) >= 16 {
				p.nextScan = time.Now()
			}
		}
	default:
		return nil, model.ErrInvalid
	}
	return reply{"op": "recorded"}, nil
}

func (p *peer) wait(ctx context.Context) (reply, error) {
	delay := 5 * time.Second
	if !p.nextScan.IsZero() && time.Until(p.nextScan) < delay {
		delay = time.Until(p.nextScan)
	}
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-p.s.wake:
	case call := <-p.applications:
		return p.requestFriend(call), nil
	case call := <-p.favorites:
		return p.requestFavorite(call), nil
	case call := <-p.fetches:
		return p.requestFetch(call), nil
	case call := <-p.directory:
		if call.ctx.Err() == nil {
			return p.directoryRequest(call), nil
		}
	case call := <-p.typings:
		return p.requestTyping(call), nil
	case <-time.After(delay):
	}
	return reply{"op": "idle"}, nil
}
