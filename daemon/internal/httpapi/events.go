package httpapi

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"time"

	"mobileprobe/internal/model"
)

func (h *handler) events(w http.ResponseWriter, r *http.Request, client string, b model.Binding, ack bool) {
	if ack {
		var payload struct {
			After *int64 `json:"after"`
		}
		if err := DecodeJSON(w, r, &payload); err != nil {
			decodeError(w, err)
			return
		}
		if payload.After == nil || *payload.After < 0 {
			fail(w, 400, "invalid_request")
			return
		}
		if err := h.backend.Ack(client, b, *payload.After); err != nil {
			h.eventError(w, err, client, b)
			return
		}
		writeJSON(w, 200, map[string]any{"binding": b, "after": *payload.After})
		return
	}
	q, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil || len(q["after"]) != 1 || len(q["limit"]) > 1 || len(q) != 1+len(q["limit"]) {
		fail(w, 400, "invalid_request")
		return
	}
	after, ok := decimal(q.Get("after"))
	if !ok {
		fail(w, 400, "invalid_request")
		return
	}
	limit := int64(50)
	if q.Has("limit") {
		limit, ok = decimal(q.Get("limit"))
		if !ok || limit == 0 || limit > 200 {
			fail(w, 400, "invalid_request")
			return
		}
	}
	page, err := h.backend.Events(client, b, after, int(limit))
	if err != nil {
		h.eventError(w, err, client, b)
		return
	}
	if page.Binding != b {
		fail(w, 409, "binding_mismatch")
		return
	}
	rooms, directQuotes := roomAware(r), single(r.Header, "X-WeChat-Direct-Quotes") == "1"
	if !directQuotes {
		// Never edit the backend's stored event or a shared response slice.
		page.Items = slices.Clone(page.Items)
	}
	for i, event := range page.Items {
		if event.Binding != b {
			fail(w, 409, "binding_mismatch")
			return
		}
		// A pre-room client would interpret the owner's public @ as a
		// default-profile command. Reject the page before exposing any data.
		if event.Type == "message" && (!rooms || !directQuotes) {
			var m model.Inbound
			if json.Unmarshal(event.Data, &m) != nil || (!rooms && m.RoomGrant) {
				backendError(w, model.ErrUnsupported)
				return
			}
			// Clients predating direct quotes reject the whole page on this
			// flag outside a room. Keep the preview, event identity and cursor.
			if !directQuotes && m.QuotedMedia && m.Conversation.Type == "contact" {
				m.QuotedMedia = false
				page.Items[i].Data, err = json.Marshal(m)
				if err != nil {
					backendError(w, err)
					return
				}
			}
		}
	}
	if page.Items == nil {
		page.Items = []model.Event{}
	}
	writeJSON(w, 200, page)
}

func (h *handler) eventError(w http.ResponseWriter, err error, client string, b model.Binding) {
	if !errors.Is(err, model.ErrGap) {
		backendError(w, err)
		return
	}
	bounds, err := h.backend.Range(client, b)
	if err != nil {
		backendError(w, err)
		return
	}
	writeJSON(w, 410, map[string]any{
		"code": "cursor_expired", "retryable": false, "cursor_range": bounds,
	})
}

// SSE hints never advance a cursor or expose message data. Slow or stale
// readers reconnect and page from their last durable acknowledgement.
func (h *handler) stream(w http.ResponseWriter, r *http.Request, client string, b model.Binding) {
	select {
	case h.streams <- struct{}{}:
		defer func() { <-h.streams }()
	default:
		fail(w, 429, "rate_limited")
		return
	}
	bounds, err := h.backend.Range(client, b)
	if err != nil {
		backendError(w, err)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("X-Accel-Buffering", "no")
	controller := http.NewResponseController(w)
	send := func(payload string) bool {
		_ = controller.SetWriteDeadline(time.Now().Add(5 * time.Second))
		defer controller.SetWriteDeadline(time.Time{})
		if _, err := fmt.Fprint(w, payload); err != nil {
			return false
		}
		return controller.Flush() == nil
	}
	hint := func(seq int64) bool {
		return send(fmt.Sprintf("event: hint\ndata: %d\n\n", seq))
	}
	if !hint(bounds.Latest) {
		return
	}
	last := bounds.Latest
	lastSent := time.Now()
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-r.Context().Done():
			return
		case <-ticker.C:
			if _, ok := h.authenticate(r); !ok {
				return
			}
			current, err := h.backend.Range(client, b)
			if err != nil || current.Latest < last {
				return
			}
			if current.Latest != last {
				if !hint(current.Latest) {
					return
				}
				last, lastSent = current.Latest, time.Now()
			} else if time.Since(lastSent) >= 15*time.Second {
				if !send(": heartbeat\n\n") {
					return
				}
				lastSent = time.Now()
			}
		}
	}
}
