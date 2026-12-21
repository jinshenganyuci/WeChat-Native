package httpapi

import (
	"context"
	"testing"

	"mobileprobe/internal/model"
)

type typingTestBackend struct {
	testBackend
	calls int
	err   error
}

func (b *typingTestBackend) Typing(_ context.Context, client string, got model.Binding, id string, active bool) (model.Typing, error) {
	if client != model.NativeClient || got != binding || id != "message123" {
		panic("unexpected typing origin")
	}
	b.calls++
	return model.Typing{Binding: got, EventID: id, Active: active}, b.err
}

func TestTypingRequiresNativeClientScopesAndBinding(t *testing.T) {
	const path = "/v1/events/message123/typing"
	const on, off = `{"active":true}`, `{"active":false}`
	d := &typingTestBackend{}
	h := nativeHandler(t, d, "events.read", "actions.send")
	for _, scope := range []string{"events.read", "actions.send"} {
		check(t, nativeHandler(t, d, scope), request("POST", path, on), 403, "scope_denied")
	}
	check(t, newTestHandler(t, &d.testBackend), request("POST", path, on), 403, "scope_denied")
	for _, body := range []string{"", "{}", `{"active":null}`, `{"active":1}`,
		`{"active":true,"active":false}`, `{"active":true,"target":"someone"}`} {
		check(t, h, request("POST", path, body), 400, "invalid_request")
	}
	check(t, h, request("POST", path+"?target=someone", on), 400, "invalid_request")
	check(t, h, request("GET", path, ""), 404, "not_found")
	stale := request("POST", path, on)
	stale.Header.Set("X-Binding-Epoch", "2")
	check(t, h, stale, 409, "binding_mismatch")
	if d.calls != 0 {
		t.Fatal("invalid request reached typing backend")
	}
	check(t, h, request("POST", path, on), 200, `"event_id":"message123","active":true`)
	check(t, h, request("POST", path, off), 200, `"event_id":"message123","active":false`)
	d.err = model.ErrUnsupported
	check(t, h, request("POST", path, on), 422, "unsupported_capability")
	d.err = model.ErrOffline
	check(t, h, request("POST", path, on), 503, "wechat_not_ready")
	check(t, nativeHandler(t, &d.testBackend, "events.read", "actions.send"), request("POST", path, on), 404, "not_found")
}
