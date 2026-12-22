package model

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// MentionChannel is the common wire vocabulary. The ledger authenticates the
// paired owner and verifies channel-specific proof for every action.
func (d *Delivery) MentionChannel() bool {
	return d != nil && (d.Channel == "webui" || d.Channel == "owner_dm" || d.Channel == "owner_room" || d.Channel == "cron")
}

// HookSupport follows the live peer. Check it again after a reconnect, even
// for already queued work and read-only recovery of a previously sent action.
type HookSupport struct {
	Phase2           bool
	RoomMention      bool
	RoomMentionBatch bool
}

func (s HookSupport) Supports(r ActionRequest) bool {
	if r.Content.Type != "mention" {
		return s.Phase2 || !RequiresPhase2(r.Content.Type)
	}
	if !s.Phase2 || !s.RoomMention {
		return false
	}
	// A v0.10 hook only understands one member with non-blank body text.
	_, body, _ := strings.Cut(r.Content.Text, "\u2005")
	return s.RoomMentionBatch || (r.Content.MemberIDs == nil && strings.TrimSpace(body) != "" &&
		(r.Delivery == nil || r.Delivery.Channel != "cron"))
}

// ValidRoomMention validates the wire shape. The authenticated hook confirms
// each member and display name against the current group roster in this order.
func ValidRoomMention(target Target, c Content) bool {
	if target.Type != "room" || !ValidRoom(target.ID) || c.Type != "mention" ||
		c.MediaID != "" || c.SHA256 != "" || !utf8.ValidString(c.Text) || utf8.RuneCountInString(c.Text) > 8000 {
		return false
	}
	ids := c.MemberIDs
	if ids == nil {
		ids = []string{c.MemberID}
	} else if c.MemberID != "" || len(ids) < 2 || len(ids) > 512 {
		return false
	}
	seen := make(map[string]bool, len(ids))
	body := c.Text
	for _, id := range ids {
		prefix, rest, ok := strings.Cut(body, "\u2005")
		label, hasAt := strings.CutPrefix(prefix, "@")
		if !ok || !hasAt || !ValidPerson(id) || strings.EqualFold(id, "everyone") || seen[id] || !validMentionLabel(label) {
			return false
		}
		seen[id] = true
		body = rest
	}
	return !strings.ContainsRune(body, '\u2005') && strings.IndexFunc(body, func(r rune) bool {
		return unicode.IsControl(r) && r != '\t' && r != '\r' && r != '\n'
	}) < 0
}

func validMentionLabel(label string) bool {
	if label == "" || strings.TrimSpace(label) != label || utf8.RuneCountInString(label) > 128 ||
		strings.ContainsAny(label, "@＠\u2028\u2029") ||
		strings.IndexFunc(label, func(r rune) bool { return unicode.IsControl(r) || unicode.Is(unicode.Cf, r) }) >= 0 {
		return false
	}
	switch strings.ToLower(label) {
	case "所有人", "全体成员", "everyone", "all":
		return false
	}
	return true
}
