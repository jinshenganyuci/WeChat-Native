package ledger

import (
	"bytes"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

const maxQueued = 100

var (
	keyPattern    = regexp.MustCompile("^[a-zA-Z0-9._~-]{1,128}$")
	digestPattern = regexp.MustCompile("^[0-9a-f]{64}$")
)

func normalize(r model.ActionRequest) (model.ActionRequest, error) {
	if r.Action != "send" {
		return r, model.ErrUnsupported
	}
	if r.ReplyToEventID != "" && !validID(r.ReplyToEventID) {
		return r, model.ErrInvalid
	}
	if r.OfflinePolicy == "" {
		r.OfflinePolicy = "reject"
	}
	if r.OfflinePolicy != "reject" && r.OfflinePolicy != "queue_until_deadline" {
		return r, model.ErrInvalid
	}
	if r.DependsOnActionID != "" && !validID(r.DependsOnActionID) {
		return r, model.ErrInvalid
	}
	r.Deadline = r.Deadline.UTC()
	if r.Deadline.IsZero() || !time.Unix(0, r.Deadline.UnixNano()).Equal(r.Deadline) {
		return r, model.ErrInvalid
	}
	c := r.Content
	switch c.Type {
	case "text", "quote":
		if c.Type == "quote" && r.ReplyToEventID == "" {
			return r, model.ErrInvalid
		}
		if strings.TrimSpace(c.Text) == "" || !utf8.ValidString(c.Text) || utf8.RuneCountInString(c.Text) > 8000 ||
			c.MediaID != "" || c.SHA256 != "" || c.MemberID != "" || c.MemberIDs != nil {
			return r, model.ErrInvalid
		}
	case "mention":
		if r.OfflinePolicy != "reject" || !model.ValidRoomMention(r.Target, c) {
			return r, model.ErrInvalid
		}
	case "image", "native_gif", "file", "video":
		if c.Text != "" || c.MemberID != "" || c.MemberIDs != nil || !validID(c.MediaID) || !digestPattern.MatchString(c.SHA256) {
			return r, model.ErrInvalid
		}
	default:
		return r, model.ErrUnsupported
	}
	return r, nil
}

type accepted struct {
	action model.Action
	replay bool
}

func (s *Store) Submit(client, key string, r model.ActionRequest) (model.Action, bool, error) {
	return s.SubmitReady(client, key, r, true)
}

// SubmitReady allows the caller to reject a fresh request while offline without
// rejecting a same-key retry of an already committed action. Authentication,
// target grants and media ownership are checked by the service at the boundary.
func (s *Store) SubmitReady(client, key string, r model.ActionRequest, ready bool) (model.Action, bool, error) {
	if !validID(client) || !keyPattern.MatchString(key) {
		return model.Action{}, false, model.ErrInvalid
	}
	r, err := normalize(r)
	if err != nil {
		return model.Action{}, false, err
	}
	payload, err := json.Marshal(r)
	if err != nil {
		return model.Action{}, false, model.ErrInvalid
	}
	digest := sha256.Sum256(payload)
	b := r.Binding
	policy := s.delivery()
	result, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (accepted, error) {
		prior, err := lookupKey(tx, client, b, key)
		if err == nil {
			if prior.Action.Binding != b || !bytes.Equal(prior.digest, digest[:]) {
				return accepted{}, model.ErrConflict
			}
			return accepted{prior.Action, true}, nil
		}
		if !errors.Is(err, model.ErrNotFound) {
			return accepted{}, err
		}
		if err := policy.checkTarget(tx, client, key, r, now); err != nil {
			return accepted{}, err
		}
		if !now.Before(r.Deadline) {
			return accepted{}, model.ErrExpired
		}
		if !ready && r.OfflinePolicy != "queue_until_deadline" {
			return accepted{}, model.ErrOffline
		}
		if r.DependsOnActionID != "" {
			if _, err := owned(tx, client, b, r.DependsOnActionID); err != nil {
				return accepted{}, err
			}
		}
		var n int
		if err := tx.QueryRow(`SELECT count(*) FROM actions WHERE epoch=? AND
			state IN ('queued','preparing','submitting') AND deadline>?`, b.Epoch, now.UnixNano()).Scan(&n); err != nil {
			return accepted{}, err
		}
		if n >= maxQueued {
			return accepted{}, model.ErrFull
		}
		id, err := randomID()
		if err != nil {
			return accepted{}, err
		}
		a := model.Action{Binding: b, ActionID: id, State: "queued", UpdatedAt: now}
		_, err = tx.Exec(`INSERT INTO actions(id,client,installation,account,epoch,idem,digest,request,
			dependency,deadline,state,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			id, client, b.InstallationID, b.AccountID, b.Epoch, key, digest[:], payload,
			r.DependsOnActionID, r.Deadline.UnixNano(), a.State, now.UnixNano(), now.UnixNano())
		if err != nil {
			return accepted{}, err
		}
		return accepted{a, false}, emitAction(tx, client, a)
	})
	return result.action, result.replay, err
}

type record struct {
	model.Work
	digest []byte
	idem   string
}

const columns = `SELECT id,client,(SELECT ledger FROM identity),installation,account,epoch,
	state,reason,updated,permit,native,digest,request,idem FROM actions WHERE `

func scan(row interface{ Scan(...any) error }) (record, error) {
	var x record
	var updated int64
	var payload []byte
	a := &x.Action
	b := &a.Binding
	err := row.Scan(&a.ActionID, &x.Client, &b.LedgerID, &b.InstallationID, &b.AccountID, &b.Epoch,
		&a.State, &a.ReasonCode, &updated, &x.Permit, &x.NativeID, &x.digest, &payload, &x.idem)
	if errors.Is(err, sql.ErrNoRows) {
		return x, model.ErrNotFound
	}
	if err != nil {
		return x, err
	}
	a.UpdatedAt = time.Unix(0, updated).UTC()
	// Terminal rows keep their identity and outcome after request cleanup.
	if payload != nil {
		d := sha256.Sum256(payload)
		if !bytes.Equal(d[:], x.digest) || json.Unmarshal(payload, &x.Request) != nil || x.Request.Binding != *b {
			return record{}, errors.New("ledger request integrity check failed")
		}
	}
	return x, nil
}

func lookupKey(tx *sql.Tx, client string, b model.Binding, key string) (record, error) {
	return scan(tx.QueryRow(columns+"client=? AND installation=? AND account=? AND idem=?",
		client, b.InstallationID, b.AccountID, key))
}

func owned(tx *sql.Tx, client string, b model.Binding, id string) (record, error) {
	return scan(tx.QueryRow(columns+"id=? AND client=? AND epoch=?", id, client, b.Epoch))
}

func (s *Store) Get(client string, b model.Binding, id string) (model.Action, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (model.Action, error) {
		x, err := owned(tx, client, b, id)
		return x.Action, err
	})
}

func (s *Store) ByKey(client string, b model.Binding, key string) (model.Action, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (model.Action, error) {
		x, err := lookupKey(tx, client, b, key)
		if err == nil && x.Action.Binding != b {
			return model.Action{}, model.ErrBinding
		}
		return x.Action, err
	})
}

func (s *Store) Cancel(client string, b model.Binding, id string) (model.Action, error) {
	return s.cancel(client, b, id, "cancelled_by_client")
}

// Decline records a fixed directory result before the native send permit.
// It is available only to the local worker, never to an HTTP cancel request.
func (s *Store) Decline(client string, b model.Binding, id, reason string) (model.Action, error) {
	switch reason {
	case "": // Older workers reported only that their directory check failed.
		reason = "directory_unavailable"
	case "room_member_changed", "not_a_friend", "directory_unavailable":
	default:
		return model.Action{}, model.ErrConflict
	}
	return s.cancel(client, b, id, reason)
}

func (s *Store) cancel(client string, b model.Binding, id, reason string) (model.Action, error) {
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (model.Action, error) {
		x, err := owned(tx, client, b, id)
		if err == nil && (x.Action.State == "queued" || x.Action.State == "preparing") {
			if reason != "cancelled_by_client" && (x.Action.State != "preparing" || x.Permit != "" ||
				(reason == "room_member_changed" && x.Request.Content.Type != "mention") ||
				(reason == "not_a_friend" && x.Request.Target.Type != "contact")) {
				return model.Action{}, model.ErrConflict
			}
			err = x.move(tx, now, "cancelled", reason)
		}
		return x.Action, err
	})
}

// Only this function may change an existing action's state. An event captures
// the new state, not a join onto the mutable current row during replay.
func (x *record) move(tx *sql.Tx, now time.Time, state, reason string) error {
	var checkAt int64
	if state == "unknown" {
		checkAt = now.Add(firstCheck).UnixNano()
	}
	res, err := tx.Exec(`UPDATE actions SET state=?,reason=?,updated=?,permit=?,native=?,check_at=?
		WHERE id=? AND state=? AND epoch=?`, state, reason, now.UnixNano(), x.Permit, x.NativeID,
		checkAt, x.Action.ActionID, x.Action.State, x.Action.Binding.Epoch)
	if err != nil {
		return err
	}
	if n, err := res.RowsAffected(); err != nil || n != 1 {
		return model.ErrConflict
	}
	x.Action.State, x.Action.ReasonCode, x.Action.UpdatedAt = state, reason, now
	return emitAction(tx, x.Client, x.Action)
}
