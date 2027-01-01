package ledger

import (
	"crypto/hmac"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"strconv"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

const applicationsSchema = `
CREATE TABLE IF NOT EXISTS friend_decisions (
 epoch INTEGER NOT NULL, origin TEXT NOT NULL, mode TEXT NOT NULL,
 code TEXT NOT NULL, local_id INTEGER NOT NULL, digest BLOB NOT NULL,
 state TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(epoch,origin)
);
CREATE INDEX IF NOT EXISTS friend_decision_lookup ON friend_decisions(epoch,code,local_id);
PRAGMA user_version=8;`

func friendMAC(secret []byte, b model.Binding, q model.FriendRequest) string {
	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(strings.Join([]string{"wn-friend-v1", b.LedgerID, b.InstallationID, b.AccountID,
		strconv.FormatInt(b.Epoch, 10), q.Owner, strconv.FormatInt(q.Stamp, 10), q.Mode, q.Event, q.Code,
		strconv.FormatInt(q.Row, 10), strconv.FormatInt(q.After, 10), q.Remark}, "\n")))
	return hex.EncodeToString(mac.Sum(nil))
}

type FriendPermit struct {
	Replay string
	Target string
}

// Only scan may run without an authenticated incoming owner message. The
// durable claim is made at IPC handoff. A lost receipt never repeats verify.
func (s *Store) FriendPermit(client string, b model.Binding, q model.FriendRequest, claim bool) (FriendPermit, error) {
	p := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (FriendPermit, error) {
		var out FriendPermit
		if !q.Valid() {
			return out, model.ErrInvalid
		}
		key, err := hex.DecodeString(p.KeyHex)
		if client != model.NativeClient || !p.isOwner(b, q.Owner) || err != nil || len(key) != 32 || q.Stamp < now.Unix()-180 || q.Stamp > now.Unix()+180 || !hmac.Equal([]byte(q.Signature), []byte(friendMAC(key, b, q))) {
			return out, model.ErrForbidden
		}
		ok, err := allowed(tx, client, b.Epoch, q.Owner)
		if err != nil || !ok {
			return out, model.ErrForbidden
		}
		if q.Mode == "scan" {
			return out, nil
		}
		msg, err := favoriteAdmin(tx, now, client, b, p.OwnerPin, q.Event)
		if err != nil || msg.SenderID != q.Owner || (msg.Kind != "text" && msg.Kind != "quote") || strings.TrimSpace(msg.Text) == "" {
			return out, model.ErrForbidden
		}
		if !claim {
			return out, nil
		}
		var old []byte
		fixed := q
		fixed.Stamp = 0
		digest := sha256.Sum256([]byte(friendMAC(key, b, fixed)))
		err = tx.QueryRow("SELECT digest,state FROM friend_decisions WHERE epoch=? AND origin=?", b.Epoch, q.Event).Scan(&old, &out.Replay)
		if err == nil {
			if !hmac.Equal(old, digest[:]) {
				return out, model.ErrForbidden
			}
			return out, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return out, err
		}
		var prior string
		err = tx.QueryRow("SELECT state,target FROM friend_decisions WHERE epoch=? AND code=? AND local_id=? AND mode='approve' AND state NOT IN ('rejected','stale','unavailable') ORDER BY rowid DESC LIMIT 1", b.Epoch, q.Code, q.Row).Scan(&prior, &out.Target)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return out, err
		}
		if q.Mode == "remark" {
			if (prior != "accepted" && prior != "remarked") || !model.ValidPerson(out.Target) {
				return out, model.ErrForbidden
			}
		} else if prior != "" {
			out.Replay = prior
			if prior == "remarked" {
				out.Replay = "accepted"
			}
			return out, nil
		}
		_, err = tx.Exec("INSERT INTO friend_decisions(epoch,origin,mode,code,local_id,digest,state) VALUES(?,?,?,?,?,?,'unknown')", b.Epoch, q.Event, q.Mode, q.Code, q.Row, digest[:])
		return out, err
	})
}

func (s *Store) FinishFriend(b model.Binding, q model.FriendRequest, state, target string) error {
	_, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (bool, error) {
		if target != "" && (!model.ValidPerson(target) || state != "accepted" && state != "remarked") {
			return false, model.ErrInvalid
		}
		_, err := tx.Exec("UPDATE friend_decisions SET state=?,target=? WHERE epoch=? AND origin=? AND state='unknown'", state, target, b.Epoch, q.Event)
		return true, err
	})
	return err
}
