package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"mobileprobe/internal/model"
)

// The paired client identity and current binding come from TLS and the four
// binding headers. The ledger verifies the owner proof and any inbox events.
type favoriteService interface {
	QueryFavorites(context.Context, string, model.Binding, model.FavoriteQuery) (model.FavoritePage, error)
	AddFavorite(context.Context, string, model.Binding, string, model.FavoriteAdd) (model.FavoriteReceipt, error)
}

// Absent fields have the empty zero value. An explicitly empty field must
// not broaden a query or turn an invalid write into a different operation.
type favoriteField string

func (f *favoriteField) UnmarshalJSON(data []byte) error {
	var value string
	if err := json.Unmarshal(data, &value); err != nil || strings.TrimSpace(value) == "" {
		return model.ErrInvalid
	}
	*f = favoriteField(value)
	return nil
}

// Distinguish a missing proof on a legacy DM request from a partial proof.
type favoriteProofFields struct {
	OwnerID   favoriteField `json:"owner_id"`
	Timestamp *int64        `json:"timestamp"`
	Signature favoriteField `json:"signature"`
}

func (fields favoriteProofFields) proof() (model.FavoriteProof, bool) {
	if fields.Timestamp == nil {
		return model.FavoriteProof{}, fields.OwnerID == "" && fields.Signature == ""
	}
	return model.FavoriteProof{OwnerID: string(fields.OwnerID), Timestamp: *fields.Timestamp,
		Signature: string(fields.Signature)}, *fields.Timestamp > 0
}

func (h *handler) favorite(w http.ResponseWriter, r *http.Request, client string, b model.Binding, add bool) {
	service, ok := h.backend.(favoriteService)
	if !ok {
		fail(w, 503, "service_not_ready")
		return
	}
	if add {
		addFavorite(w, r, service, client, b)
		return
	}
	var body struct {
		favoriteProofFields
		OriginEventID favoriteField `json:"origin_event_id"`
		Q             favoriteField `json:"q"`
		Kind          favoriteField `json:"kind"`
		Limit         *int          `json:"limit"`
		Cursor        favoriteField `json:"cursor"`
		ID            favoriteField `json:"id"`
	}
	if err := DecodeJSON(w, r, &body); err != nil {
		decodeError(w, err)
		return
	}
	proof, valid := body.proof()
	query := model.FavoriteQuery{
		FavoriteProof: proof,
		OriginEventID: string(body.OriginEventID), Q: string(body.Q), Kind: string(body.Kind),
		Cursor: string(body.Cursor), ID: string(body.ID),
	}
	if body.Limit != nil {
		if query.ID != "" || *body.Limit < 1 {
			fail(w, 400, "invalid_request")
			return
		}
		query.Limit = *body.Limit
	} else if query.ID == "" {
		query.Limit = 10
	}
	if !valid || !query.Valid() {
		fail(w, 400, "invalid_request")
		return
	}
	page, err := service.QueryFavorites(r.Context(), client, b, query)
	if !favoriteResult(w, b, page.Binding, err) {
		return
	}
	detail := query.ID != ""
	if (detail && (page.NextCursor != "" || len(page.Items) > 1)) ||
		(!detail && len(page.Items) > query.Limit) {
		fail(w, 503, "service_not_ready")
		return
	}
	for _, item := range page.Items {
		if !item.Valid(detail) || (detail && item.ID != query.ID) || (query.Kind != "" && item.Kind != query.Kind) {
			fail(w, 503, "service_not_ready")
			return
		}
	}
	if page.Items == nil {
		page.Items = []model.FavoriteItem{}
	}
	writeJSON(w, 200, page)
}

func addFavorite(w http.ResponseWriter, r *http.Request, service favoriteService, client string, b model.Binding) {
	key := single(r.Header, "Idempotency-Key")
	if !model.FavoriteKey(key) {
		fail(w, 400, "invalid_request")
		return
	}
	var body struct {
		favoriteProofFields
		OriginEventID favoriteField `json:"origin_event_id"`
		Kind          string        `json:"kind"`
		Text          favoriteField `json:"text"`
		URL           favoriteField `json:"url"`
		Title         favoriteField `json:"title"`
		SourceEventID favoriteField `json:"source_event_id"`
	}
	if err := DecodeJSON(w, r, &body); err != nil {
		decodeError(w, err)
		return
	}
	proof, valid := body.proof()
	input := model.FavoriteAdd{
		FavoriteProof: proof,
		OriginEventID: string(body.OriginEventID), Kind: body.Kind, Text: string(body.Text),
		URL: string(body.URL), Title: string(body.Title), SourceEventID: string(body.SourceEventID),
	}
	if !valid || !input.Valid() {
		fail(w, 400, "invalid_request")
		return
	}
	receipt, err := service.AddFavorite(r.Context(), client, b, key, input)
	if !favoriteResult(w, b, receipt.Binding, err) {
		return
	}
	if !receipt.Valid() {
		fail(w, 503, "service_not_ready")
		return
	}
	writeJSON(w, 200, receipt)
}

func favoriteResult(w http.ResponseWriter, expected, actual model.Binding, err error) bool {
	switch {
	case errors.Is(err, model.ErrGap):
		fail(w, 410, "cursor_expired")
	case errors.Is(err, context.DeadlineExceeded):
		fail(w, 504, "wechat_timeout")
	case err != nil:
		backendError(w, err)
	case expected != actual:
		fail(w, 409, "binding_mismatch")
	default:
		return true
	}
	return false
}
