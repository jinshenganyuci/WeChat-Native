package bridge

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

// Each request belongs to one live, paired connection. Nothing in the queue
// survives replacement of that connection, even a reconnect to the same user.
type directoryCall struct {
	ctx                context.Context
	room, query, after string
	limit              int
	result             chan directoryResult
}

type directoryResult struct {
	page model.DirectoryPage
	err  error
}

// A cursor is a page boundary, scoped to the complete binding and query. Its
// MAC key lives only for this daemon session. Restart pagination on ErrGap.
func (s *Service) pageCursor(b model.Binding, room, query, after string) string {
	mac := hmac.New(sha256.New, s.cursorKey[:])
	payload, _ := json.Marshal([]any{model.NativeClient, b, room, query, after})
	mac.Write(payload)
	return base64.RawURLEncoding.EncodeToString(mac.Sum([]byte(after)))
}

func (s *Service) pageStart(b model.Binding, room, query, cursor string) (string, error) {
	if cursor == "" {
		return "", nil
	}
	if len(cursor) > 256 {
		return "", model.ErrGap
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(cursor)
	if err != nil || len(raw) <= sha256.Size {
		return "", model.ErrGap
	}
	id := string(raw[:len(raw)-sha256.Size])
	if (!model.ValidPerson(id) && !(room == "" && model.ValidRoom(id))) ||
		!hmac.Equal([]byte(cursor), []byte(s.pageCursor(b, room, query, id))) {
		return "", model.ErrGap
	}
	return id, nil
}

func (s *Service) Directory(ctx context.Context, client string, b model.Binding, room, q, cursor string, limit int) (model.DirectoryPage, error) {
	var empty model.DirectoryPage
	if client != model.NativeClient {
		return empty, model.ErrForbidden
	}
	if (room != "" && !model.ValidRoom(room)) || limit < 1 || limit > 200 ||
		!utf8.ValidString(q) || utf8.RuneCountInString(q) > 256 || strings.IndexFunc(q, unicode.IsControl) >= 0 {
		return empty, model.ErrInvalid
	}
	s.mu.Lock()
	p, current, last := s.current, s.bound, s.last
	s.mu.Unlock()
	if b != current {
		return empty, model.ErrBinding
	}
	if p == nil || !p.m3 || time.Since(last) >= 14*time.Second {
		return empty, model.ErrOffline
	}
	after, err := s.pageStart(b, room, q, cursor)
	if err != nil {
		return empty, err
	}
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	call := &directoryCall{ctx: ctx, room: room, query: q, after: after, limit: limit, result: make(chan directoryResult, 1)}
	select {
	case p.directory <- call:
	default:
		return empty, model.ErrFull
	}
	select {
	case <-ctx.Done():
		return empty, model.ErrOffline
	case <-p.done:
		return empty, model.ErrOffline
	case result := <-call.result:
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.bound != b || s.current != p {
			return empty, model.ErrBinding
		}
		return result.page, result.err
	}
}

// A malformed page never reaches the HTTP caller, including partial rows.
// The executor pages using binary username order, returning its last ID as
// next_cursor only when more matching rows exist.
func (p *peer) readPage(call *directoryCall, m message) directoryResult {
	rejected := directoryResult{err: model.ErrOffline}
	var contacts []model.Contact
	if m.Unavailable || json.Unmarshal(m.Items, &contacts) != nil || contacts == nil || len(contacts) > call.limit {
		return rejected
	}
	last, now := call.after, time.Now().UTC()
	for idx := range contacts {
		item := &contacts[idx]
		id := item.Target.ID
		contact := item.Target.Type == "contact" && model.ValidPerson(id) && (call.room != "" || item.IsFriend)
		room := item.Target.Type == "room" && model.ValidRoom(id) && call.room == "" && !item.IsFriend
		if (!contact && !room) || id <= last {
			return rejected
		}
		if item.RoomNickname != "" && (call.room == "" || utf8.RuneCountInString(item.RoomNickname) > 128 ||
			strings.IndexFunc(item.RoomNickname, unicode.IsControl) >= 0) {
			return rejected
		}
		if call.room != "" {
			// Older hooks may return the account's private remark as a display name.
			item.Remark = ""
			item.DisplayName = item.RoomNickname
			if item.DisplayName == "" {
				item.DisplayName = item.Nickname
			}
			if item.DisplayName == "" {
				item.DisplayName = id
			}
		}
		last = id
		item.CachedAt = now
	}
	page := model.DirectoryPage{Binding: p.b, Items: contacts}
	if m.NextCursor != "" {
		if len(contacts) == 0 || m.NextCursor != last {
			return rejected
		}
		page.NextCursor = p.s.pageCursor(p.b, call.room, call.query, last)
	}
	return directoryResult{page: page}
}

func (p *peer) directoryRequest(call *directoryCall) reply {
	p.page = call
	p.lastExtra = true
	return reply{"op": "directory", "binding": p.b, "room": call.room, "q": call.query, "after": call.after, "limit": call.limit}
}
