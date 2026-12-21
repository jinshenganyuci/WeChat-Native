package model

import (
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
		"群内名称", "@\u2005你好", "@@群内名称\u2005你好", "@群内名称\u2005\n\t", "@ 群内名称\u2005你好",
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
