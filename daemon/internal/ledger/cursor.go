package ledger

import (
	"database/sql"
	"errors"
	"time"

	"mobileprobe/internal/model"
)

type point struct {
	pos, gen int64
	people   []string
	rooms    []string
	pending  bool
}

func checkpoint(tx *sql.Tx, b model.Binding) (point, error) {
	var p point
	err := tx.QueryRow(`SELECT position,generation,
		EXISTS(SELECT 1 FROM people WHERE epoch=? AND client=? AND start_after<0) OR
		EXISTS(SELECT 1 FROM room_grants WHERE epoch=? AND client=? AND start_after<0)
		FROM inbox_cursor WHERE epoch=?`, b.Epoch, model.NativeClient, b.Epoch, model.NativeClient, b.Epoch).Scan(&p.pos, &p.gen, &p.pending)
	if errors.Is(err, sql.ErrNoRows) {
		return point{pos: -1}, nil
	}
	return p, err
}

// Each new grant starts at a fresh high-water mark. Existing friends keep
// their old offset, even when adding a friend while the clone is offline.
func (s *Store) Inbox(b model.Binding) (int64, []string, int64, error) {
	pos, people, _, generation, err := s.InboxGrants(b)
	return pos, people, generation, err
}

// InboxGrants returns one consistent generation of both independent scopes.
func (s *Store) InboxGrants(b model.Binding) (int64, []string, []string, int64, error) {
	p, err := s.grantSnapshot(b, s.delivery())
	return p.pos, p.people, p.rooms, p.gen, err
}

func (s *Store) grantSnapshot(b model.Binding, scan *DeliveryPolicy) (point, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (point, error) {
		p, err := checkpoint(tx, b)
		if err != nil {
			return point{}, err
		}
		if p.pending {
			p.pos = -1
		}
		if scan != nil {
			if ok, err := leaseMatches(tx, model.NativeClient, b.Epoch, scan.roomLease()); err != nil || !ok {
				return point{}, err
			}
		}
		p.people, err = peopleFor(tx, model.NativeClient, b.Epoch)
		if err == nil {
			p.rooms, err = roomsFor(tx, model.NativeClient, b.Epoch)
		}
		return p, err
	})
}

// QuoteOwner identifies the one granted sender who may quote the bot
// without a mention. Only ID is sent to the Hook. The lease remains local.
type QuoteOwner struct {
	ID      string
	pairing string
}

func (s *Store) InboxOwner(b model.Binding, people []string) QuoteOwner {
	p := s.delivery()
	if p.ActivePair != "" {
		for _, id := range people {
			if model.ValidPerson(id) && p.isOwner(b, id) {
				return QuoteOwner{ID: id, pairing: p.ActivePair}
			}
		}
	}
	return QuoteOwner{}
}

func (s *Store) AcceptInbox(b model.Binding, after, generation, next int64, items []model.Inbound) error {
	return s.acceptInbox(b, after, generation, next, items, nil, false)
}

// AcceptScannedInbox fences a pause, re-pair or owner change while a native
// page was being read. The Hook cannot provide the lease.
func (s *Store) AcceptScannedInbox(b model.Binding, after, generation, next int64, items []model.Inbound, owner QuoteOwner, quotedMedia bool) error {
	return s.acceptInbox(b, after, generation, next, items, &owner, quotedMedia)
}

func (s *Store) acceptInbox(b model.Binding, after, generation, next int64, items []model.Inbound, owner *QuoteOwner, quotedMedia bool) error {
	// The policy can itself consult the store. Read it before the transaction.
	policy := s.delivery()
	lease := policy.roomLease()
	if owner != nil && (owner.pairing != policy.ActivePair || !policy.isOwner(b, owner.ID)) {
		policy = nil
	}
	_, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (bool, error) {
		p, err := checkpoint(tx, b)
		if err != nil {
			return false, err
		}
		if p.gen != generation || generation <= 0 || p.pending != (after == -1) || (!p.pending && after != p.pos) {
			return false, model.ErrConflict
		}
		if ok, err := leaseMatches(tx, model.NativeClient, b.Epoch, lease); err != nil {
			return false, err
		} else if !ok {
			return false, model.ErrConflict
		}
		if next < 0 || next < after || len(items) > 32 {
			return false, model.ErrInvalid
		}
		if p.pending {
			if len(items) != 0 || next < p.pos {
				return false, model.ErrInvalid
			}
			_, err = tx.Exec("UPDATE people SET start_after=? WHERE client=? AND epoch=? AND start_after<0", next, model.NativeClient, b.Epoch)
			if err != nil {
				return false, err
			}
			if _, err = tx.Exec("UPDATE room_grants SET start_after=? WHERE client=? AND epoch=? AND start_after<0", next, model.NativeClient, b.Epoch); err != nil {
				return false, err
			}
			if p.pos >= 0 {
				next = p.pos
			}
		}
		prev := after
		for _, m := range items {
			if m.LocalID <= prev || m.LocalID > next {
				return false, model.ErrInvalid
			}
			prev = m.LocalID
			// Both the negotiated peer capability and the current event's native
			// original-row proof are required. Older or unscoped imports cannot
			// enable resolving the source via the outer quote event.
			m.QuotedMedia = m.QuotedMedia && quotedMedia && quotedMediaKind(m) != ""
			if _, err := appendInbound(tx, now, model.NativeClient, b, m, policy); err != nil {
				return false, err
			}
		}
		if next != p.pos {
			_, err = tx.Exec("UPDATE inbox_cursor SET position=? WHERE epoch=?", next, b.Epoch)
		}
		if err == nil && (p.pending || next != p.pos) {
			_, err = tx.Exec(`DELETE FROM room_grants WHERE client=? AND epoch=? AND active=0
				AND start_after>=0 AND start_after<=?`, model.NativeClient, b.Epoch, next)
		}
		return true, err
	})
	return err
}
