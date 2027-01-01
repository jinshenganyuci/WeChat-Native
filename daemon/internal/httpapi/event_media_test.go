package httpapi

import (
	"encoding/json"
	"net/http"
	"testing"

	"mobileprobe/internal/model"
)

type directQuoteBackend struct {
	testBackend
	items []model.Event
}

func (b *directQuoteBackend) Events(_ string, current model.Binding, _ int64, _ int) (model.EventPage, error) {
	return model.EventPage{Binding: current, Items: b.items, NextAfter: 2}, nil
}

func TestDirectQuoteNegotiationDoesNotMutateReplaysOrRoomProof(t *testing.T) {
	b := &directQuoteBackend{}
	for i, conversation := range []model.Target{{Type: "contact", ID: "friend"}, {Type: "room", ID: "123@chatroom"}} {
		data, err := json.Marshal(model.Inbound{
			Direction: "incoming", Conversation: conversation, SenderID: "friend",
			Kind: "quote", Text: "请读附件", MessageID: "703", QuotedMedia: true,
			Quoted: &model.Quoted{MessageID: "702", Available: true, Kind: "file"},
		})
		if err != nil {
			t.Fatal(err)
		}
		b.items = append(b.items, model.Event{Type: "message", Binding: binding, Data: data, Seq: int64(i + 1)})
	}
	h := nativeHandler(t, b, "events.read")
	for _, values := range [][]string{nil, {"0"}, {"1", "1"}, {"1"}} {
		r := roomRequest("GET", "/v1/events?after=0", "")
		for _, value := range values {
			r.Header.Add("X-WeChat-Direct-Quotes", value)
		}
		w := check(t, h, r, 200, "请读附件")
		var page model.EventPage
		if json.Unmarshal(w.Body.Bytes(), &page) != nil || len(page.Items) != 2 || page.NextAfter != 2 {
			t.Fatal("changed event stream")
		}
		for i, event := range page.Items {
			var m model.Inbound
			want := i == 1 || len(values) == 1 && values[0] == "1"
			if json.Unmarshal(event.Data, &m) != nil || m.QuotedMedia != want || m.Quoted == nil ||
				m.Quoted.MessageID != "702" || m.Text != "请读附件" || event.Seq != int64(i+1) {
				t.Fatal("incorrect direct quote projection", i, values, m)
			}
		}
	}
}

func TestEventMediaNeedsDedicatedClientAndTwoScopes(t *testing.T) {
	const path = "/v1/events/abc123/media"
	h := newTestHandler(t, &testBackend{})
	weak, strong := 0, 0
	h.media = func(w http.ResponseWriter, r *http.Request, client string, got model.Binding) {
		weak++
		w.WriteHeader(204)
	}
	h.eventMedia = func(w http.ResponseWriter, r *http.Request, client string, got model.Binding) {
		if client != model.NativeClient || got != binding {
			t.Fatal("incorrect event-media identity")
		}
		strong++
		w.WriteHeader(204)
	}
	// The original lab client already had both read scopes, but does not
	// own the native adapter's event stream or cached media.
	check(t, h, request("POST", path, ""), 403, "scope_denied")
	check(t, h, request("GET", "/v1/media/id", ""), 204, "")
	for _, scope := range []string{"events.read", "media.read", "media.write"} {
		h.clients[pin(testRaw)] = Client{ID: model.NativeClient, Scopes: []string{scope}}
		check(t, h, request("POST", path, ""), 403, "scope_denied")
		if scope == "media.read" {
			check(t, h, request("GET", "/v1/media/id", ""), 204, "")
		} else {
			check(t, h, request("GET", "/v1/media/id", ""), 403, "scope_denied")
		}
	}
	h.clients[pin(testRaw)] = Client{ID: model.NativeClient, Scopes: []string{"events.read", "media.read"}}
	check(t, h, request("POST", path, ""), 204, "")
	check(t, h, request("HEAD", "/v1/media/id", ""), 204, "")
	check(t, h, request("GET", "/v1/media/id", ""), 204, "")
	check(t, h, request("POST", path, "{}"), 400, "invalid_request")
	check(t, h, request("POST", path+"?path=hidden", ""), 400, "invalid_request")
	check(t, h, request("POST", "/v1/events/%2fabc/media", ""), 404, "not_found")
	check(t, h, request("GET", path, ""), 404, "not_found")
	req := request("POST", path, "")
	req.Header.Set("X-Binding-Epoch", "2")
	check(t, h, req, 409, "binding_mismatch")
	req.TLS = nil
	check(t, h, req, 401, "unauthenticated")
	if weak != 2 || strong != 3 {
		t.Fatalf("incorrect delegation: base=%d event=%d", weak, strong)
	}
}
