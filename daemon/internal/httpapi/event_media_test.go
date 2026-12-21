package httpapi

import (
	"net/http"
	"testing"

	"mobileprobe/internal/model"
)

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
