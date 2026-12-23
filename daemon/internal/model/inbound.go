package model

import (
	"regexp"
	"strings"
	"time"
)

// NativeClient is the dedicated paired mTLS identity. Do not accept a client
// name from a request body or infer these privileges from general send access.
const NativeClient = "wechat-native"

var userID = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)

func ValidPerson(id string) bool {
	if !userID.MatchString(id) {
		return false
	}
	lower := strings.ToLower(id)
	switch lower {
	case "all", "filehelper", "weixin", "fmessage", "newsapp", "notification_messages", "brandsessionholder", "medianote", "floatbottle", "weixinreminder", "qqmail", "weibo", "message_fold":
		return false
	}
	return !strings.HasPrefix(lower, "gh_")
}

func ValidRoom(id string) bool {
	name, ok := strings.CutSuffix(id, "@chatroom")
	return ok && userID.MatchString(name)
}

// Quoted describes a referenced message. It is never accepted as proof of a
// sender or as a reply or media lookup credential from a remote client.
type Quoted struct {
	MessageID string `json:"message_id"`
	Kind      string `json:"kind"`
	Text      string `json:"text,omitempty"`
	Available bool   `json:"available"`
}

// MentionsSelf is computed by the authenticated local adapter against its
// actual login. Binding.AccountID is opaque, not a WeChat recipient ID.
type Inbound struct {
	LocalID          int64    `json:"local_id,omitempty"`
	MessageID        string   `json:"message_id"`
	Conversation     Target   `json:"conversation"`
	Direction        string   `json:"direction"`
	SenderID         string   `json:"sender_id"`
	Kind             string   `json:"kind"`
	Text             string   `json:"text,omitempty"`
	Quoted           *Quoted  `json:"quoted,omitempty"`
	QuotedMedia      bool     `json:"quoted_media,omitempty"` // Accepted only with the negotiated native capability.
	NativeMentions   []string `json:"native_mentions"`
	MentionsVerified bool     `json:"mentions_verified"`
	MentionsAll      bool     `json:"mentions_all"`
	MentionsSelf     bool     `json:"mentions_self"`
	// OwnerBotQuote is the native server ID of a message sent by this bot
	// which the authenticated owner quoted without an @ mention. It is
	// emitted only by the paired phone after checking the live outbound row.
	// The ledger binds it to Quoted.MessageID and the owner pin.
	OwnerBotQuote string `json:"owner_bot_quote,omitempty"`
	// Assigned by the phone ledger, never the Hook. This message belongs
	// exclusively to the room profile, even if the sender is the owner.
	RoomGrant bool `json:"room_grant,omitempty"`

	// Populated only by the phone ledger on an authorized media lookup.
	MediaUntil time.Time `json:"-"`
}

// VoiceTranscript contains only a native conversion result. It is never an
// attachment and is never published as a second message event.
type VoiceTranscript struct {
	Binding Binding `json:"binding"`
	EventID string  `json:"event_id"`
	State   string  `json:"state"`
	Text    string  `json:"text,omitempty"`
}

// Attachment describes one attempted read of an incoming event. No native
// path or database offset is part of the client-facing description.
type Attachment struct {
	State    string `json:"state"`
	Filename string `json:"filename,omitempty"`
	Kind     string `json:"kind,omitempty"`
	Size     int64  `json:"size,omitempty"`
	SHA256   string `json:"sha256,omitempty"`
	MIME     string `json:"mime,omitempty"`
}
