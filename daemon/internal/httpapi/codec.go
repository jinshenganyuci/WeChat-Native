package httpapi

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

const maxJSONBytes = 64 << 10

var fieldName = regexp.MustCompile("^[a-z][a-z0-9_]*$")

// DecodeJSON is for small control envelopes only. The second pass uses the
// target struct's types, the first rejects ambiguous keys that encoding/json
// would otherwise accept case-insensitively or merge, including nested keys.
func DecodeJSON(w http.ResponseWriter, r *http.Request, dst any) error {
	return decodeLimitedJSON(w, r, dst, maxJSONBytes)
}

func decodeLimitedJSON(w http.ResponseWriter, r *http.Request, dst any, limit int64) error {
	mediaType, params, err := mime.ParseMediaType(single(r.Header, "Content-Type"))
	if err != nil || mediaType != "application/json" || len(r.Header.Values("Content-Encoding")) != 0 {
		return model.ErrInvalid
	}
	for name, value := range params {
		if name != "charset" || !strings.EqualFold(value, "utf-8") {
			return model.ErrInvalid
		}
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, limit))
	if err != nil {
		return err
	}
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || raw[0] != '{' || !utf8.Valid(raw) {
		return model.ErrInvalid
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if !uniqueJSON(d, 0) {
		return model.ErrInvalid
	}
	if _, err := d.Token(); err != io.EOF {
		return model.ErrInvalid
	}
	d = json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	return d.Decode(dst)
}

func uniqueJSON(d *json.Decoder, depth int) bool {
	if depth > 12 {
		return false
	}
	token, err := d.Token()
	if err != nil || token == nil {
		return false
	}
	delim, compound := token.(json.Delim)
	if !compound {
		return true
	}
	seen := make(map[string]bool)
	for d.More() {
		if delim == '{' {
			key, err := d.Token()
			name, ok := key.(string)
			if err != nil || !ok || !fieldName.MatchString(name) || seen[name] {
				return false
			}
			seen[name] = true
		}
		if !uniqueJSON(d, depth+1) {
			return false
		}
	}
	_, err = d.Token()
	return err == nil
}

func single(header http.Header, name string) string {
	vals := header.Values(name)
	if len(vals) != 1 {
		return ""
	}
	return vals[0]
}

func decimal(value string) (int64, bool) {
	n, err := strconv.ParseInt(value, 10, 64)
	return n, err == nil && n >= 0 && strconv.FormatInt(n, 10) == value
}

func validID(id string) bool {
	return len(id) > 0 && len(id) <= 256 && strings.TrimSpace(id) == id &&
		!strings.ContainsAny(id, ",\r\n\x00")
}

func validBinding(b model.Binding) bool {
	return validID(b.LedgerID) && validID(b.InstallationID) && validID(b.AccountID) && b.Epoch > 0
}

func headerBinding(header http.Header) (model.Binding, bool) {
	epoch, ok := decimal(single(header, "X-Binding-Epoch"))
	b := model.Binding{
		LedgerID: single(header, "X-Ledger-Id"), InstallationID: single(header, "X-Installation-Id"),
		AccountID: single(header, "X-Account-Id"), Epoch: epoch,
	}
	return b, ok && validBinding(b)
}

func anyBindingHeader(header http.Header) bool {
	for _, key := range []string{"X-Ledger-Id", "X-Installation-Id", "X-Account-Id", "X-Binding-Epoch"} {
		if len(header.Values(key)) != 0 {
			return true
		}
	}
	return false
}

func writeJSON(w http.ResponseWriter, status int, data any) {
	body, err := json.Marshal(data)
	if err != nil {
		fail(w, 503, "service_not_ready")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = w.Write(body)
}

func fail(w http.ResponseWriter, status int, code string) {
	retry := status == 429 || status == 503 || status == 507
	w.Header().Set("X-Error-Code", code)
	w.Header().Set("X-Retryable", strconv.FormatBool(retry))
	writeJSON(w, status, map[string]any{"code": code, "retryable": retry})
}

func backendError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, model.ErrBinding):
		fail(w, 409, "binding_mismatch")
	case errors.Is(err, model.ErrForbidden):
		fail(w, 403, "target_denied")
	case errors.Is(err, model.ErrConflict):
		fail(w, 409, "idempotency_conflict")
	case errors.Is(err, model.ErrNotFound):
		fail(w, 404, "not_found")
	case errors.Is(err, model.ErrOffline):
		fail(w, 503, "wechat_not_ready")
	case errors.Is(err, model.ErrInvalid):
		fail(w, 400, "invalid_request")
	case errors.Is(err, model.ErrExpired):
		fail(w, 422, "invalid_content")
	case errors.Is(err, model.ErrUnsupported):
		fail(w, 422, "unsupported_capability")
	case errors.Is(err, model.ErrFull):
		fail(w, 429, "queue_full")
	case errors.Is(err, syscall.ENOSPC):
		fail(w, 507, "insufficient_storage")
	default:
		fail(w, 503, "service_not_ready")
	}
}

func decodeError(w http.ResponseWriter, err error) {
	var tooBig *http.MaxBytesError
	if errors.As(err, &tooBig) {
		fail(w, 413, "payload_too_large")
		return
	}
	fail(w, 400, "invalid_request")
}
