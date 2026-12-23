package httpapi

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

func roomRequest(method, path, body string) *http.Request {
	r := request(method, path, body)
	r.Header.Set("X-Wechat-Room-Grants", "1")
	return r
}

func TestGrantBothDimensionsAndRejectLegacyReplacement(t *testing.T) {
	d := &directoryBackend{}
	h := nativeHandler(t, d, "people.manage")
	const path = "/v1/people"
	const grant = `{"people":["admin"],"rooms":["123@chatroom","second@chatroom"]}`
	check(t, h, request("GET", path, ""), 200, `"rooms":[]`)
	check(t, h, request("PUT", path, grant), 422, "unsupported_capability")
	check(t, h, roomRequest("PUT", path, grant), 200, `"rooms":["123@chatroom","second@chatroom"]`)
	check(t, h, request("GET", path, ""), 200, `"people":["admin"]`)
	for _, bad := range []string{`{"rooms":[]}`, `{"people":[],"rooms":null}`, `{"people":[],"rooms":["abc"]}`,
		`{"people":[],"rooms":["@chatroom"]}`, `{"people":[],"rooms":["dup@chatroom","dup@chatroom"]}`,
		`{"people":[],"rooms":[],"rooms":[]}`, `{"people":[],"rooms":["foo/bar@chatroom"]}`} {
		check(t, h, roomRequest("PUT", path, bad), 400, "invalid_request")
	}
	check(t, h, request("PUT", path, `{"people":[]}`), 422, "unsupported_capability")
	check(t, h, roomRequest("PUT", path, `{"people":[]}`), 422, "unsupported_capability")
	check(t, h, request("PUT", path, `{"people":[],"rooms":[]}`), 422, "unsupported_capability")
	if len(d.rooms) != 2 || len(d.people) != 1 {
		t.Fatal("invalid update changed existing grants")
	}
	check(t, h, roomRequest("PUT", path, `{"people":["admin"],"rooms":[]}`), 200, `"rooms":[]`)
	if len(d.people) != 1 || len(d.rooms) != 0 {
		t.Fatal("room revocation disturbed the administrator")
	}
}

func TestGrantDimensionsHaveIndependentCapacity(t *testing.T) {
	d := &directoryBackend{}
	h := nativeHandler(t, d, "people.manage")
	var people, rooms []string
	for i := 0; i < 500; i++ {
		id := strings.Repeat("x", 125) + fmt.Sprintf("%03d", i)
		people, rooms = append(people, id), append(rooms, id+"@chatroom")
	}
	put := func(p, g []string) *http.Request {
		body, err := json.Marshal(map[string][]string{"people": p, "rooms": g})
		if err != nil {
			t.Fatal(err)
		}
		return roomRequest("PUT", "/v1/people", string(body))
	}
	check(t, h, put(people, rooms), 200, `"rooms":[`)
	check(t, h, put(append(people, "extra"), rooms), 400, "invalid_request")
	check(t, h, put(people, append(rooms, "extra@chatroom")), 400, "invalid_request")
	check(t, h, roomRequest("PUT", "/v1/people", strings.Repeat("x", (192<<10)+1)), 413, "payload_too_large")
	if len(d.people) != 500 || len(d.rooms) != 500 {
		t.Fatal("partial update")
	}
}

type roomPageBackend struct{ testBackend }

func (d *roomPageBackend) Events(client string, b model.Binding, after int64, limit int) (model.EventPage, error) {
	return model.EventPage{Binding: b, Items: []model.Event{
		{Type: "message", Binding: b, Data: json.RawMessage(`{"text":"private"}`)},
		{Type: "message", Binding: b, Data: json.RawMessage(`{"room_grant":true,"text":"public"}`)},
	}}, nil
}

func TestLegacyClientNeverSeesPublicOwnerTurn(t *testing.T) {
	h := nativeHandler(t, &roomPageBackend{}, "events.read")
	const path = "/v1/events?after=0"
	for _, values := range [][]string{nil, {"0"}, {"1", "1"}} {
		r := request("GET", path, "")
		for _, value := range values {
			r.Header.Add("X-Wechat-Room-Grants", value)
		}
		w := check(t, h, r, 422, "unsupported_capability")
		if strings.Contains(w.Body.String(), "public") || strings.Contains(w.Body.String(), "private") {
			t.Fatal("mixed page exposed before profile negotiation")
		}
	}
	check(t, h, roomRequest("GET", path, ""), 200, `"room_grant":true`)
}
