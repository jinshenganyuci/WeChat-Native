package media

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func newStoreFixture(t *testing.T) (*Store, declaration) {
	t.Helper()
	s, err := Open(filepath.Join(t.TempDir(), "media"))
	if err != nil {
		t.Fatal(err)
	}
	return s, declaration{
		Binding: model.Binding{LedgerID: "ledger", InstallationID: "installation", AccountID: "account", Epoch: 1},
		Kind:    "file", MIME: "application/octet-stream", Bytes: 4, Filename: "a.bin",
		SHA256: fmt.Sprintf("%x", sha256.Sum256([]byte("test"))),
	}
}

func appendFixture(s *Store, id string, d declaration, offset int64, data io.Reader) error {
	r := httptest.NewRequest("PATCH", "/v1/uploads/u_"+id, data)
	r.Header.Set("Content-Type", "application/octet-stream")
	r.Header.Set("Upload-Offset", strconv.FormatInt(offset, 10))
	_, err := s.appendChunk(r, id, "client", d.Binding)
	return err
}

func TestUploadExpirationAndSize(t *testing.T) {
	s, d := newStoreFixture(t)
	now := time.Now()
	s.now = func() time.Time { return now }
	id, _, err := s.create("client", d)
	if err != nil {
		t.Fatal(err)
	}
	now = now.Add(uploadTTL)
	if err := appendFixture(s, id, d, 0, strings.NewReader("test")); !errors.Is(err, model.ErrExpired) {
		t.Fatalf("expired upload append result %v", err)
	}
	if _, _, err := s.create("client", d); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(s.path(id)); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("expired blob was not reclaimed")
	}
	d.Bytes = MaxBytes + 1
	if !errors.Is(d.validate(), errLarge) {
		t.Fatal("oversize file accepted")
	}
	d.Kind, d.MIME, d.Bytes = "native_gif", "image/gif", MaxGIFBytes+1
	if !errors.Is(d.validate(), errLarge) {
		t.Fatal("oversize GIF accepted")
	}
}

func TestCatalogUsesBytesInsteadOfAccountAndStoreCounts(t *testing.T) {
	s, d := newStoreFixture(t)
	s.freeBytes = func() (int64, error) { return diskReserve + MaxBytes, nil }
	rows := make(index)
	for i := 0; i < 150; i++ {
		rows[fmt.Sprintf("%032x", i)] = record{declaration: d, Client: "client", Expires: s.now().Add(uploadTTL)}
	}
	if err := s.saveIndex(rows, true); err != nil {
		t.Fatal(err)
	}
	id, _, err := s.create("client", d)
	if err != nil {
		t.Fatal(err)
	}
	if err = appendFixture(s, id, d, 0, strings.NewReader("test")); err != nil {
		t.Fatal(err)
	}
	if _, err = s.complete(id, "client", d.Binding); err != nil {
		t.Fatal(err)
	}
	rows, err = s.load()
	if err != nil || len(rows) != 151 || !rows[id].Published {
		t.Fatalf("lost prior reservations above former count limit: %d, %v", len(rows), err)
	}
	for i := 150; i < 8000; i++ {
		rows[fmt.Sprintf("%032x", i)] = rows[id]
	}
	if err = s.saveIndex(rows, true); !errors.Is(err, errCatalogFull) {
		t.Fatalf("catalog error: %v", err)
	}
	if kept, err := s.load(); err != nil || len(kept) != 151 || !kept[id].Published {
		t.Fatalf("index rejected after valid rows were lost: %v", err)
	}
	for _, tc := range []struct {
		err  error
		code int
		name string
	}{{errCatalogFull, 429, "media_cache_full"}, {model.ErrFull, 507, "insufficient_storage"}} {
		w := httptest.NewRecorder()
		serveError(w, httptest.NewRequest("POST", "/v1/uploads", nil), tc.err)
		if w.Code != tc.code || w.Header().Get("X-Error-Code") != tc.name {
			t.Fatalf("wrong capacity error: %s", w.Body)
		}
	}
}

func TestCapacityTracksFilesystemAndReservations(t *testing.T) {
	s, d := newStoreFixture(t)
	free := int64(920 << 20)
	s.freeBytes = func() (int64, error) { return diskReserve + free, nil }
	d.Kind, d.MIME, d.Bytes = "video", "video/mp4", 600<<20
	r := record{declaration: d, Offset: 200 << 20}
	r.Binding.AccountID = "another"
	rows := index{"reserved": r, "published": {declaration: d, Offset: d.Bytes, Published: true}}
	d.Kind, d.MIME, d.Bytes = "file", "application/octet-stream", 520<<20
	if err := s.capacity(rows, d); err != nil {
		t.Fatalf("unused disk space was unavailable after removing fixed quotas: %v", err)
	}
	d.Bytes++
	if !errors.Is(s.capacity(rows, d), model.ErrFull) {
		t.Fatal("ignored another account's outstanding reservation or disk buffer")
	}
	free += 2
	if err := s.capacity(rows, d); err != nil {
		t.Fatalf("did not observe newly available disk space: %v", err)
	}
	free = 0
	if !errors.Is(s.capacity(nil, d), model.ErrFull) {
		t.Fatal("used filesystem buffer for upload")
	}
}

func TestAppendPreservesDiskBufferAfterFreeSpaceDrops(t *testing.T) {
	s, d := newStoreFixture(t)
	free := int64(10)
	s.freeBytes = func() (int64, error) { return diskReserve + free, nil }
	id, _, err := s.create("client", d)
	if err != nil {
		t.Fatal(err)
	}
	free = 3
	if err := appendFixture(s, id, d, 0, strings.NewReader("test")); !errors.Is(err, model.ErrFull) {
		t.Fatalf("append with too little free space = %v", err)
	}
	free = 10
	if err := appendFixture(s, id, d, 0, strings.NewReader("test")); err != nil {
		t.Fatal(err)
	}
}

func TestResolveRejectsChangedFilesAndExpiredMedia(t *testing.T) {
	s, d := newStoreFixture(t)
	now := time.Now()
	s.now = func() time.Time { return now }
	id, _, err := s.create("client", d)
	if err != nil {
		t.Fatal(err)
	}
	if err := appendFixture(s, id, d, 0, strings.NewReader("test")); err != nil {
		t.Fatal(err)
	}
	if _, err := s.complete(id, "client", d.Binding); err != nil {
		t.Fatal(err)
	}
	if err := appendFixture(s, id, d, d.Bytes, strings.NewReader("extra")); !errors.Is(err, errOffset) {
		t.Fatalf("published object modified: %v", err)
	}
	resolve := func() error {
		_, _, _, err := s.Resolve("client", d.Binding, model.Content{Type: d.Kind, MediaID: "m_" + id, SHA256: d.SHA256})
		return err
	}
	if err := resolve(); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := s.ResolveUntil("client", d.Binding, model.Content{Type: d.Kind, MediaID: "m_" + id, SHA256: d.SHA256}, now.Add(mediaTTL)); !errors.Is(err, model.ErrExpired) {
		t.Fatal("accepted action due after its media expires")
	}
	if err := os.WriteFile(s.path(id), []byte("bad!"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := resolve(); !errors.Is(err, model.ErrInvalid) {
		t.Fatalf("tampering not detected: %v", err)
	}
	if err := os.Remove(s.path(id)); err != nil {
		t.Fatal(err)
	}
	other := filepath.Join(s.dir, "other")
	if err := os.WriteFile(other, []byte("test"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(other, s.path(id)); err != nil {
		t.Fatal(err)
	}
	if err := resolve(); err == nil {
		t.Fatal("symbolic link accepted")
	}
	now = now.Add(mediaTTL)
	if err := resolve(); !errors.Is(err, model.ErrExpired) {
		t.Fatalf("expected stale reference, got %v", err)
	}
}

func TestConcurrentChunksAndUncommittedTail(t *testing.T) {
	s, d := newStoreFixture(t)
	id, _, err := s.create("client", d)
	if err != nil {
		t.Fatal(err)
	}
	// Simulate a stopped process that wrote bytes but did not commit an offset.
	if err := os.WriteFile(s.path(id), []byte("bad!"), 0600); err != nil {
		t.Fatal(err)
	}
	other, err := Open(s.dir)
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 2)
	for _, store := range []*Store{s, other} {
		go func(store *Store) {
			done <- appendFixture(store, id, d, 0, strings.NewReader("te"))
		}(store)
	}
	a, b := <-done, <-done
	if !((a == nil && errors.Is(b, errOffset)) || (b == nil && errors.Is(a, errOffset))) {
		t.Fatalf("expected one successful chunk, got %v and %v", a, b)
	}
	if err := appendFixture(s, id, d, 2, strings.NewReader("st")); err != nil {
		t.Fatal(err)
	}
	if _, err := s.complete(id, "client", d.Binding); err != nil {
		t.Fatal(err)
	}
}
