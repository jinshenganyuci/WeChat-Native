package media

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"

	"mobileprobe/internal/httpapi"
	"mobileprobe/internal/model"
)

func jsonReply(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, r *http.Request, status int, code string) {
	retry := status >= 500 || status == http.StatusTooManyRequests
	w.Header().Set("X-Error-Code", code)
	w.Header().Set("X-Retryable", strconv.FormatBool(retry))
	if r.Method == http.MethodHead {
		w.WriteHeader(status)
		return
	}
	jsonReply(w, status, map[string]any{"code": code, "retryable": retry})
}

func serveError(w http.ResponseWriter, r *http.Request, err error) {
	var tooBig *http.MaxBytesError
	switch {
	case errors.Is(err, model.ErrInvalid):
		fail(w, r, 400, "invalid_request")
	case errors.Is(err, model.ErrNotFound):
		fail(w, r, 404, "not_found")
	case errors.Is(err, model.ErrForbidden):
		fail(w, r, 403, "target_denied")
	case errors.Is(err, model.ErrBinding):
		fail(w, r, 409, "binding_mismatch")
	case errors.Is(err, errDigest):
		fail(w, r, 409, "digest_mismatch")
	case errors.Is(err, errLength):
		fail(w, r, 409, "length_mismatch")
	case errors.Is(err, errOffset):
		fail(w, r, 409, "offset_mismatch")
	case errors.Is(err, model.ErrExpired):
		if !strings.HasPrefix(r.URL.Path, "/v1/uploads/") {
			fail(w, r, 410, "media_expired")
		} else {
			fail(w, r, 410, "upload_expired")
		}
	case errors.Is(err, errLarge) || errors.As(err, &tooBig):
		fail(w, r, 413, "payload_too_large")
	case errors.Is(err, errNativeFormat):
		fail(w, r, 422, "invalid_media")
	case errors.Is(err, errFormat), errors.Is(err, model.ErrUnsupported):
		fail(w, r, 422, "invalid_content")
	case errors.Is(err, errCatalogFull):
		fail(w, r, 429, "media_cache_full")
	case errors.Is(err, model.ErrFull) || errors.Is(err, syscall.ENOSPC) || errors.Is(err, syscall.EDQUOT):
		fail(w, r, 507, "insufficient_storage")
	default:
		fail(w, r, 503, "service_not_ready")
	}
}

// Serve runs after the HTTP API has checked client certificate, scope, and
// header binding. Only upload creation carries binding in the request body.
func (s *Store) Serve(w http.ResponseWriter, r *http.Request, client string, b model.Binding) {
	s.serve(w, r, client, b, nil)
}

func (s *Store) serve(w http.ResponseWriter, r *http.Request, client string, b model.Binding, src EventSource) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if !validIdentity(client, b) || r.URL.Path != r.URL.EscapedPath() || r.URL.RawQuery != "" {
		fail(w, r, 400, "invalid_request")
		return
	}
	if path, ok := strings.CutPrefix(r.URL.Path, "/v1/events/"); ok && r.Method == http.MethodPost {
		id, matched := strings.CutSuffix(path, "/media")
		if !matched || !validEventID.MatchString(id) || src == nil || client != model.NativeClient {
			fail(w, r, 404, "not_found")
			return
		}
		if r.ContentLength != 0 {
			fail(w, r, 400, "invalid_request")
			return
		}
		s.eventMedia(w, r, src, client, b, id)
		return
	}
	if r.URL.Path == "/v1/uploads" && r.Method == http.MethodPost {
		var d declaration
		if err := httpapi.DecodeJSON(w, r, &d); err != nil {
			var tooBig *http.MaxBytesError
			if errors.As(err, &tooBig) {
				serveError(w, r, err)
			} else {
				fail(w, r, 400, "invalid_request")
			}
			return
		}
		if d.Binding.LedgerID != b.LedgerID {
			fail(w, r, 409, "ledger_mismatch")
			return
		}
		if d.Binding != b {
			fail(w, r, 409, "binding_mismatch")
			return
		}
		reuse := r.Header.Values("X-Media-Reuse")
		if len(reuse) > 1 || len(reuse) == 1 && reuse[0] != "1" {
			fail(w, r, 400, "invalid_request")
			return
		}
		id, u, err := s.startUpload(client, d, len(reuse) == 1)
		if err != nil {
			if nativeMedia(d.Kind) && errors.Is(err, errFormat) {
				err = errNativeFormat
			}
			serveError(w, r, err)
			return
		}
		jsonReply(w, 201, map[string]any{"binding": b, "upload_id": "u_" + id, "offset": u.Offset, "expires_at": u.Expires})
		return
	}
	if id, ok := strings.CutPrefix(r.URL.Path, "/v1/media/m_"); ok && validID.MatchString(id) && (r.Method == http.MethodHead || r.Method == http.MethodGet) {
		s.download(w, r, id, client, b, src)
		return
	}
	path, ok := strings.CutPrefix(r.URL.Path, "/v1/uploads/u_")
	id, complete := strings.CutSuffix(path, "/complete")
	if !ok || !validID.MatchString(id) {
		fail(w, r, 404, "not_found")
		return
	}
	switch {
	case r.Method == http.MethodPost && complete:
		m, err := s.completeContext(r.Context(), id, client, b)
		if err != nil {
			serveError(w, r, err)
			return
		}
		jsonReply(w, 200, mediaInfo(id, m))
	case r.Method == http.MethodHead && !complete:
		var offset int64
		err := s.transaction(func(rows index) error {
			u, err := s.lookup(rows, id, client, b, false)
			if err != nil {
				return err
			}
			f, err := privateFile(s.path(id), os.O_RDONLY)
			if err != nil {
				return err
			}
			defer f.Close()
			st, err := f.Stat()
			if err != nil {
				return err
			}
			if st.Size() < u.Offset {
				return errLength
			}
			offset = u.Offset
			return nil
		})
		if err != nil {
			serveError(w, r, err)
			return
		}
		w.Header().Set("Upload-Offset", strconv.FormatInt(offset, 10))
		w.WriteHeader(200)
	case r.Method == http.MethodPatch && !complete:
		controller := http.NewResponseController(w)
		// While a PATCH progresses, keep its deadline relative to the last
		// successful read. Resumable transfers still time out on a stalled peer.
		if controller.SetReadDeadline(time.Now().Add(mediaIOTimeout)) == nil {
			r.Body = &mediaBody{ReadCloser: r.Body, controller: controller}
		}
		_ = controller.SetWriteDeadline(time.Time{})
		offset, err := s.appendChunk(r, id, client, b)
		_ = controller.SetWriteDeadline(time.Now().Add(mediaIOTimeout))
		if err != nil {
			serveError(w, r, err)
			return
		}
		w.Header().Set("Upload-Offset", strconv.FormatInt(offset, 10))
		w.WriteHeader(204)
	default:
		fail(w, r, 404, "not_found")
	}
}

const mediaIOTimeout = 2 * time.Minute

type mediaBody struct {
	io.ReadCloser
	controller *http.ResponseController
}

func (r *mediaBody) Read(p []byte) (int, error) {
	_ = r.controller.SetReadDeadline(time.Now().Add(mediaIOTimeout))
	return r.ReadCloser.Read(p)
}

type mediaWriter struct {
	f      *os.File
	budget func() (int64, error)
}

func (w mediaWriter) Write(p []byte) (int, error) {
	return writeWithBudget(w.f, w.budget, p)
}

func (s *Store) appendChunk(r *http.Request, id, client string, b model.Binding) (int64, error) {
	offset, err := strconv.ParseInt(r.Header.Get("Upload-Offset"), 10, 64)
	if err != nil || offset < 0 || strconv.FormatInt(offset, 10) != r.Header.Get("Upload-Offset") ||
		len(r.Header.Values("Upload-Offset")) != 1 || len(r.Header.Values("Content-Type")) != 1 ||
		!strings.EqualFold(r.Header.Get("Content-Type"), "application/octet-stream") || len(r.Header.Values("Content-Encoding")) != 0 {
		return 0, model.ErrInvalid
	}
	var f *os.File
	var remaining int64
	err = s.transaction(func(rows index) error {
		u, err := s.lookup(rows, id, client, b, false)
		if err != nil {
			return err
		}
		if u.Published || offset != u.Offset {
			return errOffset
		}
		remaining = u.Bytes - u.Offset
		if remaining == 0 || r.ContentLength == 0 {
			return errLength
		}
		if r.ContentLength > remaining {
			return errLarge
		}
		f, err = privateFile(s.path(id), os.O_WRONLY)
		if err != nil {
			return err
		}
		// A second uploader must query the committed offset, never append
		// concurrently to an uncommitted range of the same object.
		if err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
			_ = f.Close()
			if errors.Is(err, syscall.EWOULDBLOCK) {
				return errOffset
			}
			return err
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return 0, err
	}
	if st.Size() < offset {
		return 0, errLength
	}
	if st.Size() > offset {
		if err = f.Truncate(offset); err != nil {
			return 0, err
		}
	}
	if _, err = f.Seek(offset, io.SeekStart); err != nil {
		return 0, err
	}
	n, err := io.CopyBuffer(mediaWriter{f, s.diskBudget}, io.LimitReader(r.Body, remaining), make([]byte, 128<<10))
	if err != nil {
		if errors.Is(err, io.ErrUnexpectedEOF) {
			return 0, errLength
		}
		return 0, err
	}
	if n == 0 || (r.ContentLength >= 0 && n != r.ContentLength) {
		return 0, errLength
	}
	if n == remaining {
		var extra [1]byte
		if n, err := io.ReadFull(r.Body, extra[:]); n > 0 {
			return 0, errLarge
		} else if err != io.EOF {
			return 0, errLength
		}
	}
	if err = f.Sync(); err != nil {
		return 0, err
	}
	err = s.transaction(func(rows index) error {
		u, err := s.lookup(rows, id, client, b, false)
		if err != nil {
			return err
		}
		if u.Published || u.Offset != offset {
			return errOffset
		}
		u.Offset += n
		rows[id] = u
		return s.save(rows)
	})
	return offset + n, err
}

func parseRange(raw string, size int64) (start, end int64, status int) {
	text, ok := strings.CutPrefix(raw, "bytes=")
	first, last, dash := strings.Cut(text, "-")
	if !ok || !dash || (first == "" && last == "") {
		return 0, 0, 400
	}
	decimal := func(s string) (int64, bool) {
		for _, c := range s {
			if c < '0' || c > '9' {
				return 0, false
			}
		}
		n, err := strconv.ParseInt(s, 10, 64)
		return n, err == nil
	}
	end = size - 1
	if last != "" {
		value, ok := decimal(last)
		if !ok {
			return 0, 0, 400
		}
		if first == "" {
			if value == 0 {
				return 0, 0, 416
			}
			return max(int64(0), size-value), end, 206
		}
		end = min(end, value)
	}
	start, ok = decimal(first)
	if !ok {
		return 0, 0, 400
	}
	if start > end {
		return 0, 0, 416
	}
	return start, end, 206
}

func (s *Store) download(w http.ResponseWriter, r *http.Request, id, client string, b model.Binding, src EventSource) {
	f, m, err := s.openPublishedContext(r.Context(), id, client, b, src != nil && client == model.NativeClient)
	if err != nil {
		serveError(w, r, err)
		return
	}
	defer f.Close()
	// Validate each range against the live grant. Revoking a person or rotating
	// an account also invalidates a previously issued media_id and ETag.
	if m.EventID != "" {
		if err = checkGrant(src, client, b, m.EventID, m.Kind); err != nil {
			serveError(w, r, err)
			return
		}
	}
	tag := strconv.Quote(m.SHA256)
	start, end, status := int64(0), m.Bytes-1, 200
	rangeHeaders, conditions := r.Header.Values("Range"), r.Header.Values("If-Range")
	if len(rangeHeaders) > 1 || len(conditions) > 1 || (len(conditions) == 1 && conditions[0] == "") {
		fail(w, r, 400, "invalid_range_format")
		return
	}
	if r.Method == http.MethodGet && len(rangeHeaders) == 1 {
		start, end, status = parseRange(rangeHeaders[0], m.Bytes)
		if status == 400 {
			fail(w, r, 400, "invalid_range_format")
			return
		}
		if len(conditions) == 1 && conditions[0] != tag {
			start, end, status = 0, m.Bytes-1, 200
		}
		if status == 416 {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes */%d", m.Bytes))
			fail(w, r, 416, "range_not_satisfiable")
			return
		}
		if status == 206 {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", start, end, m.Bytes))
		}
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Accept-Ranges", "bytes")
	w.Header().Set("Content-Length", strconv.FormatInt(end-start+1, 10))
	w.Header().Set("X-Content-SHA256", m.SHA256)
	w.Header().Set("ETag", tag)
	w.WriteHeader(status)
	if r.Method != http.MethodGet {
		return
	}
	// A client can request a large range over a slow connection. After
	// revocation, stop the stream so a partial body fails the length check.
	out := mediaResponse{ctx: r.Context(), w: w, controller: http.NewResponseController(w)}
	for offset := start; offset <= end; {
		if offset > start && (r.Context().Err() != nil || !s.now().Before(m.Expires) ||
			(m.EventID != "" && checkGrant(src, client, b, m.EventID, m.Kind) != nil)) {
			return
		}
		n := min(int64(1<<20), end-offset+1)
		if written, err := io.Copy(out, io.NewSectionReader(f, offset, n)); err != nil || written != n {
			return
		}
		offset += n
	}
}

type mediaResponse struct {
	ctx        context.Context
	w          io.Writer
	controller *http.ResponseController
}

func (w mediaResponse) Write(p []byte) (int, error) {
	if err := w.ctx.Err(); err != nil {
		return 0, err
	}
	_ = w.controller.SetWriteDeadline(time.Now().Add(mediaIOTimeout))
	return w.w.Write(p)
}
