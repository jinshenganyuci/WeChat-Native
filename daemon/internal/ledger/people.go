package ledger

import (
	"database/sql"
	"encoding/json"
	"errors"
	"time"

	"mobileprobe/internal/model"
)

const (
	maxPeople = 500
	maxRooms  = 500
	// An incoming source stays usable for the lifetime of its event, subject
	// to revocation. Each outgoing action still has its own short deadline.
	replyWindow = 7 * 24 * time.Hour
)

func peopleFor(tx *sql.Tx, client string, epoch int64) ([]string, error) {
	rows, err := tx.Query("SELECT person FROM people WHERE client=? AND epoch=? ORDER BY person", client, epoch)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	people := []string{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		people = append(people, id)
	}
	return people, rows.Err()
}

func (s *Store) People(client string, b model.Binding) ([]string, error) {
	if client != model.NativeClient {
		return nil, model.ErrForbidden
	}
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) ([]string, error) {
		return peopleFor(tx, client, b.Epoch)
	})
}

func allowed(tx *sql.Tx, client string, epoch int64, sender string) (bool, error) {
	var ok bool
	err := tx.QueryRow("SELECT EXISTS(SELECT 1 FROM people WHERE client=? AND epoch=? AND person=?)",
		client, epoch, sender).Scan(&ok)
	return ok, err
}

// Legacy callers may update contacts only if no room profile is active.
func (s *Store) ReplacePeople(client string, b model.Binding, people []string) error {
	return s.ReplaceGrants(client, b, people, nil)
}

func (s *Store) Grants(client string, b model.Binding) ([]string, []string, error) {
	if client != model.NativeClient {
		return nil, nil, model.ErrForbidden
	}
	p, err := s.grantSnapshot(b, nil)
	return p.people, p.rooms, err
}

// ReplaceGrants revokes both admission and unpermitted work atomically. A
// nil rooms slice identifies a client that cannot isolate group traffic.
func (s *Store) ReplaceGrants(client string, b model.Binding, people, rooms []string) error {
	if client != model.NativeClient {
		return model.ErrForbidden
	}
	if len(people) > maxPeople || len(rooms) > maxRooms {
		return model.ErrInvalid
	}
	add := make(map[string]bool, len(people))
	for _, id := range people {
		if !model.ValidPerson(id) || add[id] {
			return model.ErrInvalid
		}
		add[id] = true
	}
	addRooms := make(map[string]bool, len(rooms))
	for _, id := range rooms {
		if !model.ValidRoom(id) || addRooms[id] {
			return model.ErrInvalid
		}
		addRooms[id] = true
	}
	policy := s.delivery()
	lease := policy.roomLease()
	if lease == "" && len(rooms) > 0 {
		return model.ErrForbidden
	}
	_, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (bool, error) {
		current, err := peopleFor(tx, client, b.Epoch)
		if err != nil {
			return false, err
		}
		currentRooms, err := roomsFor(tx, client, b.Epoch)
		if err != nil {
			return false, err
		}
		if rooms == nil && len(currentRooms) > 0 {
			return false, model.ErrUnsupported
		}
		sameLease, err := leaseMatches(tx, client, b.Epoch, lease)
		if err != nil {
			return false, err
		}
		revoked := false
		for _, id := range currentRooms {
			if addRooms[id] {
				if sameLease {
					delete(addRooms, id)
				}
				continue
			}
			if err := changeRoom(tx, client, b.Epoch, id, ""); err != nil {
				return false, err
			}
			revoked = true
		}
		for id := range addRooms {
			if err := changeRoom(tx, client, b.Epoch, id, lease); err != nil {
				return false, err
			}
			revoked = true // also withdraw old sender-routed work in this room
		}
		for _, id := range current {
			if add[id] {
				delete(add, id)
				continue
			}
			revoked = true
			if _, err := tx.Exec("DELETE FROM people WHERE client=? AND epoch=? AND person=?", client, b.Epoch, id); err != nil {
				return false, err
			}
			// Preserve contiguous delivery and deduplication without returning
			// old message bodies or restoring reply authority on re-grant.
			if _, err := tx.Exec(`UPDATE events SET kind='message.revoked',data=CAST('{}' AS BLOB)
				WHERE kind='message' AND event_id IN (SELECT event_id FROM incoming
				WHERE client=? AND epoch=? AND sender=? AND NOT EXISTS
				(SELECT 1 FROM room_sources WHERE event_id=incoming.event_id AND via_room=1 AND owner_quote=0))`, client, b.Epoch, id); err != nil {
				return false, err
			}
			if _, err := tx.Exec(`UPDATE incoming SET local_id=NULL
				WHERE client=? AND epoch=? AND sender=? AND local_id IS NOT NULL AND NOT EXISTS
				(SELECT 1 FROM room_sources WHERE event_id=incoming.event_id AND via_room=1 AND owner_quote=0)`, client, b.Epoch, id); err != nil {
				return false, err
			}
		}
		for id := range add {
			if _, err := tx.Exec("INSERT INTO people(client,epoch,person) VALUES(?,?,?)", client, b.Epoch, id); err != nil {
				return false, err
			}
		}
		if revoked || len(add) > 0 {
			if _, err := tx.Exec(`INSERT INTO inbox_cursor(epoch) VALUES(?)
                ON CONFLICT(epoch) DO UPDATE SET generation=generation+1,
                position=CASE WHEN ? THEN -1 ELSE position END`, b.Epoch, len(people) == len(add) && len(rooms) == len(addRooms)); err != nil {
				return false, err
			}
		}
		if !revoked {
			return true, nil
		}
		work, err := records(tx, "client=? AND epoch=? AND state IN ('queued','preparing')", client, b.Epoch)
		if err != nil {
			return false, err
		}
		for _, x := range work {
			if err := policy.checkTarget(tx, client, x.idem, x.Request, now); errors.Is(err, model.ErrForbidden) {
				if err := x.move(tx, now, "cancelled", "target_denied"); err != nil {
					return false, err
				}
			} else if err != nil {
				return false, err
			}
		}
		return true, nil
	})
	return err
}

// checkTarget runs inside both acceptance and permit transactions. Group
// membership is not permission. Only an eligible incident in the same room
// and the same client stream can authorize a reply there.
func (p *DeliveryPolicy) checkTarget(tx *sql.Tx, client, key string, r model.ActionRequest, now time.Time) error {
	_, err := p.authorizeTarget(tx, client, key, r, now)
	return err
}

// Resolve only the outer incoming message, never an ID from a quoted preview.
// A source event and its native index must agree in the same transaction.
func (p *DeliveryPolicy) authorizeTarget(tx *sql.Tx, client, key string, r model.ActionRequest, now time.Time) (string, error) {
	if r.Delivery != nil {
		return "", p.authorizeDelivery(tx, now, client, key, r)
	}
	if r.Content.Type == "mention" {
		return "", model.ErrForbidden
	}
	quote := r.Content.Type == "quote"
	if r.Target == (model.Target{Type: "contact", ID: "filehelper"}) {
		if client != model.NativeClient && r.ReplyToEventID == "" && !quote {
			return "", nil
		}
		return "", model.ErrForbidden
	}
	if client != model.NativeClient || r.ReplyToEventID == "" {
		return "", model.ErrForbidden
	}
	sourceID, err := p.replySource(tx, client, r, now)
	if err != nil || !quote {
		return "", err
	}
	if !nativeMessageID(sourceID) {
		return "", model.ErrForbidden
	}
	return sourceID, nil
}

func (p *DeliveryPolicy) replySource(tx *sql.Tx, client string, r model.ActionRequest, now time.Time) (string, error) {
	// Even a previous blanket external-send opt-in must never bypass the
	// exact native-event check on a room-scoped turn.
	var group bool
	if r.Target.Type == "room" {
		if err := tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM room_grants WHERE client=? AND epoch=? AND room=? AND active=1)`,
			client, r.Binding.Epoch, r.Target.ID).Scan(&group); err != nil {
			return "", err
		}
	}
	if group || !p.permitsTarget(r) {
		if r.Target.Type != "room" {
			return "", model.ErrForbidden
		}
		// nativeEvent requires a current sender grant and the real inbox
		// locator. A friend's addressed quote can receive a reply in that
		// exact room. It never authorizes a signed owner delivery.
		m, err := nativeEvent(tx, now, client, r.Binding, r.ReplyToEventID)
		if errors.Is(err, model.ErrNotFound) || errors.Is(err, model.ErrInvalid) {
			return "", model.ErrForbidden
		}
		if err != nil {
			return "", err
		}
		if m.Conversation != r.Target || m.RoomGrant != group {
			return "", model.ErrForbidden
		}
		if group {
			ok, err := leaseMatches(tx, client, r.Binding.Epoch, p.roomLease())
			if err != nil {
				return "", err
			}
			if !ok || p.ActivePair == "" || (m.OwnerBotQuote != "" && !p.isOwner(r.Binding, m.SenderID)) {
				return "", model.ErrForbidden
			}
			return m.MessageID, nil
		}
		if p.isOwner(r.Binding, m.SenderID) {
			if !p.AllowOwnerRoomReplies && !p.AllowProactiveExternal {
				return "", model.ErrForbidden
			}
		} else if p.ActivePair == "" || m.Kind != "quote" || !m.MentionsSelf || !m.MentionsVerified || !validQuote(m.Quoted) {
			return "", model.ErrForbidden
		}
		return m.MessageID, nil
	}
	var payload []byte
	var sourceID, sender string
	err := tx.QueryRow(`SELECT e.data,i.message_id,i.sender FROM events e
		JOIN incoming i USING(client,epoch,event_id)
		WHERE e.client=? AND e.epoch=? AND e.event_id=?
		AND e.kind='message' AND e.occurred>? AND e.occurred<=?`, client, r.Binding.Epoch, r.ReplyToEventID,
		now.Add(-replyWindow).UnixNano(), now.UnixNano()).Scan(&payload, &sourceID, &sender)
	if errors.Is(err, sql.ErrNoRows) {
		return "", model.ErrForbidden
	}
	if err != nil {
		return "", err
	}
	var m model.Inbound
	if json.Unmarshal(payload, &m) != nil || m.RoomGrant || m.Conversation != r.Target || !eligible(m) ||
		m.MessageID != sourceID || m.SenderID != sender {
		return "", model.ErrForbidden
	}
	ok, err := allowed(tx, client, r.Binding.Epoch, sender)
	if err != nil {
		return "", err
	}
	if !ok {
		return "", model.ErrForbidden
	}
	return sourceID, nil
}
