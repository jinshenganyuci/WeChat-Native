package media

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"io"
	"net/http"
	"os"
	"regexp"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

// The peer receives only the ledger's native locator. Neither filenames nor
// paths from an HTTP client can select a file on the device.
type EventSource interface {
	InboundMedia(client string, b model.Binding, eventID string) (model.Inbound, error)
	FetchMedia(ctx context.Context, client string, b model.Binding, eventID string, dst io.Writer) (model.Attachment, error)
}

var validEventID = regexp.MustCompile(`^[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,255}$`)

func (s *Store) WithEvents(src EventSource) func(http.ResponseWriter, *http.Request, string, model.Binding) {
	return func(w http.ResponseWriter, r *http.Request, client string, b model.Binding) {
		s.serve(w, r, client, b, src)
	}
}

func incomingDeclaration(b model.Binding, a model.Attachment) declaration {
	return declaration{Binding: b, Kind: a.Kind, MIME: a.MIME, Bytes: a.Size, Filename: a.Filename, SHA256: a.SHA256}
}

// native_gif describes the WeChat sticker message, not its original encoding.
// Only a native event can carry these additional encodings. Uploaded native
// GIFs still use the strict GIF-only declaration and format checks.
func otherSticker(mime string) bool {
	return mime == "image/png" || mime == "image/jpeg" || mime == "image/webp"
}

func (d declaration) validateInbound() error {
	if d.Kind == "native_gif" && otherSticker(d.MIME) {
		if d.Bytes > MaxBytes {
			return errLarge
		}
		return d.validateShape()
	}
	return d.validate()
}

// An older daemon validates every catalog entry at startup. Store new sticker
// encodings as event-bound opaque blobs with a separate MIME attribute so it
// can still open the index. Its event-kind check will refuse just that item.
func (r record) catalogEntry() record {
	if r.EventID != "" && r.Kind == "native_gif" && otherSticker(r.MIME) {
		r.StickerMIME, r.Kind, r.MIME = r.MIME, "file", "application/octet-stream"
	}
	return r
}

func (r record) eventEntry() record {
	if r.StickerMIME != "" {
		r.Kind, r.MIME, r.StickerMIME = "native_gif", r.StickerMIME, ""
	}
	return r
}

func validInboundFormat(f *os.File, item record) bool {
	if item.Kind == "native_gif" && otherSticker(item.MIME) {
		if item.MIME == "image/webp" {
			return validStickerWebP(f, item.Bytes)
		}
		return validFormat(f, "image", item.MIME)
	}
	return validFormat(f, item.Kind, item.MIME)
}

// ValidAttachmentHeader checks the IPC envelope before receiving any bytes.
// The real digest arrives at end of stream and is checked again from disk.
func ValidAttachmentHeader(b model.Binding, a model.Attachment) bool {
	d := incomingDeclaration(b, a)
	d.SHA256 = strings.Repeat("0", 64)
	return a.State == "ready" && d.validateInbound() == nil
}

func mediaInfo(id string, m record) map[string]any {
	return map[string]any{
		"binding": m.Binding, "media_id": "m_" + id, "kind": m.Kind, "bytes": m.Bytes,
		"sha256": m.SHA256, "mime_type": m.MIME, "filename": m.Filename,
		"quality": "original", "expires_at": m.Expires,
	}
}

func checkGrant(src EventSource, client string, b model.Binding, event, kind string) error {
	in, err := src.InboundMedia(client, b, event)
	if err != nil {
		return err
	}
	if in.Kind != kind {
		return model.ErrNotFound
	}
	return nil
}

func (s *Store) eventMedia(w http.ResponseWriter, r *http.Request, src EventSource, client string, b model.Binding, event string) {
	in, err := src.InboundMedia(client, b, event)
	if err != nil {
		serveError(w, r, err)
		return
	}
	switch in.Kind {
	case "image", "native_gif", "file", "video":
	default:
		fail(w, r, 404, "not_found")
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 55*time.Second)
	defer cancel()
	id, item, state, err := s.stage(ctx, src, client, b, event, in)
	if err == nil {
		err = checkGrant(src, client, b, event, in.Kind)
	}
	if err != nil {
		serveError(w, r, err)
		return
	}
	result := map[string]any{"binding": b, "kind": in.Kind}
	if state == "ready" {
		result = mediaInfo(id, item)
	}
	result["event_id"], result["state"] = event, state
	jsonReply(w, 200, result)
}

// Reserve the size read from the authorized peer before staging any bytes.
// A lost response can be retried without re-reading WeChat. No catalog lock
// spans peer I/O.
func (s *Store) stage(ctx context.Context, src EventSource, client string, b model.Binding, event string, in model.Inbound) (string, record, string, error) {
	if !s.staging.TryLock() {
		return "", record{}, "pending", nil
	}
	defer s.staging.Unlock()
	var cachedID string
	var cached record
	err := s.transaction(func(rows index) error {
		if err := s.collect(rows); err != nil {
			return err
		}
		for key, row := range rows {
			if row.Client == client && row.Binding == b && row.EventID == event {
				row = row.eventEntry()
				if row.Kind != in.Kind {
					return model.ErrNotFound
				}
				cachedID, cached = key, row
				return nil
			}
		}
		_, err := s.available(rows)
		return err
	})
	if err != nil {
		return "", record{}, "", err
	}
	if cachedID != "" {
		if cached.Staging {
			return "", record{}, "pending", nil
		}
		return cachedID, cached, "ready", nil
	}
	var nonce [16]byte
	if _, err = rand.Read(nonce[:]); err != nil {
		return "", record{}, "", err
	}
	id := hex.EncodeToString(nonce[:])
	dst := &boundedFile{budget: s.diskBudget}
	dst.reserve = func(a model.Attachment) error {
		d := incomingDeclaration(b, a)
		// Only the final IPC frame carries the actual digest.
		d.SHA256 = strings.Repeat("0", 64)
		if a.State != "ready" || a.Kind != in.Kind {
			return errFormat
		}
		if err := d.validateInbound(); err != nil {
			return err
		}
		return s.transaction(func(rows index) error {
			if err := ctx.Err(); err != nil {
				return err
			}
			if err := s.collect(rows); err != nil {
				return err
			}
			for _, row := range rows {
				if row.Client == client && row.Binding == b && row.EventID == event {
					return model.ErrConflict
				}
			}
			if err := s.capacity(rows, d); err != nil {
				return err
			}
			if _, found := rows[id]; found {
				return errStorage
			}
			f, err := privateFile(s.path(id), os.O_CREATE|os.O_EXCL|os.O_RDWR)
			if err != nil {
				return err
			}
			dst.f = f
			rows[id] = record{declaration: d, Client: client, EventID: event,
				Expires: s.now().UTC().Add(2 * time.Minute), Staging: true}.catalogEntry()
			return s.saveIndex(rows, true)
		})
	}
	keep := false
	defer func() {
		if dst.f == nil {
			return
		}
		_ = dst.f.Close()
		if !keep {
			_ = s.transaction(func(rows index) error {
				if row, found := rows[id]; found && !row.Staging {
					return nil
				}
				if err := os.Remove(s.path(id)); err != nil && !os.IsNotExist(err) {
					return err
				}
				if row, found := rows[id]; found && row.Staging {
					delete(rows, id)
					return s.save(rows)
				}
				return nil
			})
		}
	}()
	a, err := src.FetchMedia(ctx, client, b, event, dst)
	if err != nil {
		return "", record{}, "", err
	}
	if err = ctx.Err(); err != nil {
		return "", record{}, "", err
	}
	switch a.State {
	case "thumbnail", "pending", "unavailable":
		return "", record{}, a.State, nil
	case "too_large":
		return "", record{}, "", errLarge
	case "ready":
	default:
		return "", record{}, "", errFormat
	}
	if dst.f == nil || a.Kind != in.Kind {
		return "", record{}, "", errFormat
	}
	f := dst.f
	item := record{declaration: incomingDeclaration(b, a), Client: client, EventID: event,
		Offset: a.Size, Expires: in.MediaUntil.UTC(), Published: true}
	if !s.now().Before(item.Expires) {
		return "", record{}, "", model.ErrNotFound
	}
	if err = item.validateInbound(); err != nil {
		return "", record{}, "", err
	}
	if err = verify(f, item); err != nil {
		return "", record{}, "", err
	}
	if !validInboundFormat(f, item) {
		return "", record{}, "", errFormat
	}
	if err = f.Sync(); err != nil {
		return "", record{}, "", err
	}
	if err = checkGrant(src, client, b, event, item.Kind); err != nil {
		return "", record{}, "", err
	}
	err = s.transaction(func(rows index) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		row := rows[id].eventEntry()
		d := item.declaration
		d.SHA256 = row.SHA256
		if !row.Staging || row.Client != client || row.EventID != event || d != row.declaration {
			return errStorage
		}
		staged, err := f.Stat()
		if err != nil {
			return err
		}
		current, err := os.Lstat(s.path(id))
		if err != nil || !os.SameFile(staged, current) {
			return errStorage
		}
		rows[id] = item.catalogEntry()
		if err = s.save(rows); err != nil {
			// A directory sync error can occur after the atomic rename.
			// Cleanup below only removes a still-staging entry.
			return err
		}
		keep = true
		return nil
	})
	return id, item, "ready", err
}

type boundedFile struct {
	f         *os.File
	remaining int64
	budget    func() (int64, error)
	reserve   func(model.Attachment) error
}

// ReserveAttachment is called by the authenticated IPC receiver before reading
// any data pieces. Other io.Writer sinks can be used by internal callers.
func (w *boundedFile) ReserveAttachment(a model.Attachment) error {
	if w.f != nil {
		return errFormat
	}
	if err := w.reserve(a); err != nil {
		return err
	}
	w.remaining = a.Size
	return nil
}

func (w *boundedFile) Write(p []byte) (int, error) {
	if int64(len(p)) > w.remaining {
		return 0, errLarge
	}
	if w.f == nil {
		return 0, errStorage
	}
	n, err := writeWithBudget(w.f, w.budget, p)
	w.remaining -= int64(n)
	return n, err
}
