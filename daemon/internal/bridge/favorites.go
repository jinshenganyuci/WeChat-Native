package bridge

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"regexp"
	"strconv"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

type favoriteCall struct {
	ctx                    context.Context
	id, client, key, after string
	binding                model.Binding
	query                  model.FavoriteQuery
	add                    model.FavoriteAdd
	result                 chan favoriteResult
}

func (call *favoriteCall) eventIDs() (origin, source string) {
	if call.key != "" {
		return call.add.OriginEventID, call.add.SourceEventID
	}
	return call.query.OriginEventID, ""
}

type favoriteResult struct {
	page    model.FavoritePage
	receipt model.FavoriteReceipt
	err     error
}

type nativeFavoriteRequest struct {
	Mode      string `json:"mode"`
	Q         string `json:"q,omitempty"`
	Kind      string `json:"kind,omitempty"`
	Limit     int    `json:"limit,omitempty"`
	After     string `json:"after,omitempty"`
	ID        string `json:"id,omitempty"`
	Key       string `json:"key,omitempty"`
	Text      string `json:"text,omitempty"`
	URL       string `json:"url,omitempty"`
	Title     string `json:"title,omitempty"`
	Target    string `json:"target,omitempty"`
	SenderID  string `json:"sender_id,omitempty"`
	LocalID   int64  `json:"local_id,omitempty"`
	MessageID string `json:"message_id,omitempty"`
}

// Read the deployment pin separately for each authorization boundary. An
// absent file disables access and rotating the pin revokes queued work.
func (s *Service) ConfigureFavorites(pin func() string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.favoriteOwner = pin
}

func (s *Service) ownerPin() string {
	if s.favoriteOwner == nil {
		return ""
	}
	return s.favoriteOwner()
}

var nativeFavoriteCursor = regexp.MustCompile(`^[0-9]{1,19}:[1-9][0-9]{0,18}$`)

func favoritePosition(cursor string) (updated, id int64, ok bool) {
	if !nativeFavoriteCursor.MatchString(cursor) {
		return 0, 0, false
	}
	left, right, _ := strings.Cut(cursor, ":")
	t, terr := strconv.ParseInt(left, 10, 64)
	i, ierr := strconv.ParseInt(right, 10, 64)
	return t, i, terr == nil && ierr == nil && strconv.FormatInt(t, 10) == left && i > 0
}

func (s *Service) favoriteCursor(b model.Binding, q model.FavoriteQuery, after string) string {
	mac := hmac.New(sha256.New, s.cursorKey[:])
	payload, _ := json.Marshal([]any{"favorites", model.NativeClient, b, q.Q, q.Kind, after})
	mac.Write(payload)
	return base64.RawURLEncoding.EncodeToString(mac.Sum([]byte(after)))
}

func (s *Service) favoriteAfter(b model.Binding, q model.FavoriteQuery) (string, error) {
	if q.Cursor == "" {
		return "", nil
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(q.Cursor)
	if err != nil || len(raw) <= sha256.Size {
		return "", model.ErrGap
	}
	after := string(raw[:len(raw)-sha256.Size])
	if _, _, ok := favoritePosition(after); !ok ||
		!hmac.Equal([]byte(q.Cursor), []byte(s.favoriteCursor(b, q, after))) {
		return "", model.ErrGap
	}
	return after, nil
}

func (s *Service) QueryFavorites(ctx context.Context, client string, b model.Binding, q model.FavoriteQuery) (model.FavoritePage, error) {
	if client != model.NativeClient {
		return model.FavoritePage{}, model.ErrForbidden
	}
	if !q.Valid() {
		return model.FavoritePage{}, model.ErrInvalid
	}
	result, err := s.runFavorite(ctx, &favoriteCall{client: client, binding: b, query: q})
	return result.page, err
}

func (s *Service) AddFavorite(ctx context.Context, client string, b model.Binding, key string, a model.FavoriteAdd) (model.FavoriteReceipt, error) {
	if client != model.NativeClient {
		return model.FavoriteReceipt{}, model.ErrForbidden
	}
	if !a.Valid() || !model.FavoriteKey(key) {
		return model.FavoriteReceipt{}, model.ErrInvalid
	}
	result, err := s.runFavorite(ctx, &favoriteCall{client: client, binding: b, key: key, add: a})
	return result.receipt, err
}

func (s *Service) runFavorite(ctx context.Context, call *favoriteCall) (favoriteResult, error) {
	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	var id [16]byte
	if _, err := rand.Read(id[:]); err != nil {
		return favoriteResult{}, err
	}
	call.id = hex.EncodeToString(id[:])
	call.ctx = ctx
	call.result = make(chan favoriteResult, 1)

	p, err := s.prepareFavorite(call)
	if err != nil {
		return favoriteResult{}, err
	}
	select {
	case <-ctx.Done():
		return favoriteResult{}, ctx.Err()
	case <-p.done:
		return favoriteResult{}, model.ErrOffline
	case result := <-call.result:
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.bound != call.binding || s.current != p {
			return favoriteResult{}, model.ErrBinding
		}
		if ctx.Err() != nil {
			return favoriteResult{}, ctx.Err()
		}
		if result.err != nil {
			return favoriteResult{}, result.err
		}
		origin, source := call.eventIDs()
		if _, err := s.Store.AuthorizeFavorite(call.client, call.binding, s.ownerPin(), origin, source); err != nil {
			return favoriteResult{}, err
		}
		return result, nil
	}
}

func (s *Service) prepareFavorite(call *favoriteCall) (*peer, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if call.ctx.Err() != nil {
		return nil, call.ctx.Err()
	}
	origin, source := call.eventIDs()
	if _, err := s.Store.AuthorizeFavorite(call.client, call.binding, s.ownerPin(), origin, source); err != nil {
		return nil, err
	}
	if s.bound != call.binding {
		return nil, model.ErrBinding
	}
	p := s.current
	if p == nil || time.Since(s.last) >= 14*time.Second {
		return nil, model.ErrOffline
	}
	if p.favorites == nil {
		return nil, model.ErrUnsupported
	}
	var err error
	if call.key == "" {
		call.after, err = s.favoriteAfter(call.binding, call.query)
		if err != nil {
			return nil, err
		}
	}
	select {
	case p.favorites <- call:
		return p, nil
	default:
		return nil, model.ErrFull
	}
}

func (p *peer) requestFavorite(call *favoriteCall) reply {
	s := p.s
	s.mu.Lock()
	defer s.mu.Unlock()
	idle := reply{"op": "idle"}
	if call.ctx.Err() != nil {
		return idle
	}
	if !p.validFavorite(call) {
		call.result <- favoriteResult{err: model.ErrBinding}
		return idle
	}
	pin := s.ownerPin()
	request := nativeFavoriteRequest{}
	if call.key == "" {
		auth, err := s.Store.AuthorizeFavorite(call.client, p.b, pin, call.query.OriginEventID, "")
		if err != nil {
			call.result <- favoriteResult{err: err}
			return idle
		}
		q := call.query
		request = nativeFavoriteRequest{Mode: "query", Q: q.Q, Kind: q.Kind, Limit: q.Limit,
			After: call.after, ID: q.ID, SenderID: auth.Admin}
	} else {
		claim, err := s.Store.ClaimFavorite(call.client, p.b, pin, call.key, call.add)
		if err != nil {
			call.result <- favoriteResult{err: err}
			return idle
		}
		a := call.add
		request = nativeFavoriteRequest{
			Mode: "check", Kind: a.Kind, ID: claim.ID, Key: claim.NativeKey, Text: a.Text, URL: a.URL, Title: a.Title,
			SenderID: claim.Authority.Admin,
		}
		if claim.Add {
			request.Mode = "add"
		}
		if a.Kind == "message" {
			source := claim.Authority.Source
			request.Target, request.LocalID, request.MessageID = source.Conversation.ID, source.LocalID, source.MessageID
		}
	}
	if call.ctx.Err() != nil {
		// The write claim stays consumed even if the caller cancels here.
		return idle
	}
	p.favorite = call
	p.lastExtra = true
	return reply{"op": "favorites", "binding": p.b, "id": call.id, "request": request}
}

// The service lock serializes the native operation with peer replacement and
// authorization changes. Each in-flight result belongs to one exact request.
func (p *peer) validFavorite(call *favoriteCall) bool {
	return p.favorites != nil && p.s.current == p && p.s.bound == p.b &&
		p.b == call.binding && call.client == model.NativeClient
}

func (p *peer) completeFavorite(m message) (reply, error) {
	call := p.favorite
	p.favorite = nil
	if call == nil || m.Op != "favorites" || m.ID != call.id || !p.validFavorite(call) {
		if call != nil {
			call.result <- favoriteResult{err: model.ErrOffline}
		}
		return nil, model.ErrInvalid
	}
	if call.ctx.Err() != nil {
		return reply{"op": "denied"}, nil
	}
	result := p.readFavorite(call, m.Result)
	call.result <- result
	if result.err != nil {
		return reply{"op": "denied"}, nil
	}
	return reply{"op": "recorded"}, nil
}

func decodeFavoriteResult(data json.RawMessage, target any) bool {
	if len(data) == 0 || data[0] != '{' {
		return false
	}
	d := json.NewDecoder(bytes.NewReader(data))
	d.DisallowUnknownFields()
	return d.Decode(target) == nil && d.Decode(new(any)) == io.EOF
}

func (p *peer) readFavorite(call *favoriteCall, data json.RawMessage) favoriteResult {
	rejected := favoriteResult{err: model.ErrOffline}
	s := p.s
	pin := s.ownerPin()
	if call.key != "" {
		var native struct {
			State string `json:"state"`
			ID    string `json:"id"`
		}
		if !decodeFavoriteResult(data, &native) {
			return rejected
		}
		receipt := model.FavoriteReceipt{Binding: p.b, State: native.State, ID: native.ID}
		if !receipt.Valid() {
			return rejected
		}
		r, err := s.Store.RecordFavorite(call.client, p.b, pin, call.key, call.add, receipt)
		return favoriteResult{receipt: r, err: err}
	}
	if _, err := s.Store.AuthorizeFavorite(call.client, p.b, pin, call.query.OriginEventID, ""); err != nil {
		return favoriteResult{err: err}
	}
	var native struct {
		Items []struct {
			ID        string `json:"id"`
			Kind      string `json:"kind"`
			Title     string `json:"title"`
			Text      string `json:"text"`
			URL       string `json:"url"`
			UpdatedMS int64  `json:"updated_ms"`
			Synced    *bool  `json:"synced"`
		} `json:"items"`
		NextCursor string `json:"next_cursor"`
	}
	q := call.query
	limit := q.Limit
	if q.ID != "" {
		limit = 1
	}
	if !decodeFavoriteResult(data, &native) || native.Items == nil || len(native.Items) > limit {
		return rejected
	}
	page := model.FavoritePage{Binding: p.b, Items: make([]model.FavoriteItem, 0, len(native.Items))}
	seen := make(map[string]bool, len(native.Items))
	for _, i := range native.Items {
		if i.Synced == nil || seen[i.ID] || (q.ID != "" && i.ID != q.ID) || (q.Kind != "" && i.Kind != q.Kind) {
			return rejected
		}
		item := model.FavoriteItem{ID: i.ID, Kind: i.Kind, Title: i.Title, Text: i.Text, URL: i.URL, UpdatedMS: i.UpdatedMS, Synced: *i.Synced}
		if !item.Valid(q.ID != "") {
			return rejected
		}
		seen[i.ID] = true
		page.Items = append(page.Items, item)
	}
	if native.NextCursor != "" {
		t, i, ok := favoritePosition(native.NextCursor)
		prevT, prevI, hasPrev := favoritePosition(call.after)
		if q.ID != "" || !ok || hasPrev && (t > prevT || t == prevT && i >= prevI) {
			return rejected
		}
		page.NextCursor = s.favoriteCursor(p.b, q, native.NextCursor)
	}
	return favoriteResult{page: page}
}
