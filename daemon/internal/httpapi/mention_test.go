package httpapi

import (
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

func TestMentionActionHTTPVocabulary(t *testing.T) {
	const path = "/v1/actions"
	base := &testBackend{}
	h := nativeHandler(t, base, "actions.send", "people.manage", "delivery.send")
	proof := `"delivery":{"channel":"webui","owner_id":"wxid_owner","confirmation":"` + strings.Repeat("b", 64) +
		`","signature":"` + strings.Repeat("a", 64) + `"},`
	mention := `"type":"mention","text":"@群成员\u2005测试","member_id":"wxid_member"`
	room := strings.Replace(goodAction, `"contact","id":"filehelper"`, `"room","id":"123@chatroom"`, 1)
	r := strings.Replace(room, `"type":"text","text":"hello"`, mention, 1)
	good := strings.Replace(r, `"action":`, proof+`"action":`, 1)
	for _, tc := range []struct {
		from, to string
		status   int
		code     string
	}{
		{proof, `"reply_to_event_id":"old-event",`, 403, "target_denied"},
		{`"action":`, `"reply_to_event_id":"old-event","action":`, 403, "target_denied"},
		{`"channel":"webui"`, `"channel":"unsupported"`, 403, "target_denied"},
		{`"room","id":"123@chatroom"`, `"contact","id":"wxid_member"`, 403, "target_denied"},
		{`"deadline":`, `"offline_policy":"queue_until_deadline","deadline":`, 422, "invalid_content"},
		{`,"member_id":"wxid_member"`, "", 422, "invalid_content"},
		{`"member_id":"wxid_member"`, `"member_id":"notify@all"`, 422, "invalid_content"},
		{`"member_id":"wxid_member"`, `"member_id":""`, 422, "invalid_content"},
		{`"member_id":"wxid_member"`, `"member_id":null`, 400, "invalid_request"},
		{`"member_id":"wxid_member"`, `"member_id":["wxid_member","wxid_other"]`, 400, "invalid_request"},
		{`"type":"mention"`, `"type":"text"`, 422, "invalid_content"},
		{`"text":"@群成员\u2005测试"`, `"text":"@群成员 测试"`, 422, "invalid_content"},
		{`"member_id":`, `"media_id":"","member_id":`, 422, "invalid_content"},
	} {
		r := strings.Replace(good, tc.from, tc.to, 1)
		if r == good {
			t.Fatal("test did not mutate mention request")
		}
		check(t, h, request("POST", path, r), tc.status, tc.code)
	}
	check(t, newTestHandler(t, base), request("POST", path, good), 403, "scope_denied")
	if len(base.calls) != 0 {
		t.Fatal("invalid or unauthorized request reached submission")
	}
	check(t, h, request("POST", path, good), 202, "task")
	if !base.lastRequest.Content.Equal(model.Content{Type: "mention", Text: "@群成员\u2005测试", MemberID: "wxid_member"}) ||
		base.lastRequest.OfflinePolicy != "reject" || base.lastRequest.Target != (model.Target{Type: "room", ID: "123@chatroom"}) {
		t.Fatal("member binding or text lost")
	}
	const ids = `"member_ids":["wxid_member","wxid_other"]`
	batch := strings.Replace(good, `"channel":"webui"`, `"channel":"cron"`, 1)
	batch = strings.Replace(batch, mention, `"type":"mention","text":"@甲\u2005@乙\u2005",`+ids, 1)
	check(t, h, request("POST", path, batch), 202, "task")
	if !base.lastRequest.Content.Equal(model.Content{Type: "mention", Text: "@甲\u2005@乙\u2005", MemberIDs: []string{"wxid_member", "wxid_other"}}) ||
		base.lastRequest.Delivery.Channel != "cron" {
		t.Fatal("cron mention lost ordered members")
	}
	roomEvent := strings.Repeat("c", 48)
	fromRoom := strings.Replace(batch, `"channel":"cron"`, `"channel":"owner_room","origin_event_id":"`+roomEvent+`"`, 1)
	check(t, h, request("POST", path, fromRoom), 202, "task")
	if d := base.lastRequest.Delivery; d == nil || d.Channel != "owner_room" || d.OriginEventID != roomEvent || len(base.lastRequest.Content.MemberIDs) != 2 {
		t.Fatal("owner room mention lost evidence or members")
	}
	for _, malformed := range []string{
		`"member_ids":[]`,
		`"member_ids":["wxid_member"]`,
		`"member_ids":["wxid_member","wxid_member"]`,
		`"member_ids":["wxid_member","notify@all"]`,
		`"member_id":"",` + ids,
		`"member_id":"wxid_member",` + ids,
	} {
		check(t, h, request("POST", path, strings.Replace(batch, ids, malformed, 1)), 422, "invalid_content")
	}
	check(t, h, request("POST", path, strings.Replace(batch, ids, `"member_ids":null`, 1)), 400, "invalid_request")
	check(t, h, request("POST", path, strings.Replace(batch, `"type":"mention"`, `"type":"text"`, 1)), 422, "invalid_content")
	base.err = model.ErrUnsupported
	check(t, h, request("POST", path, good), 422, "unsupported_capability")
}
