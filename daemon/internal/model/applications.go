package model

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

type FriendRequest struct {
	Owner     string `json:"owner_id"`
	Stamp     int64  `json:"timestamp"`
	Signature string `json:"signature"`
	Mode      string `json:"mode"`
	Event     string `json:"origin_event_id,omitempty"`
	Code      string `json:"code,omitempty"`
	Row       int64  `json:"row,omitempty"`
	After     int64  `json:"after,omitempty"`
	Remark    string `json:"remark,omitempty"`
}

type FriendItem struct {
	Code    string `json:"code"`
	Row     int64  `json:"row"`
	Created int64  `json:"created"`
	Nick    string `json:"nickname"`
	Message string `json:"message"`
	Scene   int    `json:"scene"`
}

type FriendResponse struct {
	Binding Binding      `json:"binding"`
	State   string       `json:"state"`
	Items   []FriendItem `json:"items,omitempty"`
	After   int64        `json:"after"`
	More    bool         `json:"more,omitempty"`
}

var applicationCode = regexp.MustCompile("^[0-9a-f]{10}$")
var ownerEvent = regexp.MustCompile("^[0-9a-f]{48}$")

func (r FriendRequest) Valid() bool {
	if !ValidPerson(r.Owner) || len(r.Signature) != 64 || r.Stamp < 1 {
		return false
	}
	if r.Mode == "scan" {
		return r.After >= -1 && r.Event == "" && r.Row == 0 && r.Remark == "" && r.Code == ""
	}
	return (r.Mode == "approve" || r.Mode == "remark" && r.Remark != "") && r.Row > 0 && r.After == 0 && ownerEvent.MatchString(r.Event) && applicationCode.MatchString(r.Code) && strings.TrimSpace(r.Remark) == r.Remark && utf8.RuneCountInString(r.Remark) <= 32 && strings.IndexFunc(r.Remark, unicode.IsControl) < 0
}

func (r FriendResponse) Valid(q FriendRequest) bool {
	if q.Mode == "scan" {
		if r.State != "page" || len(r.Items) > 12 || r.After < 0 || r.More && r.After <= q.After {
			return false
		}
		prev := q.After
		for _, i := range r.Items {
			if i.Row <= prev || i.Row > r.After || !applicationCode.MatchString(i.Code) || i.Created <= 0 || len(i.Nick) > 384 || len(i.Message) > 1400 {
				return false
			}
			prev = i.Row
		}
		return true
	}
	if len(r.Items) != 0 || r.After != 0 || r.More {
		return false
	}
	switch r.State {
	case "unknown", "unavailable", "accepted", "stale", "rejected":
		return true
	case "remarked":
		return q.Remark != ""
	}
	return false
}
