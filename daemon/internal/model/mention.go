package model

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// ValidRoomMention validates the wire shape. The authenticated hook confirms
// the current group roster, the display name and the clone's real login ID.
func ValidRoomMention(target Target, c Content) bool {
	if target.Type != "room" || !ValidRoom(target.ID) || c.Type != "mention" ||
		!ValidPerson(c.MemberID) || c.MediaID != "" || c.SHA256 != "" ||
		!utf8.ValidString(c.Text) || utf8.RuneCountInString(c.Text) > 8000 {
		return false
	}
	prefix, body, ok := strings.Cut(c.Text, "\u2005")
	label, hasAt := strings.CutPrefix(prefix, "@")
	if !ok || !hasAt || label == "" || strings.TrimSpace(label) != label ||
		utf8.RuneCountInString(label) > 128 || strings.ContainsAny(label, "@＠\u2028\u2029") ||
		strings.TrimSpace(body) == "" || strings.ContainsRune(body, '\u2005') ||
		strings.IndexFunc(label, func(r rune) bool { return unicode.IsControl(r) || unicode.Is(unicode.Cf, r) }) >= 0 ||
		strings.IndexFunc(body, func(r rune) bool {
			return unicode.IsControl(r) && r != '\t' && r != '\r' && r != '\n'
		}) >= 0 {
		return false
	}
	switch strings.ToLower(label) {
	case "所有人", "全体成员", "everyone", "all":
		return false
	}
	return true
}
