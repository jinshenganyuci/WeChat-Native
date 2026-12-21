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

// Check authorization at enqueue, at native dispatch, and before publication
// or receipt commit. No SQLite transaction is held while the native peer works.
func (s *Store) AuthorizeFavorite(client string, b model.Binding, pin, origin, source string) (FavoriteAuthority, error) {
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (FavoriteAuthority, error) {
		return authorizeFavorite(tx, now, client, b, pin, origin, source)
	})
}

type FavoriteClaim struct {
	Authority FavoriteAuthority
	NativeKey string
	ID        string
	Add       bool
}

func favoriteDigest(input model.FavoriteAdd) [32]byte {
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
	digest := favoriteDigest(input)
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (FavoriteClaim, error) {
		auth, err := authorizeFavorite(tx, now, client, b, pin, input.OriginEventID, input.SourceEventID)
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
			// The digest includes the origin and full canonical request. Changing
			// the HTTP key cannot grant a second permit for the same operation.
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
	digest := favoriteDigest(input)
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (model.FavoriteReceipt, error) {
		if _, err := authorizeFavorite(tx, now, client, b, pin, input.OriginEventID, input.SourceEventID); err != nil {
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
