package ledger

import (
	"crypto/hmac"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

// FavoriteOwner binds an administrator's native sender ID to one ledger,
// installation, account and login epoch. It is calculated from the sender on
// an already authenticated event, never from a request's identity claim.
func FavoriteOwner(b model.Binding, sender string) string {
	pin := sha256.Sum256([]byte(strings.Join([]string{
		b.LedgerID, b.InstallationID, b.AccountID, strconv.FormatInt(b.Epoch, 10), sender,
	}, "\n")))
	return hex.EncodeToString(pin[:])
}

func favoriteAdmin(tx *sql.Tx, now time.Time, client string, b model.Binding, pin, eventID string) (model.Inbound, error) {
	if client != model.NativeClient || len(pin) != 64 {
		return model.Inbound{}, model.ErrForbidden
	}
	m, err := nativeEvent(tx, now, client, b, eventID)
	if errors.Is(err, model.ErrNotFound) || errors.Is(err, model.ErrInvalid) {
		return model.Inbound{}, model.ErrForbidden
	}
	if err != nil {
		return model.Inbound{}, err
	}
	if m.Conversation.Type != "contact" || m.Conversation.ID != m.SenderID ||
		!hmac.Equal([]byte(pin), []byte(FavoriteOwner(b, m.SenderID))) {
		return model.Inbound{}, model.ErrForbidden
	}
	return m, nil
}

type FavoriteAuthority struct {
	Admin  string
	Source model.Inbound
}

func authorizeFavorite(tx *sql.Tx, now time.Time, client string, b model.Binding, pin, origin, source string) (FavoriteAuthority, error) {
	m, err := favoriteAdmin(tx, now, client, b, pin, origin)
	if err != nil {
		return FavoriteAuthority{}, err
	}
	auth := FavoriteAuthority{Admin: m.SenderID}
	if source != "" {
		if source != origin {
			m, err = favoriteAdmin(tx, now, client, b, pin, source)
			if err != nil {
				return FavoriteAuthority{}, err
			}
		}
		if m.SenderID != auth.Admin {
			return FavoriteAuthority{}, model.ErrForbidden
		}
		auth.Source = m
	}
	return auth, nil
}

// Legacy unsigned calls must still come from a native administrator DM.
func (s *Store) AuthorizeFavorite(client string, b model.Binding, pin, origin, source string) (FavoriteAuthority, error) {
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (FavoriteAuthority, error) {
		return authorizeFavorite(tx, now, client, b, pin, origin, source)
	})
}

// The paired service signs the verified owner's action. No UI or agent
// identifiers are accepted from the model. All fields except the memo are
// single-line and validated before use. Missing text hashes the empty string.
func favoriteMAC(secret []byte, b model.Binding, key string, q model.FavoriteQuery, a model.FavoriteAdd) string {
	proof, origin, kind, op := q.FavoriteProof, q.OriginEventID, q.Kind, "query"
	if key != "" {
		proof, origin, kind, op = a.FavoriteProof, a.OriginEventID, a.Kind, "add"
	}
	body := sha256.Sum256([]byte(a.Text))
	fields := []string{
		"wn-favorites-v2", b.LedgerID, b.InstallationID, b.AccountID, strconv.FormatInt(b.Epoch, 10),
		proof.OwnerID, strconv.FormatInt(proof.Timestamp, 10), op, key, origin, a.SourceEventID, kind,
		q.Q, strconv.Itoa(q.Limit), q.Cursor, q.ID, hex.EncodeToString(body[:]), a.URL, a.Title,
	}
	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(strings.Join(fields, "\n")))
	return hex.EncodeToString(mac.Sum(nil))
}

func (p *DeliveryPolicy) favoriteAuthority(tx *sql.Tx, now time.Time, client string, b model.Binding, pin, key string,
	q model.FavoriteQuery, a model.FavoriteAdd) (FavoriteAuthority, error) {
	proof, origin := q.FavoriteProof, q.OriginEventID
	if key != "" {
		proof, origin = a.FavoriteProof, a.OriginEventID
	}
	if proof == (model.FavoriteProof{}) {
		return authorizeFavorite(tx, now, client, b, pin, origin, a.SourceEventID)
	}
	if client != model.NativeClient || !digestPattern.MatchString(p.KeyHex) || pin != p.OwnerPin ||
		!p.isOwner(b, proof.OwnerID) || proof.Timestamp < now.Unix()-300 || proof.Timestamp > now.Unix()+300 {
		return FavoriteAuthority{}, model.ErrForbidden
	}
	secret, err := hex.DecodeString(p.KeyHex)
	if err != nil || !hmac.Equal([]byte(proof.Signature), []byte(favoriteMAC(secret, b, key, q, a))) {
		return FavoriteAuthority{}, model.ErrForbidden
	}
	ok, err := allowed(tx, client, b.Epoch, proof.OwnerID)
	if err != nil {
		return FavoriteAuthority{}, err
	}
	if !ok {
		return FavoriteAuthority{}, model.ErrForbidden
	}
	// A group member's event must not acquire the owner's authority. Resolve
	// both message IDs from the phone ledger, never from a quoted preview.
	auth := FavoriteAuthority{Admin: proof.OwnerID}
	var chat model.Target
	for index, event := range []string{origin, a.SourceEventID} {
		if event == "" {
			continue
		}
		m, err := nativeEvent(tx, now, client, b, event)
		if errors.Is(err, model.ErrNotFound) || errors.Is(err, model.ErrInvalid) {
			return FavoriteAuthority{}, model.ErrForbidden
		}
		if err != nil {
			return FavoriteAuthority{}, err
		}
		if m.RoomGrant || m.SenderID != proof.OwnerID || (chat.ID != "" && m.Conversation != chat) {
			return FavoriteAuthority{}, model.ErrForbidden
		}
		chat = m.Conversation
		if index == 1 {
			auth.Source = m
		}
	}
	return auth, nil
}

// Recheck the full signed operation at each boundary, including after native
// execution. Read deployment state before taking the SQLite transaction.
func (s *Store) AuthorizeFavoriteRequest(client string, b model.Binding, pin, key string,
	q model.FavoriteQuery, a model.FavoriteAdd) (FavoriteAuthority, error) {
	if key == "" {
		if !q.Valid() || a != (model.FavoriteAdd{}) {
			return FavoriteAuthority{}, model.ErrInvalid
		}
	} else if !model.FavoriteKey(key) || !a.Valid() || q != (model.FavoriteQuery{}) {
		return FavoriteAuthority{}, model.ErrInvalid
	}
	policy := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (FavoriteAuthority, error) {
		return policy.favoriteAuthority(tx, now, client, b, pin, key, q, a)
	})
}

type FavoriteClaim struct {
	Authority FavoriteAuthority
	NativeKey string
	ID        string
	Add       bool
}

func favoriteDigest(key string, input model.FavoriteAdd) [32]byte {
	if input.OwnerID != "" {
		// Re-signing after a timeout must recover the same claim. Different
		// signed keys represent intentional, independent owner operations.
		input.Timestamp, input.Signature = 0, ""
		data, _ := json.Marshal([]any{"wn-favorites-v2", key, input})
		return sha256.Sum256(data)
	}
	// Preserve the exact digest of old private-event claims across upgrades.
	data, _ := json.Marshal(input)
	return sha256.Sum256(data)
}

func nativeFavoriteKey(client string, b model.Binding, key string) string {
	data, _ := json.Marshal([]any{client, b, key})
	scoped := sha256.Sum256(data)
	return hex.EncodeToString(scoped[:])
}

func favoriteLedgerKey(key string) string {
	hash := sha256.Sum256([]byte(key))
	return hex.EncodeToString(hash[:])
}

type favoriteRecord struct {
	Epoch     int64
	Digest    []byte
	ID, State string
}

func lookupFavorite(tx *sql.Tx, client string, b model.Binding, key string) (favoriteRecord, error) {
	var r favoriteRecord
	err := tx.QueryRow(`SELECT epoch,digest,native_id,state FROM favorite_claims
		WHERE client=? AND installation=? AND account=? AND idem=?`,
		client, b.InstallationID, b.AccountID, favoriteLedgerKey(key)).Scan(&r.Epoch, &r.Digest, &r.ID, &r.State)
	return r, err
}

func (r favoriteRecord) matches(b model.Binding, digest [32]byte) bool {
	return r.Epoch == b.Epoch && hmac.Equal(r.Digest, digest[:])
}

// Commit before returning an add permit. Once inserted, a claim can only
// cause a native check, including after process death or transport loss.
func (s *Store) ClaimFavorite(client string, b model.Binding, pin, key string, input model.FavoriteAdd) (FavoriteClaim, error) {
	if !input.Valid() || !model.FavoriteKey(key) {
		return FavoriteClaim{}, model.ErrInvalid
	}
	digest := favoriteDigest(key, input)
	policy := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (FavoriteClaim, error) {
		auth, err := policy.favoriteAuthority(tx, now, client, b, pin, key, model.FavoriteQuery{}, input)
		if err != nil {
			return FavoriteClaim{}, err
		}
		claim := FavoriteClaim{Authority: auth, NativeKey: nativeFavoriteKey(client, b, key)}
		existing, err := lookupFavorite(tx, client, b, key)
		switch {
		case err == nil:
			if !existing.matches(b, digest) {
				return FavoriteClaim{}, model.ErrConflict
			}
			claim.ID = existing.ID
		case errors.Is(err, sql.ErrNoRows):
			// Older clients have no signature to attest to a separate operation,
			// so their digest still coalesces equal writes across different keys.
			result, err := tx.Exec(`INSERT INTO favorite_claims(client,installation,account,idem,epoch,digest)
				SELECT ?1,?2,?3,?4,?5,?6 WHERE NOT EXISTS (
					SELECT 1 FROM favorite_claims WHERE client=?1 AND installation=?2
					AND account=?3 AND epoch=?5 AND digest=?6
				)`, client, b.InstallationID, b.AccountID, favoriteLedgerKey(key), b.Epoch, digest[:])
			if err != nil {
				return FavoriteClaim{}, err
			}
			count, err := result.RowsAffected()
			if err != nil {
				return FavoriteClaim{}, err
			}
			if count != 1 {
				return FavoriteClaim{}, model.ErrConflict
			}
			claim.Add = true
		default:
			return FavoriteClaim{}, err
		}
		return claim, nil
	})
}

// A later report can confirm synchronization for the same ID. A contradictory
// ID or a report from a revoked origin must never be released to the caller.
func (s *Store) RecordFavorite(client string, b model.Binding, pin, key string, input model.FavoriteAdd, receipt model.FavoriteReceipt) (model.FavoriteReceipt, error) {
	if !input.Valid() || !model.FavoriteKey(key) || !receipt.Valid() || receipt.Binding != b {
		return model.FavoriteReceipt{}, model.ErrInvalid
	}
	digest := favoriteDigest(key, input)
	policy := s.delivery()
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (model.FavoriteReceipt, error) {
		if _, err := policy.favoriteAuthority(tx, now, client, b, pin, key, model.FavoriteQuery{}, input); err != nil {
			return model.FavoriteReceipt{}, err
		}
		existing, err := lookupFavorite(tx, client, b, key)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return model.FavoriteReceipt{}, err
		}
		if !existing.matches(b, digest) || (existing.ID != "" && receipt.ID != "" && receipt.ID != existing.ID) {
			return model.FavoriteReceipt{}, model.ErrConflict
		}
		if receipt.ID == "" {
			return receipt, nil
		}
		if existing.State == "synced" && receipt.State == "local" {
			receipt.State = "synced"
		}
		_, err = tx.Exec(`UPDATE favorite_claims SET state=?,native_id=?
			WHERE client=? AND installation=? AND account=? AND idem=?`,
			receipt.State, receipt.ID, client, b.InstallationID, b.AccountID, favoriteLedgerKey(key))
		return receipt, err
	})
}
