package httpapi

import (
	"net/http"
	"time"

	"mobileprobe/internal/model"
)

// Pointers preserve whether an optional field was present. A text object must
// not carry attachment fields, even empty ones, and vice versa.
type actionBody struct {
	Binding model.Binding `json:"binding"`
	Target  model.Target  `json:"target"`
	Action  string        `json:"action"`
	Content struct {
		Type      string   `json:"type"`
		Text      *string  `json:"text"`
		MediaID   *string  `json:"media_id"`
		SHA256    *string  `json:"sha256"`
		MemberID  *string  `json:"member_id"`
		MemberIDs []string `json:"member_ids"`
	} `json:"content"`
	Deadline          time.Time       `json:"deadline"`
	OfflinePolicy     *string         `json:"offline_policy"`
	DependsOnActionID *string         `json:"depends_on_action_id"`
	ReplyToEventID    *string         `json:"reply_to_event_id"`
	Delivery          *model.Delivery `json:"delivery"`
}

func (h *handler) submit(w http.ResponseWriter, r *http.Request, client Client, b model.Binding) {
	key := single(r.Header, "Idempotency-Key")
	if !keyPattern.MatchString(key) {
		fail(w, 400, "invalid_request")
		return
	}
	var body actionBody
	if err := DecodeJSON(w, r, &body); err != nil {
		decodeError(w, err)
		return
	}
	if !checkBinding(w, body.Binding, b) {
		return
	}
	// The route already requires actions.send. Keep native replies, owner
	// deliveries and the legacy diagnostic client mutually exclusive.
	helper := body.Target == (model.Target{Type: "contact", ID: "filehelper"})
	recipient := (body.Target.Type == "contact" && model.ValidPerson(body.Target.ID)) ||
		(body.Target.Type == "room" && model.ValidRoom(body.Target.ID))
	var allowed bool
	switch {
	case body.Delivery != nil:
		if client.ID != model.NativeClient || !client.allows("people.manage") || !client.allows("delivery.send") {
			fail(w, 403, "scope_denied")
			return
		}
		// The ledger verifies the signed envelope and current authority
		// again before releasing a sending permit.
		d := body.Delivery
		if d.Channel == "" || !model.ValidPerson(d.OwnerID) || !hashPattern.MatchString(d.Signature) {
			fail(w, 400, "invalid_request")
			return
		}
		allowed = (helper || recipient) && body.ReplyToEventID == nil && body.Content.Type != "quote"
	case client.ID == model.NativeClient:
		allowed = client.allows("people.manage") && recipient && body.ReplyToEventID != nil
	default:
		allowed = helper && body.ReplyToEventID == nil && body.Content.Type != "quote"
	}
	if body.Content.Type == "mention" {
		allowed = allowed && body.Delivery.MentionChannel() && body.Target.Type == "room"
	}
	if !allowed {
		fail(w, 403, "target_denied")
		return
	}
	if body.Action != "send" {
		fail(w, 422, "unsupported_capability")
		return
	}
	if body.Deadline.IsZero() {
		fail(w, 400, "invalid_request")
		return
	}
	request := model.ActionRequest{
		Binding: body.Binding, Target: body.Target, Action: body.Action,
		Deadline: body.Deadline.UTC(), OfflinePolicy: "reject", Delivery: body.Delivery,
	}
	if p := body.OfflinePolicy; p != nil {
		if *p != "reject" && *p != "queue_until_deadline" {
			fail(w, 400, "invalid_request")
			return
		}
		request.OfflinePolicy = *p
	}
	if p := body.DependsOnActionID; p != nil {
		if !resourceID.MatchString(*p) {
			fail(w, 400, "invalid_request")
			return
		}
		request.DependsOnActionID = *p
	}
	if p := body.ReplyToEventID; p != nil {
		if !resourceID.MatchString(*p) {
			fail(w, 400, "invalid_request")
			return
		}
		request.ReplyToEventID = *p
	}
	c := body.Content
	request.Content.Type = c.Type
	switch c.Type {
	case "text", "quote":
		if c.Text == nil || *c.Text == "" || c.MediaID != nil || c.SHA256 != nil || c.MemberID != nil || c.MemberIDs != nil ||
			(c.Type == "quote" && body.ReplyToEventID == nil) {
			fail(w, 422, "invalid_content")
			return
		}
		request.Content.Text = *c.Text
	case "mention":
		if c.Text == nil || (c.MemberID == nil) == (c.MemberIDs == nil) || c.MediaID != nil || c.SHA256 != nil || request.OfflinePolicy != "reject" {
			fail(w, 422, "invalid_content")
			return
		}
		request.Content.Text = *c.Text
		if c.MemberID != nil {
			request.Content.MemberID = *c.MemberID
		} else {
			request.Content.MemberIDs = c.MemberIDs
		}
		if !model.ValidRoomMention(request.Target, request.Content) {
			fail(w, 422, "invalid_content")
			return
		}
	case "image", "native_gif", "file", "video":
		if c.Text != nil || c.MemberID != nil || c.MemberIDs != nil || c.MediaID == nil || !resourceID.MatchString(*c.MediaID) ||
			c.SHA256 == nil || !hashPattern.MatchString(*c.SHA256) {
			fail(w, 422, "invalid_content")
			return
		}
		request.Content.MediaID, request.Content.SHA256 = *c.MediaID, *c.SHA256
	default:
		fail(w, 422, "unsupported_capability")
		return
	}
	// The store resolves same-key replays before checking the deadline and
	// readiness. A lost response must remain recoverable even after expiry.
	a, _, err := h.backend.Submit(client.ID, key, request)
	actionResult(w, b, a, err, 202)
}

func (h *handler) action(w http.ResponseWriter, r *http.Request, op, id, client string, b model.Binding) {
	var a model.Action
	var err error
	switch op {
	case "get":
		a, err = h.backend.Get(client, b, id)
	case "byKey":
		key := single(r.Header, "Idempotency-Key")
		if !keyPattern.MatchString(key) {
			fail(w, 400, "invalid_request")
			return
		}
		a, err = h.backend.ByKey(client, b, key)
	case "cancel":
		a, err = h.backend.Cancel(client, b, id)
	case "reconcile":
		a, err = h.backend.Reconcile(client, b, id)
	default:
		fail(w, 404, "not_found")
		return
	}
	actionResult(w, b, a, err, 200)
}

func actionResult(w http.ResponseWriter, b model.Binding, a model.Action, err error, status int) {
	if err != nil {
		backendError(w, err)
		return
	}
	if b != a.Binding || !resourceID.MatchString(a.ActionID) || a.ActionID == "by-key" {
		fail(w, 503, "service_not_ready")
		return
	}
	writeJSON(w, status, a)
}
