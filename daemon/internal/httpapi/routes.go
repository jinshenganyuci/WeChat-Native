package httpapi

import (
	"net/http"
	"regexp"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

type route struct {
	name, scope string
}

var fixed = map[string]route{
	"GET /v1/status":             {"status", "status.read"},
	"GET /v1/capabilities":       {"capabilities", "status.read"},
	"GET /v1/contacts":           {"directory", "contacts.read"},
	"GET /v1/people":             {"people", "people.manage"},
	"PUT /v1/people":             {"replacePeople", "people.manage"},
	"POST /v1/diagnostics/check": {"diagnostics", "diagnostics.read"},
	"POST /v1/actions":           {"submit", "actions.send"},
	"GET /v1/actions/by-key":     {"byKey", "actions.read"},
	"GET /v1/events":             {"events", "events.read"},
	"GET /v1/events/stream":      {"stream", "events.read"},
	"POST /v1/events/ack":        {"ack", "events.read"},
	"POST /v1/uploads":           {"createUpload", "media.write"},
	"POST /v1/friend-requests":   {"friends", "contacts.read"},
	"POST /v1/favorites/query":   {"favoriteQuery", "favorites.read"},
	"POST /v1/favorites":         {"favoriteAdd", "favorites.write"},
}

var resourceID = regexp.MustCompile("^[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,255}$")

// Only recognized routes are delegated. Do not normalize ambiguous paths or
// redirect requests across origins or methods.
func match(r *http.Request) (route, string) {
	path, escaped := r.URL.Path, r.URL.EscapedPath()
	if r.Method == http.MethodGet && strings.HasPrefix(path, "/v1/rooms/") && strings.HasSuffix(path, "/members") {
		id := strings.TrimSuffix(strings.TrimPrefix(path, "/v1/rooms/"), "/members")
		// Some URL builders encode the @ in a room id. Admit exactly these
		// two spellings; never unescape a second time or clean path segments.
		if model.ValidRoom(id) && (escaped == path || escaped == strings.Replace(path, "@", "%40", 1)) {
			return route{"directory", "contacts.read"}, id
		}
		return route{}, ""
	}
	if escaped != path {
		return route{}, ""
	}
	if op, ok := fixed[r.Method+" "+r.URL.Path]; ok {
		return op, ""
	}
	parts := strings.Split(r.URL.Path, "/")
	if (len(parts) != 4 && len(parts) != 5) || parts[0] != "" || parts[1] != "v1" ||
		!resourceID.MatchString(parts[3]) || parts[3] == "by-key" {
		return route{}, ""
	}
	id := parts[3]
	if len(parts) == 4 {
		switch r.Method + " " + parts[2] {
		case "GET actions":
			return route{"get", "actions.read"}, id
		case "GET media", "HEAD media":
			return route{"readMedia", "media.read"}, id
		case "HEAD uploads", "PATCH uploads":
			return route{"writeMedia", "media.write"}, id
		}
	} else if r.Method == http.MethodPost {
		switch parts[2] + "/" + parts[4] {
		case "actions/cancel":
			return route{"cancel", "actions.send"}, id
		case "actions/reconcile":
			return route{"reconcile", "actions.read"}, id
		case "uploads/complete":
			return route{"writeMedia", "media.write"}, id
		case "events/transcript":
			return route{"transcript", "media.read"}, id
		case "events/typing":
			return route{"typing", "actions.send"}, id
		case "events/media":
			return route{"eventMedia", "media.read"}, id
		}
	}
	return route{}, ""
}

type headOnly struct{ http.ResponseWriter }

func (headOnly) Write(p []byte) (int, error) { return len(p), nil }

func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodHead {
		w = headOnly{w}
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	client, ok := h.authenticate(r)
	if !ok {
		fail(w, 401, "unauthenticated")
		return
	}
	op, id := match(r)
	if op.name == "" {
		fail(w, 404, "not_found")
		return
	}
	readEvents := client.ID == model.NativeClient && client.allows("events.read")
	favorite := op.name == "friends" || op.name == "favoriteQuery" || op.name == "favoriteAdd"
	if !client.allows(op.scope) || ((favorite || op.name == "eventMedia" || op.name == "transcript" || op.name == "typing") && !readEvents) {
		fail(w, 403, "scope_denied")
		return
	}
	if (r.URL.RawQuery != "" && op.name != "events" && op.name != "directory") ||
		(r.ContentLength != 0 && !favorite && op.name != "submit" && op.name != "ack" &&
			op.name != "createUpload" && op.name != "replacePeople" && op.name != "transcript" &&
			op.name != "typing" && r.Method != http.MethodPatch) {
		fail(w, 400, "invalid_request")
		return
	}

	status := h.backend.Status()
	switch op.name {
	case "status":
		writeJSON(w, 200, status)
		return
	case "diagnostics":
		issues := []string{}
		if status.Binding == nil {
			issues = append(issues, "identity_unverified")
		}
		if status.Hook != "ready" {
			issues = append(issues, "wechat_not_ready")
		} else if status.PowerLease != "registered" {
			issues = append(issues, "power_lease_unconfirmed")
		}
		writeJSON(w, 200, map[string]any{"checked_at": time.Now().UTC(), "status": status, "issues": issues})
		return
	}
	if status.Binding == nil || !validBinding(*status.Binding) ||
		status.LedgerID != status.Binding.LedgerID || status.InstallationID != status.Binding.InstallationID {
		fail(w, 503, "identity_unverified")
		return
	}
	b := *status.Binding
	if op.name == "submit" || op.name == "createUpload" {
		// These operations have exactly one identity source, in the body.
		if anyBindingHeader(r.Header) {
			fail(w, 400, "invalid_request")
			return
		}
	} else {
		requested, ok := headerBinding(r.Header)
		if !ok {
			fail(w, 400, "invalid_request")
			return
		}
		if !checkBinding(w, requested, b) {
			return
		}
	}

	switch op.name {
	case "capabilities":
		items := h.backend.Capabilities()
		if items == nil {
			items = []model.Capability{}
		}
		writeJSON(w, 200, map[string]any{"binding": b, "items": items})
	case "directory":
		h.directory(w, r, client.ID, b, id)
	case "people", "replacePeople":
		h.people(w, r, client.ID, b)
	case "submit":
		h.submit(w, r, client, b)
	case "get", "byKey", "cancel", "reconcile":
		h.action(w, r, op.name, id, client.ID, b)
	case "events", "ack":
		h.events(w, r, client.ID, b, op.name == "ack")
	case "stream":
		h.stream(w, r, client.ID, b)
	case "transcript":
		h.transcript(w, r, client.ID, b, id)
	case "typing":
		h.typing(w, r, client.ID, b, id)
	case "friends":
		h.applications(w, r, client.ID, b, client.allows("actions.send"))
	case "favoriteQuery", "favoriteAdd":
		h.favorite(w, r, client.ID, b, op.name == "favoriteAdd")
	case "readMedia", "writeMedia", "createUpload", "eventMedia":
		serve := h.media
		if op.name == "eventMedia" || (op.name == "readMedia" && readEvents && h.eventMedia != nil) {
			serve = h.eventMedia
		}
		if serve == nil {
			fail(w, 503, "service_not_ready")
			return
		}
		serve(w, r, client.ID, b)
	default:
		fail(w, 404, "not_found")
	}
}

func checkBinding(w http.ResponseWriter, requested, current model.Binding) bool {
	if !validBinding(requested) {
		fail(w, 400, "invalid_request")
		return false
	}
	if requested.LedgerID != current.LedgerID {
		fail(w, 409, "ledger_mismatch")
		return false
	}
	if requested != current {
		fail(w, 409, "binding_mismatch")
		return false
	}
	return true
}
