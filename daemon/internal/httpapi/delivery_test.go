package httpapi

import (
	"net/http"
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

func TestDeliveryRequiresNativeScopesAndSeparateAuthority(t *testing.T) {
	const path = "/v1/actions"
	b := &testBackend{}
	h := nativeHandler(t, b, "actions.send", "people.manage", "delivery.send")
	signature := strings.Repeat("a", 64)
	approval := strings.Repeat("b", 64)
	proof := `"delivery":{"channel":"cron","owner_id":"wxid_owner","confirmation":"` + approval +
		`","signature":"` + signature + `"},`
	helper := strings.Replace(goodAction, `"action":`, proof+`"action":`, 1)
	dm := strings.Replace(helper, "filehelper", "wxid_owner", 1)
	room := strings.Replace(helper, `"contact","id":"filehelper"`, `"room","id":"123@chatroom"`, 1)

	for _, handler := range []http.Handler{
		newTestHandler(t, b),
		nativeHandler(t, b, "people.manage", "delivery.send"),
		nativeHandler(t, b, "actions.send", "delivery.send"),
		nativeHandler(t, b, "actions.send", "people.manage"),
	} {
		check(t, handler, request("POST", path, helper), 403, "scope_denied")
	}
	for _, body := range []string{
		goodAction, strings.Replace(goodAction, "filehelper", "wxid_owner", 1),
		strings.Replace(room, proof, "", 1),
		strings.Replace(room, "123@chatroom", "wxid_one", 1),
		strings.Replace(helper, "filehelper", "123@chatroom", 1),
		strings.Replace(dm, `"action":`, `"reply_to_event_id":"event-1","action":`, 1),
		strings.Replace(dm, `"type":"text"`, `"type":"quote"`, 1),
	} {
		check(t, h, request("POST", path, body), 403, "target_denied")
	}
	for _, body := range []string{
		strings.Replace(helper, proof, `"delivery":null,`, 1),
		strings.Replace(helper, proof, `"delivery":{},`, 1),
		strings.Replace(helper, proof, proof+proof, 1),
		strings.Replace(helper, signature, "not-a-signature", 1),
		strings.Replace(helper, "wxid_owner", "bad@chatroom", 1),
		strings.Replace(helper, `"owner_id":`, `"owner_id":"other","owner_id":`, 1),
		strings.Replace(helper, `"channel":`, `"admin":true,"channel":`, 1),
	} {
		check(t, h, request("POST", path, body), 400, "invalid_request")
	}
	if len(b.calls) != 0 {
		t.Fatal("malformed or unauthorized delivery reached submission")
	}
	for _, body := range []string{dm, helper, room} {
		w := check(t, h, request("POST", path, body), 202, "task")
		want := model.Delivery{Channel: "cron", OwnerID: "wxid_owner", Confirmation: approval, Signature: signature}
		if b.lastRequest.Delivery == nil || *b.lastRequest.Delivery != want || b.lastRequest.ReplyToEventID != "" ||
			strings.Contains(w.Body.String(), signature) || strings.Contains(w.Body.String(), approval) {
			t.Fatal("lost delivery proof or exposed a private field")
		}
	}
	b.err = model.ErrForbidden
	check(t, h, request("POST", path, room), 403, "target_denied")
}
