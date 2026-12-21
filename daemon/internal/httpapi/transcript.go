package httpapi

import (
	"context"
	"net/http"

	"mobileprobe/internal/model"
)

type transcriptReader interface {
	Transcript(context.Context, string, model.Binding, string) (model.VoiceTranscript, error)
}

func (h *handler) transcript(w http.ResponseWriter, r *http.Request, client string, b model.Binding, id string) {
	var body struct{}
	if err := DecodeJSON(w, r, &body); err != nil {
		decodeError(w, err)
		return
	}
	reader, ok := h.backend.(transcriptReader)
	if !ok {
		fail(w, 503, "service_not_ready")
		return
	}
	result, err := reader.Transcript(r.Context(), client, b, id)
	if err != nil {
		backendError(w, err)
		return
	}
	if result.Binding != b || result.EventID != id {
		fail(w, 503, "service_not_ready")
		return
	}
	writeJSON(w, 200, result)
}
