package ledger

import (
	"crypto/subtle"
	"database/sql"
	"errors"
	"time"

	"mobileprobe/internal/model"
)

const (
	permitTimeout = 20 * time.Second
	firstCheck    = 5 * time.Second
	retryCheck    = 30 * time.Second
	checkWindow   = 7 * 24 * time.Hour
)

// Close the cursor before updating rows. SQLite does not define the visibility
// of changes made to a table that is still being scanned on the same connection.
func records(tx *sql.Tx, where string, args ...any) ([]record, error) {
	rows, err := tx.Query(columns+where, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var list []record
	for rows.Next() {
		x, err := scan(rows)
		if err != nil {
			return nil, err
		}
		list = append(list, x)
	}
	return list, rows.Err()
}

func moveAll(tx *sql.Tx, now time.Time, state, reason, where string, args ...any) error {
	list, err := records(tx, where, args...)
	if err != nil {
		return err
	}
	for _, x := range list {
		if err := x.move(tx, now, state, reason); err != nil {
			return err
		}
	}
	return nil
}

func markInterrupted(tx *sql.Tx, now time.Time, reason string) error {
	return moveAll(tx, now, "unknown", reason, "state='submitting'")
}

// Prepare can be repeated after a crash. It never exposes a sending permit.
// Waiting dependencies do not block independent work on the same account.
func (s *Store) Prepare(b model.Binding) (model.Work, error) {
	return s.PrepareCompatible(b, true, false)
}

// A hook can be downgraded while a newer action is queued. Leave that
// action unpermitted and continue serving unrelated supported requests.
func (s *Store) PrepareCompatible(b model.Binding, phase2, roomMention bool) (model.Work, error) {
	policy := s.delivery()
	work, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (model.Work, error) {
		if err := moveAll(tx, now, "expired", "deadline", `epoch=? AND state IN ('queued','preparing')
			AND deadline<=?`, b.Epoch, now.UnixNano()); err != nil {
			return model.Work{}, err
		}
		if err := moveAll(tx, now, "failed", "dependency_failed", `epoch=? AND state='queued'
			AND dependency IN (SELECT id FROM actions WHERE epoch=? AND state IN ('failed','expired','cancelled'))`,
			b.Epoch, b.Epoch); err != nil {
			return model.Work{}, err
		}
		skipped := 0
		for {
			x, err := scan(tx.QueryRow(columns+`epoch=? AND state IN ('queued','preparing')
			AND (dependency='' OR EXISTS (SELECT 1 FROM actions d WHERE d.id=actions.dependency
			AND d.client=actions.client AND d.epoch=actions.epoch AND d.state='sent'))
			ORDER BY state='preparing' DESC, rowid LIMIT 1 OFFSET ?`, b.Epoch, skipped))
			if errors.Is(err, model.ErrNotFound) {
				// Keep any expiry events committed even when there is no work.
				return model.Work{}, nil
			}
			if err != nil {
				return model.Work{}, err
			}
			if x.Request.Content.Type == "voice" {
				if err := x.move(tx, now, "cancelled", "unsupported_capability"); err != nil {
					return model.Work{}, err
				}
				continue
			}
			kind := x.Request.Content.Type
			if (!phase2 && model.RequiresPhase2(kind)) || ((!phase2 || !roomMention) && kind == "mention") {
				skipped++
				continue
			}
			x.QuoteMessageID, err = policy.authorizeTarget(tx, x.Client, x.idem, x.Request, now)
			if errors.Is(err, model.ErrForbidden) {
				if err := x.move(tx, now, "cancelled", "target_denied"); err != nil {
					return model.Work{}, err
				}
				continue
			} else if err != nil {
				return model.Work{}, err
			}
			if x.Action.State == "queued" {
				err = x.move(tx, now, "preparing", "")
			}
			return x.Work, err
		}
	})
	if err == nil && work.Action.ActionID == "" {
		return model.Work{}, model.ErrNotFound
	}
	return work, err
}

// Permit is the only authority to submit. Even if the caller never sees the
// return value, subsequent calls cannot grant another permit for this action.
func (s *Store) Permit(b model.Binding, id string) (model.Work, error) {
	policy := s.delivery()
	work, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (model.Work, error) {
		x, err := scan(tx.QueryRow(columns+"id=? AND epoch=?", id, b.Epoch))
		if err != nil {
			return model.Work{}, err
		}
		if x.Action.State != "preparing" {
			return model.Work{}, model.ErrConflict
		}
		if !now.Before(x.Request.Deadline) {
			return model.Work{}, x.move(tx, now, "expired", "deadline")
		}
		if _, err := normalize(x.Request); err != nil {
			return model.Work{}, err
		}
		x.QuoteMessageID, err = policy.authorizeTarget(tx, x.Client, x.idem, x.Request, now)
		if errors.Is(err, model.ErrForbidden) {
			// The reply window can close even after successful preparation.
			if err := x.move(tx, now, "cancelled", "target_denied"); err != nil {
				return model.Work{}, err
			}
			return model.Work{Action: x.Action}, nil
		} else if err != nil {
			return model.Work{}, err
		}
		if dep := x.Request.DependsOnActionID; dep != "" {
			parent, err := owned(tx, x.Client, b, dep)
			if err != nil {
				return model.Work{}, err
			}
			if parent.Action.State != "sent" {
				return model.Work{}, model.ErrConflict
			}
		}
		x.Permit, err = randomID()
		if err != nil {
			return model.Work{}, err
		}
		err = x.move(tx, now, "submitting", "")
		return x.Work, err
	})
	if err == nil && work.Permit == "" {
		if work.Action.State == "cancelled" {
			return model.Work{}, model.ErrForbidden
		}
		return model.Work{}, model.ErrExpired
	}
	return work, err
}

// ReasonPreSubmitFailed proves the adapter closed its local submission gate
// before invoking WeChat. A missing native ID alone proves nothing.
const ReasonPreSubmitFailed = "pre_submit_failed"

// Report is called only by the authenticated execution adapter. The adapter
// verifies session, target, direction, content and native completion evidence.
// Here the original permit and native record ID must also match. A native ID
// may arrive *after* the permit times out, but may never change once recorded.
func (s *Store) Report(r model.Report) (model.Action, error) {
	if r.Permit == "" || (r.NativeID != "" && !validID(r.NativeID)) ||
		(r.ReasonCode != "" && !keyPattern.MatchString(r.ReasonCode)) {
		return model.Action{}, model.ErrInvalid
	}
	preSubmitFailed := r.ReasonCode == ReasonPreSubmitFailed
	if preSubmitFailed && (r.State != "failed" || r.NativeID != "") {
		return model.Action{}, model.ErrInvalid
	}
	switch r.State {
	case "submitting", "sent", "failed":
		if r.NativeID == "" && !preSubmitFailed {
			return model.Action{}, model.ErrInvalid
		}
	case "unknown":
	default:
		return model.Action{}, model.ErrInvalid
	}
	return transact(s, &r.Binding, func(tx *sql.Tx, now time.Time) (model.Action, error) {
		x, err := scan(tx.QueryRow(columns+"id=? AND epoch=?", r.ActionID, r.Binding.Epoch))
		if err != nil {
			return model.Action{}, err
		}
		if subtle.ConstantTimeCompare([]byte(x.Permit), []byte(r.Permit)) != 1 ||
			(x.NativeID != "" && (preSubmitFailed || (r.NativeID != "" && x.NativeID != r.NativeID))) {
			return model.Action{}, model.ErrConflict
		}
		old := x.Action.State
		if old == "sent" || old == "failed" {
			if old == r.State && r.NativeID == x.NativeID {
				return x.Action, nil
			}
			return model.Action{}, model.ErrConflict
		}
		if old != "submitting" && old != "unknown" {
			return model.Action{}, model.ErrConflict
		}
		newID := x.NativeID == "" && r.NativeID != ""
		if newID {
			var used bool
			err := tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM actions WHERE installation=? AND account=? AND native=?)`,
				r.Binding.InstallationID, r.Binding.AccountID, r.NativeID).Scan(&used)
			if err != nil {
				return model.Action{}, err
			}
			if used {
				return model.Action{}, model.ErrConflict
			}
			x.NativeID = r.NativeID
		}
		if old == r.State || r.State == "submitting" {
			// Just attach the native ID. A late stage notification cannot put
			// an unknown task back into the active submission state.
			if newID {
				_, err = tx.Exec("UPDATE actions SET native=? WHERE id=?", x.NativeID, r.ActionID)
			}
			return x.Action, err
		}
		err = x.move(tx, now, r.State, r.ReasonCode)
		return x.Action, err
	})
}

// Correlate a previously permitted quote without consulting message bodies
// or re-authorizing a send. Revocation erases bodies and reply authority, but
// keeps the deduplication index. Once pruned, an unresolved quote stays unknown.
func reconcileSource(tx *sql.Tx, x *record) error {
	if x.Request.Content.Type == "voice" {
		// A legacy permitted send remains ambiguous. Do not issue new work
		// for a capability the adapter has retired.
		return model.ErrNotFound
	}
	if x.Request.Content.Type != "quote" {
		return nil
	}
	err := tx.QueryRow(`SELECT message_id FROM incoming WHERE client=? AND epoch=? AND event_id=?`,
		x.Client, x.Action.Binding.Epoch, x.Request.ReplyToEventID).Scan(&x.QuoteMessageID)
	if errors.Is(err, sql.ErrNoRows) || (err == nil && !nativeMessageID(x.QuoteMessageID)) {
		return model.ErrNotFound
	}
	return err
}

// LookupReconcile only returns a known native record to inspect. The returned
// permit is correlation proof for Report, never a new dispatch authorization.
func (s *Store) LookupReconcile(client string, b model.Binding, id string) (model.Work, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (model.Work, error) {
		x, err := owned(tx, client, b, id)
		if err == nil && (x.Action.State != "unknown" || x.NativeID == "") {
			err = model.ErrNotFound
		}
		if err == nil {
			err = reconcileSource(tx, &x)
		}
		return x.Work, err
	})
}

// PendingReconcile performs the timeout sweep and reserves the next read-only
// check. Crashing after the reservation merely delays that read. Unknown tasks
// without native evidence or outside the time window stay unknown indefinitely.
func (s *Store) PendingReconcile(b model.Binding, limit int) ([]model.Work, error) {
	if limit < 1 || limit > 200 {
		return nil, model.ErrInvalid
	}
	return transact(s, &b, func(tx *sql.Tx, now time.Time) ([]model.Work, error) {
		if err := moveAll(tx, now, "unknown", "receipt_timeout", `epoch=? AND state='submitting'
			AND updated<=?`, b.Epoch, now.Add(-permitTimeout).UnixNano()); err != nil {
			return nil, err
		}
		list, err := records(tx, `epoch=? AND state='unknown' AND native<>'' AND check_at<=?
			AND created>=? ORDER BY check_at,rowid LIMIT ?`, b.Epoch, now.UnixNano(), now.Add(-checkWindow).UnixNano(), limit)
		if err != nil {
			return nil, err
		}
		out := make([]model.Work, 0, len(list))
		for _, x := range list {
			if _, err := tx.Exec("UPDATE actions SET check_at=? WHERE id=?", now.Add(retryCheck).UnixNano(), x.Action.ActionID); err != nil {
				return nil, err
			}
			if err := reconcileSource(tx, &x); errors.Is(err, model.ErrNotFound) {
				continue
			} else if err != nil {
				return nil, err
			}
			out = append(out, x.Work)
		}
		return out, nil
	})
}

// Sweep does not require a live hook. A deadline can only expire a task that
// has not been permitted. After permission, timeouts are always ambiguous.
func (s *Store) Sweep() error {
	_, err := transact(s, nil, func(tx *sql.Tx, now time.Time) (bool, error) {
		if err := moveAll(tx, now, "expired", "deadline", "state IN ('queued','preparing') AND deadline<=?", now.UnixNano()); err != nil {
			return false, err
		}
		return true, moveAll(tx, now, "unknown", "receipt_timeout", "state='submitting' AND updated<=?", now.Add(-permitTimeout).UnixNano())
	})
	return err
}
