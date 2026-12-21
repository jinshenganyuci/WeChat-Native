package httpapi

import (
	"context"
	"net/http"

	"mobileprobe/internal/model"
)

type typingSender interface {
	Typing(context.Context, string, model.Binding, string, bool) (model.Typing, error)
}

func (h *handler) typing(w http.ResponseWriter, r *http.Request, client string, b model.Binding, id string) {
	var body struct {
		Active *bool `json:"active"`
	}
	if err := DecodeJSON(w, r, &body); err != nil {
		decodeError(w, err)
		return
	}
	if body.Active == nil {
		fail(w, 400, "invalid_request")
		return
	}
	sender, ok := h.backend.(typingSender)
	if !ok {
		fail(w, 404, "not_found")
		return
	}
	result, err := sender.Typing(r.Context(), client, b, id, *body.Active)
	if err != nil {
		backendError(w, err)
		return
	}
	if result.Binding != b || result.EventID != id || result.Active != *body.Active {
		fail(w, 503, "service_not_ready")
		return
	}
	writeJSON(w, 200, result)
}
