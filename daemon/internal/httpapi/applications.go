package httpapi

import (
	"context"
	"mobileprobe/internal/model"
	"net/http"
)

type applicationsService interface {
	Applications(context.Context, string, model.Binding, model.FriendRequest) (model.FriendResponse, error)
}

func (h *handler) applications(w http.ResponseWriter, r *http.Request, client string, b model.Binding, canWrite bool) {
	var q model.FriendRequest
	if err := DecodeJSON(w, r, &q); err != nil {
		decodeError(w, err)
		return
	}
	if !q.Valid() {
		fail(w, 400, "invalid_request")
		return
	}
	if q.Mode != "scan" && !canWrite {
		fail(w, 403, "scope_denied")
		return
	}
	s, ok := h.backend.(applicationsService)
	if !ok {
		fail(w, 503, "service_not_ready")
		return
	}
	page, err := s.Applications(r.Context(), client, b, q)
	if !favoriteResult(w, b, page.Binding, err) {
		return
	}
	if !page.Valid(q) {
		fail(w, 503, "service_not_ready")
		return
	}
	writeJSON(w, 200, page)
}
