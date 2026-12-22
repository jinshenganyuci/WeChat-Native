package model

import (
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// FavoriteProof authenticates a structured operation on the current binding.
// Only the original private-event API can omit the complete proof.
type FavoriteProof struct {
	OwnerID   string `json:"owner_id,omitempty"`
	Timestamp int64  `json:"timestamp,omitempty"`
	Signature string `json:"signature,omitempty"`
}

func (p FavoriteProof) valid(origin string) bool {
	if p == (FavoriteProof{}) {
		return favoriteEventID.MatchString(origin)
	}
	return ValidPerson(p.OwnerID) && p.Timestamp > 0 && favoriteSignature.MatchString(p.Signature) &&
		(origin == "" || favoriteEventID.MatchString(origin))
}

type FavoriteQuery struct {
	FavoriteProof
	OriginEventID string `json:"origin_event_id,omitempty"`
	Q             string `json:"q,omitempty"`
	Kind          string `json:"kind,omitempty"`
	Limit         int    `json:"limit,omitempty"`
	Cursor        string `json:"cursor,omitempty"`
	ID            string `json:"id,omitempty"`
}

type FavoriteAdd struct {
	FavoriteProof
	OriginEventID string `json:"origin_event_id,omitempty"`
	Kind          string `json:"kind"`
	Text          string `json:"text,omitempty"`
	URL           string `json:"url,omitempty"`
	Title         string `json:"title,omitempty"`
	SourceEventID string `json:"source_event_id,omitempty"`
}

type FavoriteItem struct {
	ID        string `json:"id"`
	Kind      string `json:"kind"`
	Title     string `json:"title,omitempty"`
	Text      string `json:"text,omitempty"`
	URL       string `json:"url,omitempty"`
	UpdatedMS int64  `json:"updated_ms,omitempty"`
	Synced    bool   `json:"synced"`
}

type FavoritePage struct {
	Binding    Binding        `json:"binding"`
	Items      []FavoriteItem `json:"items"`
	NextCursor string         `json:"next_cursor,omitempty"`
}

type FavoriteReceipt struct {
	Binding Binding `json:"binding"`
	State   string  `json:"state"`
	ID      string  `json:"id,omitempty"`
}

var (
	favoriteEventID   = regexp.MustCompile(`^[a-f0-9]{48}$`)
	favoriteSignature = regexp.MustCompile(`^[a-f0-9]{64}$`)
	favoriteCursor    = regexp.MustCompile(`^[A-Za-z0-9_-]{1,256}$`)
	favoriteKey       = regexp.MustCompile(`^[A-Za-z0-9._~-]{1,128}$`)
)

func FavoriteID(id string) bool {
	n, err := strconv.ParseInt(id, 10, 64)
	return err == nil && n > 0 && strconv.FormatInt(n, 10) == id
}

func FavoriteKey(key string) bool { return favoriteKey.MatchString(key) }

func FavoriteKind(kind string) bool {
	switch kind {
	case "text", "note", "link", "image", "file", "chat", "video", "voice", "other":
		return true
	}
	return false
}

func favoriteText(s string, limit int, multiline bool) bool {
	return utf8.ValidString(s) && utf8.RuneCountInString(s) <= limit &&
		strings.IndexFunc(s, func(r rune) bool {
			if multiline && (r == '\n' || r == '\r' || r == '\t') {
				return false
			}
			return unicode.IsControl(r)
		}) == -1
}

func favoriteURL(s string) bool {
	if len(s) > 2048 || !favoriteText(s, 2048, false) ||
		strings.IndexFunc(s, unicode.IsSpace) >= 0 {
		return false
	}
	u, err := url.Parse(s)
	return err == nil && (u.Scheme == "http" || u.Scheme == "https") &&
		u.Hostname() != "" && u.User == nil
}

func (q FavoriteQuery) Valid() bool {
	if !q.FavoriteProof.valid(q.OriginEventID) {
		return false
	}
	if q.ID != "" {
		return FavoriteID(q.ID) && q.Q == "" && q.Kind == "" && q.Limit == 0 && q.Cursor == ""
	}
	return q.Limit >= 1 && q.Limit <= 20 && (q.Kind == "" || FavoriteKind(q.Kind)) &&
		(q.Q == "" || strings.TrimSpace(q.Q) != "" && favoriteText(q.Q, 128, false)) &&
		(q.Cursor == "" || favoriteCursor.MatchString(q.Cursor))
}

func (a FavoriteAdd) Valid() bool {
	if !a.FavoriteProof.valid(a.OriginEventID) {
		return false
	}
	switch a.Kind {
	case "text", "note":
		return a.URL == "" && a.Title == "" && a.SourceEventID == "" &&
			strings.TrimSpace(a.Text) != "" && favoriteText(a.Text, 4000, true)
	case "link":
		return a.Text == "" && a.SourceEventID == "" && favoriteURL(a.URL) &&
			(a.Title == "" || strings.TrimSpace(a.Title) != "" && favoriteText(a.Title, 200, false))
	case "message":
		return a.Text == "" && a.URL == "" && a.Title == "" && favoriteEventID.MatchString(a.SourceEventID)
	}
	return false
}

func (i FavoriteItem) Valid(detail bool) bool {
	limit := 240
	if detail {
		limit = 4000
	}
	return FavoriteID(i.ID) && FavoriteKind(i.Kind) && i.UpdatedMS >= 0 &&
		favoriteText(i.Title, 200, false) && favoriteText(i.Text, limit, true) &&
		(i.URL == "" || favoriteURL(i.URL))
}

func (r FavoriteReceipt) Valid() bool {
	switch r.State {
	case "synced", "local":
		return FavoriteID(r.ID)
	case "unknown", "unavailable":
		return r.ID == ""
	}
	return false
}
