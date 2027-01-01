// Package media stores resumable uploads in an app-private directory.
package media

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

const (
	// WeChat 3240 uses a signed 32-bit value in its attachment size fields.
	MaxBytes      = math.MaxInt32
	MaxGIFBytes   = MaxBytes
	MaxVideoBytes = MaxBytes
	// Leave room for filesystem and catalog writes on the phone.
	diskReserve   = 8 << 20
	uploadTTL     = time.Hour
	mediaTTL      = 24 * time.Hour
	indexName     = "index.json"
	maxIndexBytes = 2 << 20
)

var (
	validHash       = regexp.MustCompile("^[0-9a-f]{64}$")
	validID         = regexp.MustCompile("^[0-9a-f]{32}$")
	errDigest       = errors.New("digest mismatch")
	errLength       = errors.New("length mismatch")
	errOffset       = errors.New("offset mismatch")
	errFormat       = errors.New("invalid content")
	errNativeFormat = errors.New("unsupported native media declaration")
	errLarge        = errors.New("payload too large")
	errStorage      = errors.New("invalid media storage")
	errCatalogFull  = errors.New("media catalog full")
)

type Store struct {
	dir       string
	now       func() time.Time
	freeBytes func() (int64, error)
	mu        sync.Mutex
	// Only one IPC attachment is staged at a time. Normal upload/download
	// operations remain available while the WeChat worker is busy.
	staging sync.Mutex
}

type declaration struct {
	Binding  model.Binding `json:"binding"`
	Kind     string        `json:"kind"`
	Bytes    int64         `json:"bytes"`
	SHA256   string        `json:"sha256"`
	MIME     string        `json:"mime_type"`
	Filename string        `json:"filename"`
}

type record struct {
	declaration
	Client    string    `json:"client"`
	EventID   string    `json:"event_id,omitempty"`
	Offset    int64     `json:"offset"`
	Expires   time.Time `json:"expires_at"`
	Published bool      `json:"published"`
	Staging   bool      `json:"staging,omitempty"`
	// Inbound only. Keep the catalog readable on a rollback to a daemon
	// which only knows native_gif + image/gif. See catalogEntry.
	StickerMIME string `json:"sticker_mime,omitempty"`
}

type index map[string]record

func validIdentity(client string, b model.Binding) bool {
	for _, id := range []string{client, b.LedgerID, b.InstallationID, b.AccountID} {
		if len(id) == 0 || len(id) > 256 || !utf8.ValidString(id) || strings.TrimSpace(id) != id || strings.IndexFunc(id, unicode.IsControl) >= 0 {
			return false
		}
	}
	return b.Epoch > 0
}

func (d declaration) validate() error {
	if d.Bytes > MaxBytes {
		return errLarge
	}
	if err := d.validateShape(); err != nil {
		return err
	}
	if !validKind(d.Kind, d.MIME) {
		return errFormat
	}
	return nil
}

func nativeMedia(kind string) bool {
	return kind == "image" || kind == "native_gif" || kind == "video"
}

func (d declaration) validateShape() error {
	if d.Bytes < 1 || !validHash.MatchString(d.SHA256) || !validIdentity("upload", d.Binding) {
		return model.ErrInvalid
	}
	name := d.Filename
	if name == "" || name == "." || name == ".." || len(name) > 255 || !utf8.ValidString(name) ||
		strings.TrimSpace(name) != name || strings.ContainsAny(name, "/\\:") ||
		strings.IndexFunc(name, func(r rune) bool { return unicode.IsControl(r) || unicode.In(r, unicode.Cf) }) >= 0 {
		return model.ErrInvalid
	}
	return nil
}

// Open requires a dedicated private directory. Only random IDs form disk paths.
func Open(dir string) (*Store, error) {
	if dir == "" {
		return nil, errStorage
	}
	dir, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	if err = os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return nil, err
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok || !info.IsDir() || int(st.Uid) != os.Geteuid() || info.Mode().Perm()&0077 != 0 {
		return nil, errStorage
	}
	s := &Store{dir: dir, now: time.Now}
	s.freeBytes = s.filesystemFreeBytes
	err = s.transaction(func(rows index) error {
		if err := s.collect(rows); err != nil {
			return err
		}
		entries, err := os.ReadDir(dir)
		if err != nil {
			return err
		}
		for _, e := range entries {
			name := e.Name()
			id, isBlob := strings.CutSuffix(name, ".blob")
			_, known := rows[id]
			if !e.Type().IsRegular() {
				continue
			}
			if (isBlob && validID.MatchString(id) && !known) || strings.HasPrefix(name, ".index-tmp-") {
				if err := os.Remove(filepath.Join(dir, name)); err != nil {
					return err
				}
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return s, nil
}

func (s *Store) path(id string) string { return filepath.Join(s.dir, id+".blob") }

// All catalog changes are serialized, including across a service restart with
// briefly overlapping processes. The directory lock is never held over HTTP I/O.
func (s *Store) transaction(fn func(index) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	dir, err := os.Open(s.dir)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err = syscall.Flock(int(dir.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	rows, err := s.load()
	if err != nil {
		return err
	}
	return fn(rows)
}

func privateFile(path string, flags int) (*os.File, error) {
	f, err := os.OpenFile(path, flags|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err == nil {
		st, ok := info.Sys().(*syscall.Stat_t)
		if ok && info.Mode() == 0600 && st.Nlink == 1 && int(st.Uid) == os.Geteuid() {
			return f, nil
		}
	}
	_ = f.Close()
	return nil, errStorage
}

func (s *Store) load() (index, error) {
	f, err := privateFile(filepath.Join(s.dir, indexName), os.O_RDONLY)
	if errors.Is(err, os.ErrNotExist) {
		return make(index), nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, maxIndexBytes+1))
	if err != nil {
		return nil, err
	}
	var rows index
	if len(data) > maxIndexBytes || json.Unmarshal(data, &rows) != nil || rows == nil {
		return nil, errStorage
	}
	for id, r := range rows {
		var invalid bool
		if r.Kind == "voice" {
			// Keep old cache entries structurally readable while they age out.
			// lookup excludes them from all download and upload paths.
			invalid = r.validateShape() != nil || r.Bytes > 4<<20
		} else {
			invalid = r.validate() != nil
		}
		if !validID.MatchString(id) || !validIdentity(r.Client, r.Binding) || invalid ||
			(r.StickerMIME != "" && (r.EventID == "" || r.Kind != "file" || r.MIME != "application/octet-stream" || !otherSticker(r.StickerMIME))) ||
			(r.Staging && (r.EventID == "" || r.Published || r.Kind == "voice")) ||
			(r.EventID != "" && (r.Client != model.NativeClient || (!r.Published && !r.Staging) || !validEventID.MatchString(r.EventID))) ||
			r.Offset < 0 || r.Offset > r.Bytes || (r.Published && r.Offset != r.Bytes) || r.Expires.IsZero() {
			return nil, errStorage
		}
	}
	return rows, nil
}

// Sync data before replacing the index. A crash can leave an uncommitted tail
// in a blob. The next append truncates it back to the last acknowledged offset.
func (s *Store) save(rows index) error {
	return s.saveIndex(rows, false)
}

// Admission depends on actual metadata bytes, never a fixed number of files.
// Leave room for each ongoing transfer to advance its offset, publish a longer
// fallback MIME type and change its expiry, even when the catalog fills up.
func (s *Store) saveIndex(rows index, adding bool) error {
	data, err := json.Marshal(rows)
	if err != nil {
		return err
	}
	budget := maxIndexBytes
	if adding {
		for _, row := range rows {
			if !row.Published {
				budget -= 64
			}
		}
	}
	if len(data) > budget {
		return errCatalogFull
	}
	tmp, err := os.CreateTemp(s.dir, ".index-tmp-")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, err = tmp.Write(data)
	if err == nil {
		err = tmp.Sync()
	}
	if closeErr := tmp.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err = os.Rename(tmp.Name(), filepath.Join(s.dir, indexName)); err != nil {
		return err
	}
	dir, err := os.Open(s.dir)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func (s *Store) collect(rows index) error {
	now := s.now()
	changed := false
	for id, r := range rows {
		if now.Before(r.Expires) {
			continue
		}
		if err := os.Remove(s.path(id)); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		delete(rows, id)
		changed = true
	}
	if changed {
		return s.save(rows)
	}
	return nil
}

// Prune also reclaims expired attachments on an idle phone.
func (s *Store) Prune() error {
	return s.transaction(s.collect)
}

// Reserve the declared size immediately, including bytes not yet received.
func (s *Store) capacity(rows index, d declaration) error {
	limit, err := s.available(rows)
	if err != nil {
		return err
	}
	if d.Bytes > limit {
		return model.ErrFull
	}
	return nil
}

func (s *Store) available(rows index) (int64, error) {
	free, err := s.unreserved(rows)
	if err == nil && free == 0 {
		return 0, model.ErrFull
	}
	return free, err
}

func (s *Store) unreserved(rows index) (int64, error) {
	var remaining int64
	for id, r := range rows {
		offset := r.Offset
		// The inbound stream is append-only and need not checkpoint for
		// resumption. Bytes already staged are reflected in Statfs.
		if r.Staging {
			if info, err := os.Lstat(s.path(id)); err == nil && info.Mode() == 0600 {
				offset = min(r.Bytes, info.Size())
			}
		}
		remaining += r.Bytes - offset
	}
	free, err := s.diskBudget()
	if err != nil {
		return 0, err
	}
	return max(int64(0), free-remaining), nil
}

func (s *Store) filesystemFreeBytes() (int64, error) {
	var disk syscall.Statfs_t
	if err := syscall.Statfs(s.dir, &disk); err != nil {
		return 0, err
	}
	if disk.Bsize <= 0 || disk.Bavail <= 0 {
		return 0, nil
	}
	blocks, size := uint64(disk.Bavail), uint64(disk.Bsize)
	if blocks > math.MaxInt64/size {
		return math.MaxInt64, nil
	}
	return int64(blocks * size), nil
}

func (s *Store) diskBudget() (int64, error) {
	free, err := s.freeBytes()
	return max(int64(0), free-diskReserve), err
}

func writeWithBudget(f *os.File, budget func() (int64, error), p []byte) (int, error) {
	free, err := budget()
	if err != nil {
		return 0, err
	}
	if int64(len(p)) > free {
		return 0, model.ErrFull
	}
	return f.Write(p)
}

func (s *Store) create(client string, d declaration) (string, record, error) {
	return s.startUpload(client, d, false)
}

func (s *Store) startUpload(client string, d declaration, reuse bool) (string, record, error) {
	if !validIdentity(client, d.Binding) {
		return "", record{}, model.ErrInvalid
	}
	if err := d.validate(); err != nil {
		return "", record{}, err
	}
	var buf [16]byte
	if _, err := rand.Read(buf[:]); err != nil {
		return "", record{}, err
	}
	id := hex.EncodeToString(buf[:])
	r := record{declaration: d, Client: client, Expires: s.now().UTC().Add(uploadTTL)}
	err := s.transaction(func(rows index) error {
		if err := s.collect(rows); err != nil {
			return err
		}
		if reuse {
			// A file sent to several chats needs only one immutable copy.
			// Never promote inbound media, another pairing or an unfinished
			// transfer. Complete still verifies every byte before returning
			// the reference. Do not extend a previous upload's lifetime.
			until := s.now().Add(uploadTTL)
			for key, prior := range rows {
				if prior.Published && prior.EventID == "" && prior.Client == client &&
					prior.declaration == d && prior.Expires.After(until) {
					id, r = key, prior
					return nil
				}
			}
		}
		if err := s.capacity(rows, d); err != nil {
			return err
		}
		if _, exists := rows[id]; exists {
			return errStorage
		}
		f, err := privateFile(s.path(id), os.O_CREATE|os.O_EXCL|os.O_WRONLY)
		if err != nil {
			return err
		}
		if err = f.Close(); err != nil {
			return err
		}
		rows[id] = r
		err = s.saveIndex(rows, true)
		if errors.Is(err, errCatalogFull) {
			// Rejected before the replacement index was written.
			_ = os.Remove(s.path(id))
		}
		return err
	})
	return id, r, err
}

func (s *Store) lookup(rows index, id, client string, b model.Binding, published bool) (record, error) {
	r, ok := rows[id]
	if !ok || r.Staging || r.Kind == "voice" || !validID.MatchString(id) || r.Client != client || (published && !r.Published) || (!published && r.EventID != "") {
		return record{}, model.ErrNotFound
	}
	if r.Binding != b {
		return record{}, model.ErrBinding
	}
	if !s.now().Before(r.Expires) {
		return record{}, model.ErrExpired
	}
	return r, nil
}

func verify(f *os.File, r record) error {
	return verifyContext(context.Background(), f, r)
}

type checkedReader struct {
	ctx  context.Context
	f    *os.File
	size int64
	err  error
}

func (r *checkedReader) ReadAt(p []byte, off int64) (int, error) {
	if r.err != nil {
		return 0, r.err
	}
	if r.err = r.ctx.Err(); r.err != nil {
		return 0, r.err
	}
	n, err := r.f.ReadAt(p, off)
	if err != nil && (err != io.EOF || (off < r.size && int64(n) < min(int64(len(p)), r.size-off))) {
		r.err = err
	}
	return n, err
}

func verifyContext(ctx context.Context, f *os.File, r record) error {
	st, err := f.Stat()
	if err != nil {
		return err
	}
	if st.Size() != r.Bytes {
		return errLength
	}
	h := sha256.New()
	input := &checkedReader{ctx: ctx, f: f, size: r.Bytes}
	n, err := io.Copy(h, io.NewSectionReader(input, 0, r.Bytes))
	if err != nil {
		return err
	}
	if input.err != nil {
		return input.err
	}
	if n != r.Bytes {
		return errLength
	}
	if hex.EncodeToString(h.Sum(nil)) != r.SHA256 {
		return errDigest
	}
	return nil
}

func (s *Store) complete(id, client string, b model.Binding) (record, error) {
	return s.completeContext(context.Background(), id, client, b)
}

func (s *Store) completeContext(ctx context.Context, id, client string, b model.Binding) (record, error) {
	var r record
	var f *os.File
	err := s.transaction(func(rows index) error {
		var err error
		r, err = s.lookup(rows, id, client, b, false)
		if err != nil {
			return err
		}
		if r.Offset != r.Bytes {
			return errLength
		}
		f, err = privateFile(s.path(id), os.O_RDONLY)
		return err
	})
	if err != nil {
		return record{}, err
	}
	defer f.Close()
	// At the final offset no more PATCH is legal. Verify outside the catalog
	// lock, then revalidate before publishing.
	before, err := f.Stat()
	if err != nil {
		return record{}, err
	}
	if err = verifyContext(ctx, f, r); err != nil {
		return record{}, err
	}
	published := r.declaration
	if !r.Published {
		reader := &checkedReader{ctx: ctx, f: f, size: r.Bytes}
		valid := validMedia(reader, r.Bytes, r.Kind, r.MIME)
		if reader.err != nil {
			return record{}, reader.err
		}
		if !valid {
			if !nativeMedia(r.Kind) {
				return record{}, errFormat
			}
			published.Kind, published.MIME = "file", "application/octet-stream"
		}
	}
	err = s.transaction(func(rows index) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		current, err := s.lookup(rows, id, client, b, false)
		if err != nil {
			return err
		}
		if current.Offset != r.Bytes || (!current.Published && current.declaration != r.declaration) ||
			(current.Published && current.declaration != published) {
			return errStorage
		}
		verified, err := f.Stat()
		if err != nil {
			return err
		}
		file, err := os.Lstat(s.path(id))
		if err != nil || !os.SameFile(verified, file) || file.Size() != before.Size() || !file.ModTime().Equal(before.ModTime()) {
			return errStorage
		}
		r = current
		if r.Published {
			return nil
		}
		now := s.now().UTC()
		if !now.Before(r.Expires) {
			return model.ErrExpired
		}
		r.Published = true
		r.declaration = published
		r.Expires = now.Add(mediaTTL)
		rows[id] = r
		return s.save(rows)
	})
	return r, err
}

func (s *Store) openPublished(id, client string, b model.Binding, allowEvent bool) (*os.File, record, error) {
	return s.openPublishedContext(context.Background(), id, client, b, allowEvent)
}

func (s *Store) openPublishedContext(ctx context.Context, id, client string, b model.Binding, allowEvent bool) (*os.File, record, error) {
	var f *os.File
	var r record
	err := s.transaction(func(rows index) error {
		var err error
		r, err = s.lookup(rows, id, client, b, true)
		if err != nil {
			return err
		}
		if r.EventID != "" && !allowEvent {
			return model.ErrNotFound
		}
		f, err = privateFile(s.path(id), os.O_RDONLY)
		return err
	})
	if err != nil {
		return nil, record{}, err
	}
	if err = verifyContext(ctx, f, r); err != nil {
		_ = f.Close()
		return nil, record{}, err
	}
	if !s.now().Before(r.Expires) {
		_ = f.Close()
		return nil, record{}, model.ErrExpired
	}
	return f, r.eventEntry(), nil
}

// Resolve only returns immutable, digest-checked media from the same pairing and
// exact ledger, installation, account and epoch. Filename is display metadata.
func (s *Store) Resolve(client string, b model.Binding, c model.Content) (path, filename, mime string, err error) {
	return s.ResolveUntil(client, b, c, time.Time{})
}

// ResolveUntil rejects work that may outlive its only durable copy before dispatch.
func (s *Store) ResolveUntil(client string, b model.Binding, c model.Content, until time.Time) (path, filename, mime string, err error) {
	id, ok := strings.CutPrefix(c.MediaID, "m_")
	if !ok || !validID.MatchString(id) || c.Text != "" || !validHash.MatchString(c.SHA256) {
		return "", "", "", model.ErrInvalid
	}
	f, r, err := s.openPublished(id, client, b, false)
	if err != nil {
		if errors.Is(err, errLength) || errors.Is(err, errDigest) {
			err = model.ErrInvalid
		}
		return "", "", "", err
	}
	defer f.Close()
	if !until.Before(r.Expires) {
		return "", "", "", model.ErrExpired
	}
	if r.Kind != c.Type || r.SHA256 != c.SHA256 {
		return "", "", "", model.ErrInvalid
	}
	return s.path(id), r.Filename, r.MIME, nil
}
