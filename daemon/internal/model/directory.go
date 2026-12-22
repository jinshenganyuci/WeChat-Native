package model

import "time"

// Contact is returned only to the authenticated directory reader. A member
// returned by a room lookup need not be a friend or an authorized sender.
type Contact struct {
	Target       Target    `json:"target"`
	Nickname     string    `json:"nickname"`
	RoomNickname string    `json:"room_nickname,omitempty"`
	Remark       string    `json:"remark"`
	DisplayName  string    `json:"display_name,omitempty"`
	IsFriend     bool      `json:"is_friend"`
	CachedAt     time.Time `json:"cached_at"`
}

type DirectoryPage struct {
	Binding    Binding   `json:"binding"`
	Items      []Contact `json:"items"`
	NextCursor string    `json:"next_cursor,omitempty"`
}
