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
	pending  bool
}

func checkpoint(tx *sql.Tx, b model.Binding) (point, error) {
	var p point
	err := tx.QueryRow(`SELECT position,generation, EXISTS(SELECT 1 FROM people WHERE epoch=? AND client=? AND start_after<0) FROM inbox_cursor WHERE epoch=?`, b.Epoch, model.NativeClient, b.Epoch).Scan(&p.pos, &p.gen, &p.pending)
	if errors.Is(err, sql.ErrNoRows) {
		return point{pos: -1}, nil
	}
	return p, err
}

// Each new grant starts at a fresh high-water mark. Existing friends keep
// their old offset, even when adding a friend while the clone is offline.
func (s *Store) Inbox(b model.Binding) (int64, []string, int64, error) {
	p, err := transact(s, &b, func(tx *sql.Tx, _ time.Time) (point, error) {
		p, err := checkpoint(tx, b)
		if err != nil {
			return point{}, err
		}
		if p.pending {
			p.pos = -1
		}
		p.people, err = peopleFor(tx, model.NativeClient, b.Epoch)
		return p, err
	})
	return p.pos, p.people, p.gen, err
}

func (s *Store) AcceptInbox(b model.Binding, after, generation, next int64, items []model.Inbound) error {
	return s.acceptInbox(b, after, generation, next, items, nil, false)
}

// AcceptScannedInbox additionally fences a pause, re-pair or owner change
// while a native page was being read. The hook cannot provide the lease.
func (s *Store) AcceptScannedInbox(b model.Binding, after, generation, next int64, items []model.Inbound, scan RoomWindow, quotedMedia bool) error {
	return s.acceptInbox(b, after, generation, next, items, &scan, quotedMedia)
}

func (s *Store) acceptInbox(b model.Binding, after, generation, next int64, items []model.Inbound, scan *RoomWindow, quotedMedia bool) error {
	// The deployment policy can itself consult the store, never read it inside a transaction.
	var policy *DeliveryPolicy
	for _, m := range items {
		if m.OwnerFollowup != "" || m.OwnerBotQuote != "" || (m.CreatedMS > 0 && m.Conversation.Type == "room") {
			policy = s.delivery()
			if scan != nil && (scan.pairing != policy.ActivePair || !policy.isOwner(b, scan.Owner)) {
				policy.ActivePair = ""
			}
			break
		}
	}
	_, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (bool, error) {
		p, err := checkpoint(tx, b)
		if err != nil {
			return false, err
		}
		if p.gen != generation || generation <= 0 || p.pending != (after == -1) || (!p.pending && after != p.pos) {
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
			var allowed bool
			err = tx.QueryRow("SELECT EXISTS(SELECT 1 FROM people WHERE client=? AND epoch=? AND person=? AND start_after>=0 AND start_after<?)", model.NativeClient, b.Epoch, m.SenderID, m.LocalID).Scan(&allowed)
			if err != nil {
				return false, err
			}
			if !allowed {
				continue
			}
			// Both the negotiated peer capability and the current event's native
			// original-row proof are required. Older or unscoped imports cannot
			// enable resolving the source via the outer quote event.
			m.QuotedMedia = m.QuotedMedia && quotedMedia && quotedMediaKind(m) != ""
			if m.OwnerFollowup != "" {
				keep, err := policy.acceptFollowup(tx, b, now, m)
				if err != nil {
					return false, err
				}
				if !keep {
					continue
				}
			}
			added, err := appendInbound(tx, now, model.NativeClient, b, m, policy)
			if err != nil {
				return false, err
			}
			if added && policy != nil && m.MentionsSelf && m.Conversation.Type == "room" && policy.isOwner(b, m.SenderID) {
				if err := policy.startFollowup(tx, b, now, m); err != nil {
					return false, err
				}
			}
		}
		if next != p.pos {
			_, err = tx.Exec("UPDATE inbox_cursor SET position=? WHERE epoch=?", next, b.Epoch)
		}
		return true, err
	})
	return err
}
