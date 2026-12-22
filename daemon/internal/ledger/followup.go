package ledger

import (
	"database/sql"
	"errors"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

// One fixed window per active owner. A second native mention replaces the first;
// unmentioned traffic cannot prolong it. Measure from WeChat's own createTime so
// draining an old backlog after reconnect cannot start a new conversation.
const ownerRoomWindow = 2 * time.Minute

// No durable schema change. This one-row table belongs to the local SQLite
// connection and updates atomically with the inbox cursor. Restart closes it.
const roomWindowSchema = `CREATE TEMP TABLE IF NOT EXISTS owner_room_window (
	slot INTEGER PRIMARY KEY CHECK(slot=1), pairing TEXT NOT NULL,
	event_id TEXT NOT NULL, started INTEGER NOT NULL
)`

// RoomWindow is private to the authenticated native poller. Its wire form
// omits the pairing lease, owner pin, local cursor, and earlier message body.
type RoomWindow struct {
	Owner     string `json:"owner,omitempty"`
	Room      string `json:"room,omitempty"`
	Anchor    string `json:"anchor,omitempty"`
	StartedMS int64  `json:"started_ms,omitempty"`
	WindowMS  int64  `json:"window_ms,omitempty"`
	pairing   string
}

func recentAnchor(created int64, now time.Time) bool {
	return created > 0 && created > now.Add(-ownerRoomWindow).UnixMilli() && created <= now.Add(time.Second).UnixMilli()
}

func (p *DeliveryPolicy) startFollowup(tx *sql.Tx, b model.Binding, now time.Time, m model.Inbound) error {
	if _, err := tx.Exec(roomWindowSchema); err != nil {
		return err
	}
	if p.ActivePair == "" || !nativeMessageID(m.MessageID) || !recentAnchor(m.CreatedMS, now) {
		_, err := tx.Exec("DELETE FROM owner_room_window")
		return err
	}
	_, err := tx.Exec(`INSERT OR REPLACE INTO owner_room_window(slot,pairing,event_id,started)
		SELECT 1,?,event_id,? FROM incoming WHERE client=? AND epoch=? AND message_id=? AND local_id=?`,
		p.ActivePair, m.CreatedMS, model.NativeClient, b.Epoch, m.MessageID, m.LocalID)
	return err
}

func (p *DeliveryPolicy) window(tx *sql.Tx, b model.Binding, now time.Time, owner string) (RoomWindow, error) {
	var out RoomWindow
	if _, err := tx.Exec(roomWindowSchema); err != nil {
		return out, err
	}
	if p.ActivePair != "" && model.ValidPerson(owner) && p.isOwner(b, owner) {
		out.Owner, out.WindowMS, out.pairing = owner, ownerRoomWindow.Milliseconds(), p.ActivePair
	}
	var event, pair string
	var created int64
	err := tx.QueryRow("SELECT pairing,event_id,started FROM owner_room_window").Scan(&pair, &event, &created)
	if errors.Is(err, sql.ErrNoRows) {
		return out, nil
	}
	if err != nil {
		return out, err
	}
	if out.Owner != "" && pair == p.ActivePair && recentAnchor(created, now) {
		m, err := nativeEvent(tx, now, model.NativeClient, b, event)
		if err != nil && !errors.Is(err, model.ErrNotFound) {
			return out, err
		}
		if err == nil && m.SenderID == owner && m.Conversation.Type == "room" && m.MentionsSelf && m.MentionsVerified {
			out.Room, out.Anchor, out.StartedMS = m.Conversation.ID, m.MessageID, created
			return out, nil
		}
	}
	_, err = tx.Exec("DELETE FROM owner_room_window")
	return out, err
}

// Only the locally pinned administrator among the already allowed friends is
// eligible. The scan hint is never accepted as authorization at commit time.
func (s *Store) OwnerRoomWindow(b model.Binding, people []string) (RoomWindow, error) {
	policy := s.delivery()
	owner := ""
	for _, id := range people {
		if policy.isOwner(b, id) {
			owner = id
			break
		}
	}
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (RoomWindow, error) {
		return policy.window(tx, b, now, owner)
	})
}

func (p *DeliveryPolicy) acceptFollowup(tx *sql.Tx, b model.Binding, now time.Time, m model.Inbound) (bool, error) {
	if !eligible(m) || !p.isOwner(b, m.SenderID) || !recentAnchor(m.CreatedMS, now) {
		return false, nil
	}
	w, err := p.window(tx, b, now, m.SenderID)
	if err != nil || w.Anchor != m.OwnerFollowup || w.Room != m.Conversation.ID ||
		m.CreatedMS < w.StartedMS || m.CreatedMS-w.StartedMS >= w.WindowMS {
		return false, err
	}
	if m.Kind == "text" && strings.TrimSpace(m.Text) == "/结束跟进" {
		// Consume the control locally. Neither it nor later unrelated messages
		// become model input, including when they share a single inbox page.
		_, err := tx.Exec("DELETE FROM owner_room_window")
		return false, err
	}
	return true, nil
}
