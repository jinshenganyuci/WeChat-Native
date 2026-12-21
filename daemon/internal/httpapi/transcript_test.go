package httpapi

import (
	"context"
	"testing"

	"mobileprobe/internal/model"
)

type transcriptTestBackend struct {
	testBackend
	calls   int
	b       model.Binding
	eventID string
	err     error
}

func (b *transcriptTestBackend) Transcript(_ context.Context, client string, binding model.Binding, id string) (model.VoiceTranscript, error) {
	if client != model.NativeClient {
		panic("unexpected caller")
	}
	b.calls++
	b.b, b.eventID = binding, id
	return model.VoiceTranscript{Binding: binding, EventID: id, State: "ready", Text: "中文语音"}, b.err
}

func TestTranscriptRoutePermissionsAndShape(t *testing.T) {
	const path = "/v1/events/voice123/transcript"
	d := &transcriptTestBackend{}
	h := nativeHandler(t, d, "events.read", "media.read")
	for _, scope := range []string{"events.read", "media.read"} {
		h := nativeHandler(t, d, scope)
		check(t, h, request("POST", path, "{}"), 403, "scope_denied")
	}
	legacy := newTestHandler(t, &d.testBackend)
	check(t, legacy, request("POST", path, "{}"), 403, "scope_denied")
	for _, body := range []string{"", "null", `{"local_id":1}`, `{"start_download":true}`} {
		check(t, h, request("POST", path, body), 400, "invalid_request")
	}
	check(t, h, request("POST", path+"?download=true", "{}"), 400, "invalid_request")
	check(t, h, request("GET", path, ""), 404, "not_found")
	stale := request("POST", path, "{}")
	stale.Header.Set("X-Binding-Epoch", "2")
	check(t, h, stale, 409, "binding_mismatch")
	if d.calls != 0 {
		t.Fatal("unauthorized or malformed transcript query reached backend")
	}
	check(t, h, request("POST", path, "{}"), 200, "中文语音")
	if d.calls != 1 || d.eventID != "voice123" || d.b != binding {
		t.Fatal("binding or event mismatch")
	}
	d.err = model.ErrUnsupported
	check(t, h, request("POST", path, "{}"), 422, "unsupported_capability")
	d.err = model.ErrNotFound
	check(t, h, request("POST", path, "{}"), 404, "not_found")
}
