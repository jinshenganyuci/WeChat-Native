package console

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"mobileprobe/internal/model"
)

const (
	cookieName  = "__Host-wn_console"
	codeTTL     = 10 * time.Minute
	sessionTTL  = 7 * 24 * time.Hour
	maxSessions = 8
)

var (
	errCode    = errors.New("invalid_code")
	errSession = errors.New("session_expired")
	errStorage = errors.New("console_storage")
)

type session struct {
	BindingHash    string    `json:"binding_hash"`
	Expires        time.Time `json:"expires_at"`
	AllowTest      bool      `json:"allow_test"`
	AllowReconcile bool      `json:"allow_reconcile"`
}

type sessions map[string]session

type login struct {
	CSRF    string    `json:"csrf"`
	Expires time.Time `json:"expires_at"`
}

func digest(value string) string {
	h := sha256.Sum256([]byte(value))
	return hex.EncodeToString(h[:])
}

func bindingHash(b model.Binding) string {
	data, _ := json.Marshal(b)
	return digest(string(data))
}

func hexValue(value string, size int) bool {
	if len(value) != size {
		return false
	}
	_, err := hex.DecodeString(value)
	return err == nil
}

func ticket(token string, s session) login {
	return login{CSRF: digest("csrf\x00" + token), Expires: s.Expires}
}

func setToken(w http.ResponseWriter, token string, expires time.Time) {
	age := int(sessionTTL.Seconds())
	if token == "" {
		age = -1
	}
	http.SetCookie(w, &http.Cookie{Name: cookieName, Value: token, Path: "/", Secure: true,
		HttpOnly: true, SameSite: http.SameSiteStrictMode, MaxAge: age, Expires: expires})
}

func tokenFrom(r *http.Request) string {
	var token string
	for _, c := range r.Cookies() {
		if c.Name == cookieName {
			if token != "" || !hexValue(c.Value, 64) {
				return ""
			}
			token = c.Value
		}
	}
	return token
}

func privateRead(path string, limit int64) ([]byte, os.FileInfo, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || info.Mode() != 0600 || info.Size() < 1 || info.Size() > limit {
		return nil, nil, errStorage
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || int(st.Uid) != os.Geteuid() || int(st.Gid) != os.Getegid() || st.Nlink != 1 {
		return nil, nil, errStorage
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil || int64(len(data)) != info.Size() {
		return nil, nil, errStorage
	}
	return data, info, nil
}

// Inspect and consume codes under the same cross-process lock as issuance of
// browser sessions. A restart never restores a logged-out in-memory copy.
func (h *handler) sessionFile(write bool, update func(sessions) error) error {
	dir, err := os.OpenFile(h.cfg.DataDir, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer dir.Close()
	lock := syscall.LOCK_SH
	if write {
		lock = syscall.LOCK_EX
	}
	if err := syscall.Flock(int(dir.Fd()), lock); err != nil {
		return err
	}
	path := filepath.Join(h.cfg.DataDir, "console.sessions")
	all := make(sessions)
	raw, _, err := privateRead(path, 16<<10)
	if err == nil {
		if json.Unmarshal(raw, &all) != nil || all == nil || len(all) > maxSessions {
			return errStorage
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	for key, s := range all {
		if !hexValue(key, 64) || !hexValue(s.BindingHash, 64) || !time.Now().Before(s.Expires) || time.Until(s.Expires) > sessionTTL {
			delete(all, key)
		}
	}
	if err := update(all); err != nil || !write {
		return err
	}
	tmp, err := os.CreateTemp(h.cfg.DataDir, ".console-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if err = json.NewEncoder(tmp).Encode(all); err == nil {
		err = tmp.Sync()
	}
	if closeErr := tmp.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err = os.Rename(tmp.Name(), path); err != nil {
		return err
	}
	return dir.Sync()
}

func (h *handler) consume(code string, b model.Binding) error {
	path := filepath.Join(h.cfg.DataDir, "console.code")
	raw, info, err := privateRead(path, 33)
	if err != nil || !hexValue(code, 32) || !hexValue(strings.TrimSuffix(string(raw), "\n"), 32) {
		return errCode
	}
	age := time.Since(info.ModTime())
	if age < 0 || age >= codeTTL || h.changedBefore(b, info.ModTime()) ||
		subtle.ConstantTimeCompare([]byte(strings.ToLower(code)), []byte(strings.ToLower(string(raw[:32])))) != 1 {
		return errCode
	}
	current, err := os.Lstat(path)
	if err != nil || !os.SameFile(info, current) || os.Remove(path) != nil {
		return errCode
	}
	return nil
}

func (h *handler) pair(w http.ResponseWriter, code string) (login, error) {
	var key [32]byte
	if _, err := rand.Read(key[:]); err != nil {
		return login{}, err
	}
	token := hex.EncodeToString(key[:])
	var s session
	err := h.sessionFile(true, func(all sessions) error {
		b, err := h.binding()
		if err != nil {
			return err
		}
		st := h.api.Status()
		if st.Binding == nil || *st.Binding != b || st.Hook != "ready" {
			return model.ErrOffline
		}
		if err := h.consume(code, b); err != nil {
			return err
		}
		s = session{BindingHash: bindingHash(b), Expires: time.Now().UTC().Add(sessionTTL), AllowTest: true, AllowReconcile: true}
		var oldest string
		for k, item := range all {
			if item.BindingHash != s.BindingHash {
				delete(all, k)
			} else if oldest == "" || item.Expires.Before(all[oldest].Expires) {
				oldest = k
			}
		}
		if len(all) >= maxSessions {
			delete(all, oldest)
		}
		all[digest(token)] = s
		return nil
	})
	if err != nil {
		return login{}, err
	}
	setToken(w, token, s.Expires)
	return ticket(token, s), nil
}

func (h *handler) load(token string) (session, model.Binding, error) {
	var s session
	var b model.Binding
	if token == "" {
		return s, b, errSession
	}
	err := h.sessionFile(false, func(all sessions) error {
		var ok bool
		s, ok = all[digest(token)]
		if !ok {
			return errSession
		}
		return nil
	})
	if err == nil {
		b, err = h.binding()
		if err == nil && s.BindingHash != bindingHash(b) {
			err = errSession
		}
	}
	return s, b, err
}

func (h *handler) replace(token string, old session, next *session) error {
	return h.sessionFile(true, func(all sessions) error {
		key := digest(token)
		current, ok := all[key]
		if !ok || current.BindingHash != old.BindingHash {
			return errSession
		}
		if next == nil {
			delete(all, key)
		} else {
			all[key] = *next
		}
		return nil
	})
}
