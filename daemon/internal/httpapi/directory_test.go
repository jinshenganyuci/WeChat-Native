package httpapi

import (
	"context"
	"net/http"
	"net/url"
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

type directoryBackend struct {
	testBackend
	page            model.DirectoryPage
	room, q, cursor string
	limit           int
	people, rooms   []string
}

func (d *directoryBackend) Directory(ctx context.Context, client string, b model.Binding, room, q, cursor string, limit int) (model.DirectoryPage, error) {
	if b != binding || client != model.NativeClient || ctx == nil {
		return model.DirectoryPage{}, model.ErrBinding
	}
	d.calls = append(d.calls, "directory")
	d.room, d.q, d.cursor, d.limit = room, q, cursor, limit
	return d.page, d.err
}

func (d *directoryBackend) Grants(client string, b model.Binding) ([]string, []string, error) {
	if b != binding || client != model.NativeClient {
		return nil, nil, model.ErrBinding
	}
	d.calls = append(d.calls, "get")
	return d.people, d.rooms, d.err
}

func (d *directoryBackend) ReplaceGrants(client string, b model.Binding, ids, rooms []string) error {
	if b != binding || client != model.NativeClient {
		return model.ErrBinding
	}
	d.calls = append(d.calls, "replace")
	if rooms == nil && len(d.rooms) != 0 {
		return model.ErrUnsupported
	}
	if d.err == nil {
		d.people, d.rooms = ids, rooms
	}
	return d.err
}

func nativeHandler(t *testing.T, b model.Backend, scopes ...string) http.Handler {
	t.Helper()
	h, err := New(Config{Backend: b, Clients: map[string]Client{
		pin(testRaw): {ID: model.NativeClient, Scopes: scopes},
	}})
	if err != nil {
		t.Fatal(err)
	}
	return h
}

func TestDirectoryPageAndTrustedBinding(t *testing.T) {
	d := &directoryBackend{page: model.DirectoryPage{Binding: binding, NextCursor: "page-2"}}
	h := nativeHandler(t, d, "contacts.read")
	check(t, h, request("GET", "/v1/contacts", ""), 200, `"items":[]`)
	if d.limit != 50 || d.room != "" || d.q != "" || d.cursor != "" {
		t.Fatal("bad directory defaults")
	}
	for _, path := range []string{"123@chatroom", "123%40chatroom"} {
		w := check(t, h, request("GET", "/v1/rooms/"+path+"/members?q=%E5%BC%A0+%2B&cursor=first&limit=200", ""), 200, `"next_cursor":"page-2"`)
		if d.room != "123@chatroom" || d.limit != 200 || d.q != "张 +" || d.cursor != "first" || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatal("changed query or cacheable response")
		}
	}
	d.page.Binding.Epoch++
	w := check(t, h, request("GET", "/v1/contacts", ""), 409, "binding_mismatch")
	if strings.Contains(w.Body.String(), "page-2") {
		t.Fatal("cross-binding page escaped")
	}
	d.err = model.ErrGap
	check(t, h, request("GET", "/v1/contacts?cursor=expired", ""), 410, "cursor_expired")
	d.err = model.ErrOffline
	check(t, h, request("GET", "/v1/contacts", ""), 503, "wechat_not_ready")
	check(t, nativeHandler(t, &testBackend{}, "contacts.read"), request("GET", "/v1/contacts", ""), 503, "service_not_ready")
}

func TestDirectoryRejectsAmbiguity(t *testing.T) {
	d := &directoryBackend{}
	h := nativeHandler(t, d, "contacts.read")
	for _, q := range []string{"q=", "q=1&q=2", "cursor=", "cursor=a&cursor=b", "q=%00", "q=%ff", "q=%ZZ", "q=foo;limit=1",
		"q=" + url.QueryEscape(strings.Repeat("张", 257)), "cursor=" + strings.Repeat("a", 257), "limit=0", "limit=01", "limit=-1", "limit=201", "limit=1&limit=2", "user=other"} {
		check(t, h, request("GET", "/v1/contacts?"+q, ""), 400, "invalid_request")
	}
	for _, room := range []string{"filehelper", "@chatroom", "123%2540chatroom", "%311@chatroom", "../x@chatroom", "x%2fy@chatroom", "x@chatroom@chatroom"} {
		check(t, h, request("GET", "/v1/rooms/"+room+"/members", ""), 404, "not_found")
	}
	check(t, h, request("GET", "/v1/contacts", "{}"), 400, "invalid_request")
	check(t, h, request("GET", "/v1/people", ""), 403, "scope_denied")
	check(t, h, request("PUT", "/v1/people", `{"people":[]}`), 403, "scope_denied")
	check(t, newTestHandler(t, &d.testBackend), request("GET", "/v1/contacts", ""), 403, "scope_denied")
	r := request("GET", "/v1/rooms/x@chatroom/members", "")
	r.Header.Set("X-Account-Id", "other")
	check(t, h, r, 409, "binding_mismatch")
	if len(d.calls) != 0 {
		t.Fatalf("unexpected backend access %v", d.calls)
	}
}

func TestPeopleReplaceRequiresExplicitCompleteList(t *testing.T) {
	d := &directoryBackend{}
	h := nativeHandler(t, d, "people.manage")
	const path = "/v1/people"
	const grant = `{"people":["wxid_a","wxid_b"]}`
	check(t, h, request("GET", "/v1/contacts", ""), 403, "scope_denied")
	check(t, h, request("POST", "/v1/actions", goodAction), 403, "scope_denied")
	check(t, h, request("GET", path, ""), 200, `"people":[]`)
	check(t, h, request("PUT", path, grant), 200, `"people":["wxid_a","wxid_b"]`)
	d.calls = nil
	for _, bad := range []string{"{}", `{"people":null}`, `{"people":["wxid_a","wxid_a"]}`, `{"people":["123@chatroom"]}`,
		`{"people":["filehelper"]}`, `{"people":[],"people":[]}`, `{"people":[],"binding":{}}`} {
		check(t, h, request("PUT", path, bad), 400, "invalid_request")
	}
	check(t, h, request("PUT", path+"?q=1", grant), 400, "invalid_request")
	r := request("PUT", path, `{"people":[]}`)
	r.Header.Set("X-Binding-Epoch", "2")
	check(t, h, r, 409, "binding_mismatch")
	if len(d.calls) != 0 || len(d.people) != 2 {
		t.Fatal("invalid update reached backend")
	}
	check(t, h, request("PUT", path, `{"people":[]}`), 200, `"people":[]`)
	if len(d.people) != 0 {
		t.Fatal("explicit revocation ignored")
	}
	d.err = model.ErrForbidden
	check(t, h, request("PUT", path, grant), 403, "target_denied")
}

func TestControlledTargetsRequireGrantScopeAndReplyContext(t *testing.T) {
	d := &directoryBackend{}
	h := nativeHandler(t, d, "actions.send", "people.manage")
	legacy := newTestHandler(t, &d.testBackend)
	person := strings.Replace(goodAction, "filehelper", "wxid_one", 1)
	room := strings.Replace(goodAction, `"contact","id":"filehelper"`, `"room","id":"123@chatroom"`, 1)
	reply := strings.Replace(room, `"action":`, `"reply_to_event_id":"event-1","action":`, 1)
	check(t, legacy, request("POST", "/v1/actions", person), 403, "target_denied")
	check(t, legacy, request("POST", "/v1/actions", reply), 403, "target_denied")
	check(t, h, request("POST", "/v1/actions", person), 403, "target_denied")
	check(t, h, request("POST", "/v1/actions", goodAction), 403, "target_denied")
	check(t, h, request("POST", "/v1/actions", room), 403, "target_denied")
	check(t, h, request("POST", "/v1/actions", strings.Replace(reply, "event-1", "bad/id", 1)), 400, "invalid_request")
	if len(d.calls) != 0 {
		t.Fatal("invalid targets dispatched")
	}
	directReply := strings.Replace(person, `"action":`, `"reply_to_event_id":"event-2","action":`, 1)
	check(t, h, request("POST", "/v1/actions", directReply), 202, "task")
	check(t, h, request("POST", "/v1/actions", reply), 202, "task")
	if d.lastRequest.ReplyToEventID != "event-1" || d.lastRequest.Target != (model.Target{Type: "room", ID: "123@chatroom"}) || d.calls[1] != "submit/"+model.NativeClient+"/key" {
		t.Fatal("reply identity changed")
	}
	d.err = model.ErrForbidden
	check(t, h, request("POST", "/v1/actions", reply), 403, "target_denied")
}

func TestQuoteRequiresEventAndRejectsSuppliedNativeIDs(t *testing.T) {
	d := &directoryBackend{}
	h := nativeHandler(t, d, "actions.send", "people.manage")
	helper := strings.Replace(goodAction, `"type":"text"`, `"type":"quote"`, 1)
	contact := strings.Replace(helper, "filehelper", "wxid_one", 1)
	reply := strings.Replace(contact, `"action":`, `"reply_to_event_id":"event-1","action":`, 1)
	check(t, h, request("POST", "/v1/actions", helper), 403, "target_denied")
	check(t, h, request("POST", "/v1/actions", contact), 403, "target_denied")
	check(t, h, request("POST", "/v1/actions", strings.Replace(reply, "wxid_one", "filehelper", 1)), 403, "target_denied")
	for _, field := range []string{`"action":`, `"text":`} {
		bad := strings.Replace(reply, field, `"quote_message_id":"1000",`+field, 1)
		check(t, h, request("POST", "/v1/actions", bad), 400, "invalid_request")
	}
	check(t, h, request("POST", "/v1/actions", strings.Replace(reply, `"text":`, `"media_id":"m1","text":`, 1)), 422, "invalid_content")
	if len(d.calls) != 0 {
		t.Fatal("invalid quote reached backend")
	}
	check(t, h, request("POST", "/v1/actions", reply), 202, "task")
	if d.lastRequest.ReplyToEventID != "event-1" || !d.lastRequest.Content.Equal(model.Content{Type: "quote", Text: "hello"}) {
		t.Fatal("unexpected quote shape")
	}
	for _, kind := range []string{"voice", "video"} {
		payload := `"type":"` + kind + `","media_id":"m_1","sha256":"` + strings.Repeat("a", 64) + `"`
		body := strings.Replace(reply, `"type":"quote","text":"hello"`, payload, 1)
		if kind == "voice" {
			check(t, h, request("POST", "/v1/actions", body), 422, "unsupported_capability")
			continue
		}
		check(t, h, request("POST", "/v1/actions", body), 202, "task")
		if d.lastRequest.Content.Type != kind || d.lastRequest.Content.MediaID != "m_1" {
			t.Fatal("media action kind lost")
		}
	}
}
