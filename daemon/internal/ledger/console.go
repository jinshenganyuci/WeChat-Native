package ledger

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"

	"mobileprobe/internal/model"
)

// Console views are explicit projections. Never embed model.Action, Work,
// requests, event data, or a binding in a browser response.
type ConsoleStep struct {
	State  string    `json:"state"`
	At     time.Time `json:"at"`
	Reason string    `json:"reason,omitempty"`
}

type ConsoleTask struct {
	ID           string        `json:"id"`
	Client       string        `json:"client"`
	Kind         string        `json:"kind"`
	Target       string        `json:"target"`
	State        string        `json:"state"`
	Reason       string        `json:"reason,omitempty"`
	CreatedAt    time.Time     `json:"created_at"`
	UpdatedAt    time.Time     `json:"updated_at"`
	Deadline     time.Time     `json:"deadline"`
	Confirmed    bool          `json:"confirmed"`
	Permitted    bool          `json:"permitted"`
	CanReconcile bool          `json:"can_reconcile"`
	MediaRef     string        `json:"-"`
	MediaBytes   int64         `json:"media_bytes"`
	Timeline     []ConsoleStep `json:"timeline,omitempty"`
}

type ConsolePage struct {
	Items   []ConsoleTask `json:"items"`
	HasMore bool          `json:"has_more"`
}

type ConsoleClient struct {
	ID             string     `json:"id"`
	Paired         bool       `json:"paired"`
	Latest         int64      `json:"latest"`
	Acked          int64      `json:"acked"`
	LastActivityAt *time.Time `json:"last_activity_at,omitempty"`
}

type ConsoleSummary struct {
	Clients        []ConsoleClient
	PeopleCount    int
	Counts         map[string]int64
	LastActivityAt *time.Time
	LastSentAt     *time.Time
}

func ConsoleMask(b model.Binding, id string) string {
	sum := sha256.Sum256([]byte(b.LedgerID + "\x00" + b.AccountID + "\x00" + id))
	return "•••" + hex.EncodeToString(sum[:4])
}

func consoleReason(reason string) string {
	switch reason {
	case "", "pending_evidence", "native_id_missing", "receipt_timeout", "daemon_restart", "binding_changed",
		"deadline", "dependency_failed", "target_denied", "cancelled_by_client", ReasonPreSubmitFailed,
		"not_a_friend", "room_member_changed", "directory_unavailable":
		return reason
	default:
		return "other"
	}
}

const consoleScope = `epoch=? AND installation=? AND account=? AND client IN ('mac-lab','wechat-native')`

func (s *Store) ConsoleSnapshot(b model.Binding) (ConsoleSummary, error) {
	return transact(s, &b, func(tx *sql.Tx, _ time.Time) (ConsoleSummary, error) {
		var out ConsoleSummary
		out.Counts = map[string]int64{"all": 0, "pending": 0, "unknown": 0, "sent": 0, "failed": 0}
		if err := tx.QueryRow("SELECT COUNT(*) FROM people WHERE epoch=? AND client=?", b.Epoch, model.NativeClient).Scan(&out.PeopleCount); err != nil {
			return out, err
		}
		for _, id := range []string{"mac-lab", model.NativeClient} {
			client := ConsoleClient{ID: id}
			var ts sql.NullInt64
			err := tx.QueryRow(`SELECT latest,ack,(SELECT MAX(occurred) FROM events WHERE epoch=? AND client=?)
				FROM streams WHERE epoch=? AND client=?`, b.Epoch, id, b.Epoch, id).Scan(&client.Latest, &client.Acked, &ts)
			if err != nil && !errors.Is(err, sql.ErrNoRows) {
				return out, err
			}
			if ts.Valid {
				at := time.Unix(0, ts.Int64).UTC()
				client.LastActivityAt = &at
				if out.LastActivityAt == nil || at.After(*out.LastActivityAt) {
					out.LastActivityAt = &at
				}
			}
			out.Clients = append(out.Clients, client)
		}
		rows, err := tx.Query("SELECT state,COUNT(*),MAX(updated) FROM actions WHERE "+consoleScope+" GROUP BY state", b.Epoch, b.InstallationID, b.AccountID)
		if err != nil {
			return out, err
		}
		defer rows.Close()
		for rows.Next() {
			var state string
			var n, updated int64
			if err := rows.Scan(&state, &n, &updated); err != nil {
				return out, err
			}
			switch state {
			case "queued", "preparing", "submitting":
				state = "pending"
			case "expired", "cancelled":
				state = "failed"
			case "sent":
				at := time.Unix(0, updated).UTC()
				out.LastSentAt = &at
			}
			out.Counts[state] += n
			out.Counts["all"] += n
		}
		return out, rows.Err()
	})
}

func (s *Store) ConsoleTasks(b model.Binding, filter string, offset, limit int) (ConsolePage, error) {
	if offset < 0 || offset > 1_000_000 || limit < 1 || limit > 20 {
		return ConsolePage{}, model.ErrInvalid
	}
	where := consoleScope
	switch filter {
	case "all":
	case "pending":
		where += " AND state IN ('queued','preparing','submitting')"
	case "unknown":
		where += " AND state='unknown'"
	case "sent":
		where += " AND state='sent'"
	case "failed":
		where += " AND state IN ('failed','expired','cancelled')"
	default:
		return ConsolePage{}, model.ErrInvalid
	}
	policy := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (ConsolePage, error) {
		page := ConsolePage{Items: []ConsoleTask{}}
		list, err := records(tx, where+" ORDER BY updated DESC,rowid DESC LIMIT ? OFFSET ?", b.Epoch, b.InstallationID, b.AccountID, limit+1, offset)
		if err != nil {
			return page, err
		}
		for i, x := range list {
			if i == limit {
				page.HasMore = true
				break
			}
			task, err := policy.projectTask(tx, now, x)
			if err != nil {
				return page, err
			}
			page.Items = append(page.Items, task)
		}
		return page, nil
	})
}

func (p *DeliveryPolicy) projectTask(tx *sql.Tx, now time.Time, x record) (ConsoleTask, error) {
	a, req := x.Action, x.Request
	out := ConsoleTask{ID: a.ActionID, Client: x.Client, Kind: "unknown", Target: "•••", State: a.State,
		Reason: consoleReason(a.ReasonCode), UpdatedAt: a.UpdatedAt, Confirmed: a.State == "sent" && x.NativeID != "", Permitted: x.Permit != ""}
	var created, deadline int64
	if err := tx.QueryRow("SELECT created,deadline FROM actions WHERE id=?", a.ActionID).Scan(&created, &deadline); err != nil {
		return out, err
	}
	out.CreatedAt, out.Deadline = time.Unix(0, created).UTC(), time.Unix(0, deadline).UTC()
	if req.Binding != a.Binding { // Request already pruned for a terminal task.
		return out, nil
	}
	out.Kind, out.MediaRef = req.Content.Type, req.Content.MediaID
	out.Target = ConsoleMask(a.Binding, req.Target.ID)
	if req.Target == (model.Target{Type: "contact", ID: "filehelper"}) {
		out.Target = "filehelper"
	}
	if a.State == "unknown" && out.Permitted && x.NativeID != "" && !out.CreatedAt.Before(now.Add(-checkWindow)) {
		err := p.checkTarget(tx, x.Client, x.idem, req, now)
		if err != nil && !errors.Is(err, model.ErrForbidden) {
			return out, err
		}
		out.CanReconcile = err == nil
	}
	return out, nil
}

func (s *Store) ConsoleTask(b model.Binding, id string) (ConsoleTask, error) {
	policy := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (ConsoleTask, error) {
		x, err := scan(tx.QueryRow(columns+consoleScope+" AND id=?", b.Epoch, b.InstallationID, b.AccountID, id))
		if err != nil {
			return ConsoleTask{}, err
		}
		out, err := policy.projectTask(tx, now, x)
		if err != nil {
			return out, err
		}
		// Only decode matching action events. Never return message events or
		// invent intermediate transitions when the event log has been pruned.
		rows, err := tx.Query(`SELECT data FROM events WHERE client=? AND epoch=? AND kind='action.changed'
			AND instr(CAST(data AS TEXT),?)>0 ORDER BY seq`, x.Client, b.Epoch, id)
		if err != nil {
			return out, err
		}
		defer rows.Close()
		for rows.Next() {
			var payload []byte
			var a model.Action
			if err := rows.Scan(&payload); err != nil {
				return out, err
			}
			if json.Unmarshal(payload, &a) == nil && a.Binding == b && a.ActionID == id {
				out.Timeline = append(out.Timeline, ConsoleStep{a.State, a.UpdatedAt, consoleReason(a.ReasonCode)})
			}
		}
		return out, rows.Err()
	})
}
