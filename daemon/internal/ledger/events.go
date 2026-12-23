package ledger

import (
	"database/sql"
	"encoding/json"
	"errors"
	"time"

	"mobileprobe/internal/model"
)

// A stream is per authorized client and binding. Neither unrelated activity
// nor an account change can create holes in another stream's sequence.
func emitAction(tx *sql.Tx, client string, a model.Action) error {
	_, err := emit(tx, client, a.Binding.Epoch, a.UpdatedAt, "action.changed", a)
	return err
}

func emit(tx *sql.Tx, client string, epoch int64, at time.Time, kind string, data any) (string, error) {
	payload, err := json.Marshal(data)
	if err != nil {
		return "", err
	}
	id, err := randomID()
	if err != nil {
		return "", err
	}
	var seq int64
	err = tx.QueryRow(`INSERT INTO streams(client,epoch,latest) VALUES(?,?,1)
		ON CONFLICT(client,epoch) DO UPDATE SET latest=latest+1 RETURNING latest`, client, epoch).Scan(&seq)
	if err != nil {
		return "", err
	}
	_, err = tx.Exec(`INSERT INTO events(client,epoch,seq,event_id,occurred,kind,data)
		VALUES(?,?,?,?,?,?,?)`, client, epoch, seq, id, at.UnixNano(), kind, payload)
	return id, err
}

type stream struct {
	model.CursorRange
	ack int64
}

func readStream(tx *sql.Tx, client string, b model.Binding) (stream, error) {
	var st stream
	if !validID(client) {
		return st, model.ErrInvalid
	}
	err := tx.QueryRow("SELECT floor,latest,ack FROM streams WHERE client=? AND epoch=?", client, b.Epoch).
		Scan(&st.MinAfter, &st.Latest, &st.ack)
	if errors.Is(err, sql.ErrNoRows) {
		return stream{}, nil
	}
	return st, err
}

func (st stream) check(after int64) error {
	if after < 0 || after > st.Latest {
		return model.ErrInvalid
	}
	if after < st.MinAfter {
		return model.ErrGap
	}
	return nil
}

func (s *Store) Range(client string, b model.Binding) (model.CursorRange, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (model.CursorRange, error) {
		st, err := readStream(tx, client, b)
		return st.CursorRange, err
	})
}

func (s *Store) Events(client string, b model.Binding, after int64, limit int) (model.EventPage, error) {
	policy := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (model.EventPage, error) {
		p := model.EventPage{Binding: b, Items: []model.Event{}, NextAfter: after}
		if limit < 1 || limit > 200 {
			return p, model.ErrInvalid
		}
		st, err := readStream(tx, client, b)
		if err != nil {
			return p, err
		}
		if err := st.check(after); err != nil {
			return p, err
		}
		rows, err := tx.Query(`SELECT seq,e.event_id,occurred,kind,data,COALESCE(rs.via_room,0),
			COALESCE(rs.room,''),COALESCE(g.pair_digest,'')
			FROM events e LEFT JOIN room_sources rs ON e.event_id=rs.event_id
			LEFT JOIN room_grants g ON e.client=g.client AND e.epoch=g.epoch AND rs.room=g.room AND g.active=1
			WHERE e.client=? AND e.epoch=? AND seq>? ORDER BY seq LIMIT ?`, client, b.Epoch, after, limit)
		if err != nil {
			return p, err
		}
		defer rows.Close()
		for rows.Next() {
			var ts int64
			var data []byte
			var viaRoom bool
			var room, lease string
			e := model.Event{Binding: b}
			if err := rows.Scan(&e.Seq, &e.EventID, &ts, &e.Type, &data, &viaRoom, &room, &lease); err != nil {
				return p, err
			}
			if e.Seq != p.NextAfter+1 {
				return p, model.ErrGap
			}
			// Older app versions may have queued unaddressed room chatter.
			// Preserve the stream position but never expose its body on replay.
			if e.Type == "message" {
				var m model.Inbound
				if json.Unmarshal(data, &m) != nil || !eligible(m) || m.RoomGrant != viaRoom ||
					(m.Conversation.Type == "room" && room != m.Conversation.ID) ||
					(viaRoom && (lease == "" || lease != policy.roomLease() || m.OwnerBotQuote != "" && !policy.isOwner(b, m.SenderID))) {
					e.Type, data = "message.revoked", []byte("{}")
				}
			}
			e.OccurredAt, e.Data = time.Unix(0, ts).UTC(), data
			p.Items = append(p.Items, e)
			p.NextAfter = e.Seq
		}
		if err := rows.Err(); err != nil {
			return p, err
		}
		p.HasMore = p.NextAfter < st.Latest
		if p.HasMore && len(p.Items) < limit {
			return p, model.ErrGap
		}
		return p, nil
	})
}

// Ack never deletes a page. Clients may re-read earlier retained positions;
// duplicate or reordered acknowledgements cannot move the watermark back.
func (s *Store) Ack(client string, b model.Binding, after int64) error {
	_, err := transact(s, &b, func(tx *sql.Tx, _ time.Time) (bool, error) {
		st, err := readStream(tx, client, b)
		if err != nil {
			return false, err
		}
		if err := st.check(after); err != nil {
			return false, err
		}
		if after > st.ack {
			_, err = tx.Exec("UPDATE streams SET ack=? WHERE client=? AND epoch=?", after, client, b.Epoch)
		}
		return true, err
	})
	return err
}

func (s *Store) Acked(client string, b model.Binding) (int64, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (int64, error) {
		st, err := readStream(tx, client, b)
		return st.ack, err
	})
}

// Prune removes only an expired prefix, even when the wall clock has moved
// backwards. Streams retain their sequence and cursor floor after the last
// event is removed. Terminal actions retain enough data for replay-by-key.
func (s *Store) Prune() error {
	_, err := transact(s, nil, func(tx *sql.Tx, now time.Time) (bool, error) {
		if err := moveAll(tx, now, "expired", "deadline", "state IN ('queued','preparing') AND deadline<=?", now.UnixNano()); err != nil {
			return false, err
		}
		_, err := tx.Exec(`UPDATE streams SET floor=COALESCE((SELECT min(seq)-1 FROM events e
			WHERE e.client=streams.client AND e.epoch=streams.epoch AND occurred>=?), latest)
			WHERE floor < latest`, now.Add(-replyWindow).UnixNano())
		if err != nil {
			return false, err
		}
		_, err = tx.Exec(`DELETE FROM events WHERE seq<=(SELECT floor FROM streams s
			WHERE s.client=events.client AND s.epoch=events.epoch)`)
		if err != nil {
			return false, err
		}
		_, err = tx.Exec(`UPDATE actions SET request=NULL WHERE request IS NOT NULL
			AND state IN ('sent','failed','cancelled','expired') AND updated<?`, now.Add(-30*24*time.Hour).UnixNano())
		return true, err
	})
	return err
}
