package httpapi

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"unicode"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

// The directory and the people grants are different capabilities. In
// particular, browsing a room's members never adds them to the grants.
type directoryReader interface {
	Directory(ctx context.Context, client string, b model.Binding, room, q, cursor string, limit int) (model.DirectoryPage, error)
}

type peopleManager interface {
	Grants(client string, b model.Binding) ([]string, []string, error)
	ReplaceGrants(client string, b model.Binding, people, rooms []string) error
}

func roomAware(r *http.Request) bool {
	return single(r.Header, "X-Wechat-Room-Grants") == "1"
}

func validSearchValue(s string) bool {
	return s != "" && utf8.ValidString(s) && utf8.RuneCountInString(s) <= 256 && strings.IndexFunc(s, unicode.IsControl) < 0
}

func directoryQuery(raw string) (q, cursor string, limit int, ok bool) {
	params, err := url.ParseQuery(raw)
	if err != nil {
		return
	}
	limit = 50
	for key, values := range params {
		if len(values) != 1 || !validSearchValue(values[0]) {
			return
		}
		switch key {
		case "q":
			q = values[0]
		case "cursor":
			cursor = values[0]
		case "limit":
			n, valid := decimal(values[0])
			if !valid || n < 1 || n > 200 {
				return
			}
			limit = int(n)
		default:
			return
		}
	}
	return q, cursor, limit, true
}

func (h *handler) directory(w http.ResponseWriter, r *http.Request, client string, b model.Binding, room string) {
	q, cursor, limit, ok := directoryQuery(r.URL.RawQuery)
	if !ok {
		fail(w, 400, "invalid_request")
		return
	}
	reader, ok := h.backend.(directoryReader)
	if !ok {
		fail(w, 503, "service_not_ready")
		return
	}
	page, err := reader.Directory(r.Context(), client, b, room, q, cursor, limit)
	if errors.Is(err, model.ErrGap) {
		fail(w, 410, "cursor_expired")
		return
	}
	if err != nil {
		backendError(w, err)
		return
	}
	if page.Binding != b {
		fail(w, 409, "binding_mismatch")
		return
	}
	if len(page.Items) > limit || (page.NextCursor != "" && !validSearchValue(page.NextCursor)) {
		fail(w, 503, "service_not_ready")
		return
	}
	if page.Items == nil {
		page.Items = []model.Contact{}
	}
	writeJSON(w, 200, page)
}

func (h *handler) people(w http.ResponseWriter, r *http.Request, client string, b model.Binding) {
	manager, ok := h.backend.(peopleManager)
	if !ok {
		fail(w, 503, "service_not_ready")
		return
	}
	if r.Method == http.MethodPut {
		var body struct {
			People []string `json:"people"`
			Rooms  []string `json:"rooms"`
		}
		// Two independent lists of up to 500 IDs exceed the ordinary 64 KiB
		// control limit when IDs use their full supported length.
		if err := decodeLimitedJSON(w, r, &body, 192<<10); err != nil {
			decodeError(w, err)
			return
		}
		// Only an explicit empty array clears every grant. Never treat a
		// missing field, null or partially decoded list as a revocation.
		if body.People == nil || len(body.People) > 500 || len(body.Rooms) > 500 {
			fail(w, 400, "invalid_request")
			return
		}
		seen := make(map[string]bool, len(body.People))
		for _, id := range body.People {
			if !model.ValidPerson(id) || seen[id] {
				fail(w, 400, "invalid_request")
				return
			}
			seen[id] = true
		}
		for _, room := range body.Rooms {
			if !model.ValidRoom(room) || seen[room] {
				fail(w, 400, "invalid_request")
				return
			}
			seen[room] = true
		}
		if !roomAware(r) {
			if len(body.Rooms) != 0 {
				backendError(w, model.ErrUnsupported)
				return
			}
			// A legacy PUT must never revoke room isolation. The ledger
			// checks this inside the same transaction as the write.
			body.Rooms = nil
		}
		if err := manager.ReplaceGrants(client, b, body.People, body.Rooms); err != nil {
			backendError(w, err)
			return
		}
	}
	people, rooms, err := manager.Grants(client, b)
	if err != nil {
		backendError(w, err)
		return
	}
	if people == nil {
		people = []string{}
	}
	if rooms == nil {
		rooms = []string{}
	}
	writeJSON(w, 200, map[string]any{"binding": b, "people": people, "rooms": rooms})
}
