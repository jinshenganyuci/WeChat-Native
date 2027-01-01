package httpapi

import (
	"context"
	"mobileprobe/internal/model"
	"strings"
	"testing"
)

type applicationBackend struct{ testBackend }

func (f *applicationBackend) Applications(_ context.Context, c string, b model.Binding, q model.FriendRequest) (model.FriendResponse, error) {
	if c != model.NativeClient || b != binding {
		panic("unpaired")
	}
	r := model.FriendResponse{Binding: b, State: "page"}
	if q.Mode == "approve" {
		r.State = "accepted"
	}
	return r, nil
}
func TestFriendRequestsAPI(t *testing.T) {
	f := &applicationBackend{}
	path := "/v1/friend-requests"
	h := nativeHandler(t, f, "contacts.read", "events.read", "actions.send")
	start := `{"owner_id":"owner","timestamp":123,"signature":"` + strings.Repeat("a", 64) + `",`
	scan := start + `"mode":"scan","after":-1}`
	approve := start + `"mode":"approve","origin_event_id":"` + favEvent + `","row":7,"code":"abcdef0123"}`
	check(t, h, request("POST", path, scan), 200, `"state":"page"`)
	check(t, h, request("POST", path, approve), 200, `"state":"accepted"`)
	check(t, nativeHandler(t, f, "events.read", "contacts.read"), request("POST", path, approve), 403, "scope_denied")
	check(t, nativeHandler(t, f, "contacts.read"), request("POST", path, scan), 403, "scope_denied")
	for _, bad := range []string{start + `"mode":"approve"}`, strings.Replace(approve, `"row"`, `"target":"other","row"`, 1), strings.Replace(approve, "abcdef0123", "ABC", 1), strings.Replace(approve, "approve", "remark", 1)} {
		check(t, h, request("POST", path, bad), 400, "invalid_request")
	}
}
