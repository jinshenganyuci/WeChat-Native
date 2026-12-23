package ledger

import (
	"database/sql"
	"encoding/json"
	"errors"
	"strconv"
	"time"

	"mobileprobe/internal/model"
)

// The adapter emits msgSvrId as a canonical positive signed 64-bit integer.
func nativeMessageID(id string) bool {
	n, err := strconv.ParseInt(id, 10, 64)
	return err == nil && n > 0 && strconv.FormatInt(n, 10) == id
}

// InboundMedia returns the authenticated event identity for the local adapter.
// For a quoted attachment it retains the outer quote's identity and supplies
// the referenced message and its media kind for native verification.
// A public event ID is a lookup key, never a bearer token. Call again before
// releasing staged bytes; no database transaction spans native or network I/O.
func (s *Store) InboundMedia(client string, b model.Binding, eventID string) (model.Inbound, error) {
	lease := s.delivery().roomLease()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (model.Inbound, error) {
		return inboundMedia(tx, now, client, b, eventID, lease)
	})
}

type downloadClaim struct {
	message model.Inbound
	start   bool
}

// ClaimDownload atomically authorizes at most one native fetch. A disconnect,
// crash or lost response after commit never restores that permission. Repeated
// reads can still retrieve a file as soon as the native download completes.
func (s *Store) ClaimDownload(client string, b model.Binding, eventID string) (model.Inbound, bool, error) {
	return s.claimFetch(client, b, eventID, false)
}

// ClaimTranscript is independent of the now-retired raw audio download grant.
// A timeout or lost connection never allows another native conversion trigger.
func (s *Store) ClaimTranscript(client string, b model.Binding, eventID string) (model.Inbound, bool, error) {
	return s.claimFetch(client, b, eventID, true)
}

func (s *Store) claimFetch(client string, b model.Binding, eventID string, transcript bool) (model.Inbound, bool, error) {
	lease := s.delivery().roomLease()
	result, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (downloadClaim, error) {
		m, err := inboundMedia(tx, now, client, b, eventID, lease)
		if err != nil {
			return downloadClaim{}, err
		}
		if transcript != (m.Kind == "voice") {
			return downloadClaim{}, model.ErrNotFound
		}
		query := `UPDATE incoming SET download_claimed=1
			WHERE client=? AND epoch=? AND event_id=? AND download_claimed=0`
		if transcript {
			query = `UPDATE incoming SET transcript_claimed=1
				WHERE client=? AND epoch=? AND event_id=? AND transcript_claimed=0`
		} else if m.Kind != "image" && m.Kind != "file" && m.Kind != "video" {
			return downloadClaim{message: m}, nil
		}
		res, err := tx.Exec(query, client, b.Epoch, eventID)
		if err != nil {
			return downloadClaim{}, err
		}
		n, err := res.RowsAffected()
		return downloadClaim{message: m, start: n == 1}, err
	})
	return result.message, result.start, err
}

func inboundMedia(tx *sql.Tx, now time.Time, client string, b model.Binding, eventID, lease string) (model.Inbound, error) {
	m, err := nativeEvent(tx, now, client, b, eventID)
	if err != nil {
		return model.Inbound{}, err
	}
	if m.RoomGrant {
		if ok, err := leaseMatches(tx, client, b.Epoch, lease); err != nil {
			return model.Inbound{}, err
		} else if !ok {
			return model.Inbound{}, model.ErrNotFound
		}
	}
	switch m.Kind {
	case "image", "native_gif", "file", "video", "voice":
		if !m.QuotedMedia {
			return m, nil
		}
	case "quote":
		if kind := quotedMediaKind(m); m.QuotedMedia && kind != "" {
			m.Kind = kind
			return m, nil
		}
	}
	return model.Inbound{}, model.ErrNotFound
}

// A native mention on the outer group quote is required even for the owner.
// The adapter will re-read that exact quote and same-room original before any
// file access. A quoted message ID is never accepted from a remote client.
func quotedMediaKind(m model.Inbound) string {
	if m.Kind != "quote" || m.Conversation.Type != "room" || !m.MentionsSelf || !m.MentionsVerified ||
		m.OwnerBotQuote != "" || !eligible(m) || !nativeMessageID(m.MessageID) ||
		!validQuote(m.Quoted) || !m.Quoted.Available || m.Quoted.MessageID == m.MessageID {
		return ""
	}
	switch m.Quoted.Kind {
	case "image", "native_gif", "file", "video":
		return m.Quoted.Kind
	default:
		return ""
	}
}

// Only authorized inbox imports with a live grant and a trusted native
// locator can be used to authorize work on the sending account's data.
func nativeEvent(tx *sql.Tx, now time.Time, client string, b model.Binding, eventID string) (model.Inbound, error) {
	if client != model.NativeClient {
		return model.Inbound{}, model.ErrForbidden
	}
	if !validID(eventID) {
		return model.Inbound{}, model.ErrInvalid
	}
	var payload []byte
	var localID, occurred int64
	var messageID, sender, room string
	var viaRoom bool
	err := tx.QueryRow(`SELECT e.data,i.local_id,i.message_id,i.sender,e.occurred,COALESCE(rs.room,''),COALESCE(rs.via_room,0)
		FROM events e JOIN incoming i USING(client,epoch,event_id)
		LEFT JOIN room_sources rs ON rs.event_id=i.event_id
		LEFT JOIN room_grants g ON g.client=i.client AND g.epoch=i.epoch AND g.room=rs.room
		LEFT JOIN people p ON p.client=i.client AND p.epoch=i.epoch AND p.person=i.sender
		WHERE e.client=? AND e.epoch=? AND e.event_id=? AND e.kind='message'
		AND e.occurred>? AND e.occurred<=?
		AND ((COALESCE(rs.via_room,0)=0 AND g.room IS NULL AND p.start_after>=0 AND i.local_id>p.start_after)
		OR (rs.via_room=1 AND g.active=1 AND g.start_after>=0 AND i.local_id>g.start_after))`,
		client, b.Epoch, eventID, now.Add(-replyWindow).UnixNano(), now.UnixNano()).
		Scan(&payload, &localID, &messageID, &sender, &occurred, &room, &viaRoom)
	if errors.Is(err, sql.ErrNoRows) {
		return model.Inbound{}, model.ErrNotFound
	}
	if err != nil {
		return model.Inbound{}, err
	}
	var m model.Inbound
	if json.Unmarshal(payload, &m) != nil || m.LocalID != 0 || !eligible(m) ||
		m.RoomGrant != viaRoom || (room != "" || m.Conversation.Type == "room") && room != m.Conversation.ID ||
		m.MessageID != messageID || !nativeMessageID(messageID) || m.SenderID != sender {
		return model.Inbound{}, model.ErrNotFound
	}
	m.LocalID = localID
	m.MediaUntil = time.Unix(0, occurred).UTC().Add(replyWindow)
	return m, nil
}
