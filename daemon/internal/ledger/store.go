// Package ledger owns the phone's durable action state. No network call,
// native operation or callback may run inside a database transaction.
package ledger

import (
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/mattn/go-sqlite3"
	"mobileprobe/internal/model"
)

var _ model.Ledger = (*Store)(nil)

type Store struct {
	db             *sql.DB
	lock           *os.File
	now            func() time.Time
	deliveryMu     sync.RWMutex
	deliveryPolicy func() DeliveryPolicy
}

// Open expects a path inside the service's private directory. flock is distinct
// from SQLite's POSIX byte range locks on Linux/Android. Prevent another daemon
// from interpreting our in-flight permits as a crash on startup.
func Open(path string) (*Store, error) {
	if path == "" || path == ":memory:" {
		return nil, model.ErrInvalid
	}
	path, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	stat, err := f.Stat()
	if err != nil || !stat.Mode().IsRegular() || stat.Mode().Perm() != 0600 ||
		stat.Sys().(*syscall.Stat_t).Uid != uint32(os.Geteuid()) || stat.Sys().(*syscall.Stat_t).Nlink != 1 {
		f.Close()
		return nil, errors.New("ledger requires a private regular file")
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, err
	}
	u := url.URL{Scheme: "file", Path: path}
	u.RawQuery = "_journal_mode=WAL&_synchronous=FULL&_foreign_keys=on&_txlock=immediate&_busy_timeout=3000"
	db, err := sql.Open("sqlite3", u.String())
	if err != nil {
		f.Close()
		return nil, err
	}
	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)
	s := &Store{db: db, lock: f, now: time.Now}
	if err = s.initialize(); err != nil {
		s.Close()
		return nil, err
	}
	return s, nil
}

func (s *Store) Close() error {
	return errors.Join(s.db.Close(), s.lock.Close())
}

func randomID() (string, error) {
	var id [24]byte
	if _, err := rand.Read(id[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(id[:]), nil
}

func validID(id string) bool {
	return id != "" && len(id) <= 256 && utf8.ValidString(id) &&
		strings.IndexFunc(id, func(r rune) bool { return r <= ' ' || r == 127 }) < 0
}

// Never return a result (especially a permit) if COMMIT failed.
func transact[T any](s *Store, want *model.Binding, fn func(*sql.Tx, time.Time) (T, error)) (T, error) {
	var zero T
	tx, err := s.db.Begin()
	if err != nil {
		return zero, storageError(err)
	}
	defer tx.Rollback()
	if want != nil {
		current, err := binding(tx)
		if err != nil {
			return zero, err
		}
		if current.Epoch <= 0 || current != *want {
			return zero, model.ErrBinding
		}
	}
	out, err := fn(tx, s.now().UTC())
	if err != nil {
		return zero, storageError(err)
	}
	if err = tx.Commit(); err != nil {
		return zero, storageError(err)
	}
	return out, nil
}

func storageError(err error) error {
	var driver sqlite3.Error
	if errors.As(err, &driver) && driver.Code == sqlite3.ErrFull {
		return errors.Join(err, syscall.ENOSPC)
	}
	return err
}

func (s *Store) initialize() error {
	_, err := transact(s, nil, func(tx *sql.Tx, now time.Time) (bool, error) {
		var journal string
		var sync, version int
		if err := tx.QueryRow("PRAGMA journal_mode").Scan(&journal); err != nil {
			return false, err
		}
		if err := tx.QueryRow("PRAGMA synchronous").Scan(&sync); err != nil {
			return false, err
		}
		if journal != "wal" || sync != 2 {
			return false, errors.New("ledger requires WAL and synchronous=FULL")
		}
		if err := tx.QueryRow("PRAGMA user_version").Scan(&version); err != nil {
			return false, err
		}
		switch version {
		case 0:
			var count int
			if err := tx.QueryRow("SELECT count(*) FROM sqlite_master").Scan(&count); err != nil {
				return false, err
			}
			if count != 0 {
				return false, errors.New("refusing to initialize an existing database")
			}
			id, err := randomID()
			if err != nil {
				return false, err
			}
			if _, err = tx.Exec(schema); err != nil {
				return false, err
			}
			if _, err = tx.Exec("INSERT INTO identity(singleton,ledger) VALUES(1,?)", id); err != nil {
				return false, err
			}
			fallthrough
		case 1:
			if _, err := tx.Exec(nativeSchema); err != nil {
				return false, err
			}
			fallthrough
		case 2:
			if _, err := tx.Exec(attachmentSchema); err != nil {
				return false, err
			}
			fallthrough
		case 3:
			if _, err := tx.Exec(downloadSchema); err != nil {
				return false, err
			}
			fallthrough
		case 4:
			if _, err := tx.Exec(transcriptSchema); err != nil {
				return false, err
			}
			fallthrough
		case 5:
			if _, err := tx.Exec(favoritesSchema); err != nil {
				return false, err
			}
			fallthrough
		case 6:
			if err := migrateRooms(tx); err != nil {
				return false, err
			}
			fallthrough
		case 7:
			if _, err := tx.Exec(applicationsSchema); err != nil {
				return false, err
			}
			fallthrough
		case 8:
			if _, err := binding(tx); err != nil {
				return false, err
			}
			return true, markInterrupted(tx, now, "daemon_restart")
		default:
			return false, errors.New("unsupported ledger schema version")
		}
	})
	return err
}

func binding(tx *sql.Tx) (model.Binding, error) {
	var b model.Binding
	err := tx.QueryRow("SELECT ledger,installation,account,epoch FROM identity WHERE singleton=1").
		Scan(&b.LedgerID, &b.InstallationID, &b.AccountID, &b.Epoch)
	return b, err
}

// A fresh ledger has a stable LedgerID but no verified account (Epoch == 0).
func (s *Store) Current() (model.Binding, error) {
	return transact(s, nil, func(tx *sql.Tx, _ time.Time) (model.Binding, error) {
		return binding(tx)
	})
}

// Bind with the same identity is only for verified continuity. For a new
// login, including an unobserved logout/login of the same account, use Rebind.
func (s *Store) Bind(installationID, accountID string) (model.Binding, error) {
	return s.bind(installationID, accountID, false)
}

func (s *Store) Rebind(installationID, accountID string) (model.Binding, error) {
	return s.bind(installationID, accountID, true)
}

func (s *Store) bind(installationID, accountID string, force bool) (model.Binding, error) {
	if !validID(installationID) || !validID(accountID) {
		return model.Binding{}, model.ErrInvalid
	}
	return transact(s, nil, func(tx *sql.Tx, now time.Time) (model.Binding, error) {
		b, err := binding(tx)
		if err != nil || (!force && b.InstallationID == installationID && b.AccountID == accountID) {
			return b, err
		}
		if err := markInterrupted(tx, now, "binding_changed"); err != nil {
			return b, err
		}
		if _, err := tx.Exec("DELETE FROM people WHERE epoch=?", b.Epoch); err != nil {
			return b, err
		}
		if _, err := tx.Exec("DELETE FROM room_grants WHERE epoch=?", b.Epoch); err != nil {
			return b, err
		}
		if _, err := tx.Exec("UPDATE incoming SET local_id=NULL WHERE epoch=? AND local_id IS NOT NULL", b.Epoch); err != nil {
			return b, err
		}
		b.InstallationID, b.AccountID, b.Epoch = installationID, accountID, b.Epoch+1
		_, err = tx.Exec("UPDATE identity SET installation=?,account=?,epoch=? WHERE singleton=1",
			installationID, accountID, b.Epoch)
		return b, err
	})
}
