package model

import (
	"strconv"
	"strings"
	"testing"
)

func TestValidRoomMentionWireShape(t *testing.T) {
	room := Target{Type: "room", ID: "123@chatroom"}
	good := Content{Type: "mention", MemberID: "wxid_member", Text: "@群内名称\u2005一行\n第二行\t另一列\r\n结束"}
	if !ValidRoomMention(room, good) || ValidRoomMention(Target{Type: "contact", ID: "wxid_member"}, good) || good.HasMedia() {
		t.Fatal("incorrect mention or room classification")
	}
	for _, body := range []string{
		"群内名称", "@\u2005你好", "@@群内名称\u2005你好", "@ 群内名称\u2005你好",
		"@群内名称 \u2005你好", "@群内\u2028名称\u2005你好", "@群内\u202e名称\u2005你好", "@群内\x7f名称\u2005你好",
		"@所有人\u2005你好", "@全体成员\u2005你好", "@eVeRyOnE\u2005你好", "@ALL\u2005你好",
		"@群内名称\u2005@其他成员\u2005多目标", "@群内名称\u2005含\x00正文", "@群内名称\u2005含\xff正文",
		"@" + strings.Repeat("人", 129) + "\u2005正文", "@群内名称\u2005" + strings.Repeat("文", 8000),
	} {
		part := good
		part.Text = body
		if ValidRoomMention(room, part) {
			t.Errorf("accepted malformed mention of %d bytes", len(body))
		}
	}
	for _, id := range []string{"", "all", "notify@all", "filehelper", "gh_official", "second,third", "123@chatroom", "xx\nxx", strings.Repeat("x", 129)} {
		part := good
		part.MemberID = id
		if ValidRoomMention(room, part) {
			t.Errorf("accepted an invalid member %q", id)
		}
	}
}

func TestMentionListAndStandaloneReminder(t *testing.T) {
	room := Target{Type: "room", ID: "123@chatroom"}
	good := Content{Type: "mention", MemberIDs: []string{"wxid_a", "wxid_b"}, Text: "@甲\u2005@乙\u2005"}
	single := Content{Type: "mention", MemberID: "wxid_a", Text: "@甲\u2005"}
	for _, c := range []Content{single, good} {
		for _, suffix := range []string{"", "\n\t", "群消息正文 @不是原生提及"} {
			part := c
			part.Text += suffix
			if !ValidRoomMention(room, part) {
				t.Fatal("valid reminder rejected")
			}
		}
	}
	for _, mutate := range []func(*Content){
		func(c *Content) { c.MemberID = "wxid_a" },
		func(c *Content) { c.MemberIDs = []string{} },
		func(c *Content) { c.MemberIDs = []string{"wxid_a"} },
		func(c *Content) { c.MemberIDs = []string{"wxid_a", "wxid_a"} },
		func(c *Content) { c.MemberIDs = []string{"wxid_a", "all"} },
		func(c *Content) { c.MemberIDs = []string{"wxid_a", "wxid_b\nextra"} },
		func(c *Content) { c.Text = "@甲\u2005少一个" },
		func(c *Content) { c.Text = "@甲\u2005@所有人\u2005" },
		func(c *Content) { c.Text += "@丙\u2005多一个" },
		func(c *Content) { c.MediaID = "m_1" },
	} {
		part := good
		mutate(&part)
		if ValidRoomMention(room, part) {
			t.Fatal("malformed mention accepted", part)
		}
	}
	many := Content{Type: "mention"}
	for i := 1; i <= 513; i++ {
		many.MemberIDs = append(many.MemberIDs, "wxid_"+strconv.Itoa(i))
		many.Text += "@同名\u2005"
		if i >= 512 && ValidRoomMention(room, many) != (i == 512) {
			t.Fatal("incorrect native member limit", i)
		}
	}
}

func TestMentionHookCompatibility(t *testing.T) {
	legacy := HookSupport{Phase2: true, RoomMention: true}
	current := HookSupport{Phase2: true, RoomMention: true, RoomMentionBatch: true}
	r := ActionRequest{Content: Content{Type: "mention", MemberID: "wxid_a", Text: "@甲\u2005通知"}, Delivery: &Delivery{Channel: "webui"}}
	if !legacy.Supports(r) || !current.Supports(r) {
		t.Fatal("single mention is backward compatible")
	}
	r.Delivery.Channel = "cron"
	if legacy.Supports(r) || !current.Supports(r) {
		t.Fatal("cron must be negotiated")
	}
	r.Delivery.Channel, r.Content.Text = "webui", "@甲\u2005"
	if legacy.Supports(r) || !current.Supports(r) {
		t.Fatal("standalone reminder must be negotiated")
	}
	r.Content = Content{Type: "mention", MemberIDs: []string{"wxid_a", "wxid_b"}, Text: "@甲\u2005@乙\u2005通知"}
	if legacy.Supports(r) || !current.Supports(r) {
		t.Fatal("multi-member reminder must be negotiated")
	}
}
