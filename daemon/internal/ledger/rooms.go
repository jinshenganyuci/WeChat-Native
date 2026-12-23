package ledger

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"

	"mobileprobe/internal/model"
)

// Index retained v6 room events too, so enabling a room on an upgraded phone
// invalidates any pending private replies from the old, owner-routed history.
func migrateRooms(tx *sql.Tx) error {
	if _, err := tx.Exec(roomSchema); err != nil {
		return err
	}
	rows, err := tx.Query(`SELECT event_id,data FROM events JOIN incoming USING(event_id)
		WHERE events.kind='message'`)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var id string
		var payload []byte
		if err := rows.Scan(&id, &payload); err != nil {
			return err
		}
		var m model.Inbound
		if json.Unmarshal(payload, &m) == nil && m.Conversation.Type == "room" && model.ValidRoom(m.Conversation.ID) {
			if _, err := tx.Exec(`INSERT OR IGNORE INTO room_sources(event_id,room,via_room) VALUES(?,?,0)`, id, m.Conversation.ID); err != nil {
				return err
			}
		}
	}
	return rows.Err()
}

func roomsFor(tx *sql.Tx, client string, epoch int64) ([]string, error) {
	rows, err := tx.Query("SELECT room FROM room_grants WHERE client=? AND epoch=? AND active=1 ORDER BY room", client, epoch)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	rooms := []string{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		rooms = append(rooms, id)
	}
	return rooms, rows.Err()
}

func (p *DeliveryPolicy) roomLease() string {
	if p.ActivePair == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(p.ActivePair))
	return hex.EncodeToString(sum[:])
}

// The enrollment service may switch clients without changing the WeChat
// binding. Never hand the previous client's group backlog to the new one.
func leaseMatches(tx *sql.Tx, client string, epoch int64, lease string) (bool, error) {
	var ok bool
	err := tx.QueryRow(`SELECT NOT EXISTS(SELECT 1 FROM room_grants WHERE client=? AND epoch=?
		AND active=1 AND pair_digest<>?)`, client, epoch, lease).Scan(&ok)
	return ok, err
}

// Each room transition closes both directions of the old route. Do not
// invalidate unrelated DMs, other rooms or a member's independent grant.
func changeRoom(tx *sql.Tx, client string, epoch int64, room, lease string) error {
	if _, err := tx.Exec(`INSERT INTO room_grants(client,epoch,room,active,pair_digest) VALUES(?,?,?,?,?)
		ON CONFLICT(client,epoch,room) DO UPDATE SET active=excluded.active,pair_digest=excluded.pair_digest,start_after=-1`,
		client, epoch, room, lease != "", lease); err != nil {
		return err
	}
	if _, err := tx.Exec(`UPDATE events SET kind='message.revoked',data=CAST('{}' AS BLOB)
		WHERE client=? AND epoch=? AND kind='message' AND event_id IN
		(SELECT event_id FROM room_sources WHERE room=?)`, client, epoch, room); err != nil {
		return err
	}
	_, err := tx.Exec(`UPDATE incoming SET local_id=NULL WHERE client=? AND epoch=? AND local_id IS NOT NULL
		AND event_id IN (SELECT event_id FROM room_sources WHERE room=?)`, client, epoch, room)
	return err
}

// Resolve eligibility inside the transaction that commits the native page.
// A room grant shadows individual grants even before its baseline is ready.
// A direct import (no native locator) can never create a room-scoped event.
func admitInbox(tx *sql.Tx, client string, epoch int64, m *model.Inbound) (bool, error) {
	if m.RoomGrant || !eligible(*m) {
		return false, nil
	}
	if m.Conversation.Type == "room" {
		var active bool
		var start int64
		err := tx.QueryRow(`SELECT active,start_after FROM room_grants WHERE client=? AND epoch=? AND room=?`,
			client, epoch, m.Conversation.ID).Scan(&active, &start)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return false, err
		}
		if err == nil {
			if start < 0 || m.LocalID <= start {
				return false, nil
			}
			if active {
				if !nativeMessageID(m.MessageID) {
					return false, nil
				}
				m.RoomGrant = true
				if m.OwnerBotQuote == "" {
					return true, nil
				}
				// The owner exception additionally needs a live personal grant.
			}
		}
	}
	if m.LocalID == 0 {
		return allowed(tx, client, epoch, m.SenderID)
	}
	var ok bool
	err := tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM people WHERE client=? AND epoch=? AND person=?
		AND start_after>=0 AND start_after<?)`, client, epoch, m.SenderID, m.LocalID).Scan(&ok)
	return ok, err
}
