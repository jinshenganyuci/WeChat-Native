package ledger

import (
	"bytes"
	"encoding/hex"
	"errors"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func deliveryRequest(b model.Binding, channel, target string) model.ActionRequest {
	r := request(b)
	r.Deadline = r.Deadline.Truncate(time.Second)
	r.OfflinePolicy = "queue_until_deadline"
	r.Target.ID = target
	if model.ValidRoom(target) {
		r.Target.Type = "room"
	}
	r.Delivery = &model.Delivery{Channel: channel, OwnerID: "friend"}
	if channel == "cron" {
		r.Delivery.Confirmation = strings.Repeat("b", 64)
	}
	return r
}

func signDelivery(key string, r model.ActionRequest) model.ActionRequest {
	d := *r.Delivery
	d.Signature = deliveryMAC(bytes.Repeat([]byte{0xa1}, 32), key, r)
	r.Delivery = &d
	return r
}

func testDeliveryPolicy(s *Store, b model.Binding) *DeliveryPolicy {
	p := &DeliveryPolicy{OwnerPin: FavoriteOwner(b, "friend"), KeyHex: strings.Repeat("a1", 32)}
	s.ConfigureDelivery(func() DeliveryPolicy { return *p })
	return p
}

func TestDeliveryCanonicalMAC(t *testing.T) {
	b := model.Binding{LedgerID: "ledger", InstallationID: "install", AccountID: "account", Epoch: 3}
	r := deliveryRequest(b, "cron", "123@chatroom")
	r.Content.Text = "测试\nhello"
	r.Delivery.OwnerID = "wxid_owner"
	r.Deadline = time.Unix(1800000000, 0).UTC()
	if signDelivery("part-1", r).Delivery.Signature != "5b4f1f39db05bb6863e893ec9f748ebbfdbb910024099f96996a5ff9a5e6d7a9" {
		t.Fatal("not interoperable with Python signer")
	}
}

func TestDeliverySandboxAndNoUnsignedProactive(t *testing.T) {
	s, b, _ := setup(t)
	events := favoriteEvents(t, s, b)
	policy := testDeliveryPolicy(s, b)
	for _, id := range []string{"friend", "second", "filehelper", "123@chatroom"} {
		r := deliveryRequest(b, "cron", id)
		r.Delivery = nil
		denied(t, s, native, r)
	}
	// The diagnostic credential can reach only filehelper without a proof.
	mustSubmit(t, s, "diagnostic", request(b))
	for _, id := range []string{"second", "123@chatroom", "other"} {
		r := deliveryRequest(b, "cron", id)
		denied(t, s, native, signDelivery("denied", r))
		r.Delivery = nil
		if id == "123@chatroom" {
			r.ReplyToEventID = events[2].EventID
		} else {
			r.ReplyToEventID = events[1].EventID
		}
		denied(t, s, native, r)
	}
	for _, channel := range []string{"cron", "owner_dm", "webui"} {
		for _, id := range []string{"friend", "filehelper"} {
			r := deliveryRequest(b, channel, id)
			if channel == "owner_dm" {
				r.Delivery.OriginEventID = events[0].EventID
			}
			key := channel + "-" + id
			submitReply(t, s, key, signDelivery(key, r))
		}
	}
	policy.KeyHex = ""
	denied(t, s, native, signDelivery("denied", deliveryRequest(b, "cron", "friend")))
	policy.KeyHex = strings.Repeat("a1", 32)
	policy.OwnerPin = FavoriteOwner(b, "second")
	denied(t, s, native, signDelivery("denied", deliveryRequest(b, "cron", "filehelper")))
	s.ConfigureDelivery(nil)
	denied(t, s, native, signDelivery("denied", deliveryRequest(b, "webui", "friend")))
}

func TestProactiveOptInAlsoCoversOnlyVerifiedOwnerRoomReplies(t *testing.T) {
	s, b, _ := setup(t)
	events := favoriteEvents(t, s, b)
	p := testDeliveryPolicy(s, b)
	p.AllowProactiveExternal = true
	r := deliveryRequest(b, "webui", "123@chatroom")
	denied(t, s, native, signDelivery("denied", r))
	r.Delivery.Confirmation = strings.Repeat("a", 64)
	a := submitReply(t, s, "authorized-gui", signDelivery("authorized-gui", r))
	r.Delivery = nil
	r.ReplyToEventID = events[2].EventID
	reply := submitReply(t, s, "owner-reply", r)
	r.Target.ID = "unrelated@chatroom"
	denied(t, s, native, r)
	r.Target.ID = "123@chatroom"
	_, _, gen, err := s.Inbox(b)
	if err != nil {
		t.Fatal(err)
	}
	other := roomQuestion("105")
	other.SenderID, other.LocalID = "second", 5
	if err := s.AcceptInbox(b, 4, gen, 5, []model.Inbound{other}); err != nil {
		t.Fatal(err)
	}
	stream, err := s.Range(native, b)
	if err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, stream.Latest-1, 1)
	if err != nil || len(page.Items) != 1 || page.Items[0].Type != "message" {
		t.Fatal("missing non-owner group message", err)
	}
	r.ReplyToEventID = page.Items[0].EventID
	denied(t, s, native, r)
	r.Target = model.Target{Type: "contact", ID: "second"}
	r.ReplyToEventID = events[1].EventID
	denied(t, s, native, r)
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	p.AllowProactiveExternal = false
	if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("revocation was not checked at permit", err)
	}
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("unpermitted room reply survived proactive revocation", err)
	}
	if got, err := s.Get(native, b, reply.ActionID); err != nil || got.State != "cancelled" || got.ReasonCode != "target_denied" {
		t.Fatal("revoked permission left an actionable room reply", err)
	}
}

func TestDeliverySignedFieldsAndPrivateOrigins(t *testing.T) {
	s, b, _ := setup(t)
	events := favoriteEvents(t, s, b)
	p := testDeliveryPolicy(s, b)
	p.AllowExternal = true
	r := deliveryRequest(b, "owner_dm", "friend")
	r.Delivery.OriginEventID = events[0].EventID
	good := signDelivery("denied", r)
	denied(t, s, owner, good)
	for _, alter := range []func(*model.ActionRequest){
		func(r *model.ActionRequest) { r.Content.Text += " " },
		func(r *model.ActionRequest) { r.Deadline = r.Deadline.Add(-time.Second) },
		func(r *model.ActionRequest) { r.Deadline = r.Deadline.Add(time.Nanosecond) },
		func(r *model.ActionRequest) { r.DependsOnActionID = "other" },
		func(r *model.ActionRequest) { r.OfflinePolicy = "reject" },
		func(r *model.ActionRequest) { r.Target.ID = "filehelper" },
		func(r *model.ActionRequest) { r.Delivery.OriginEventID = events[3].EventID },
		func(r *model.ActionRequest) { r.Delivery.Channel = "webui" },
		func(r *model.ActionRequest) { r.Delivery.OwnerID = "second" },
	} {
		attempt := signDelivery("denied", r)
		alter(&attempt)
		denied(t, s, native, attempt)
	}
	denied(t, s, native, signDelivery("different", r))
	for _, id := range []string{"", events[1].EventID, events[2].EventID, oneMessage(t, s, b, incomingDM("3333", "friend"))} {
		r.Delivery.OriginEventID = id
		denied(t, s, native, signDelivery("denied", r))
	}
	for _, channel := range []string{"cron", "webui", "other"} {
		r := deliveryRequest(b, channel, "123@chatroom")
		r.Delivery.Confirmation = ""
		denied(t, s, native, signDelivery("denied", r))
		r.Delivery.Confirmation = strings.Repeat("a", 64)
		r.Delivery.OriginEventID = events[0].EventID
		denied(t, s, native, signDelivery("denied", r))
	}
	r = deliveryRequest(b, "cron", "friend")
	r.ReplyToEventID = events[0].EventID
	denied(t, s, native, signDelivery("denied", r))
	r.ReplyToEventID = ""
	r.Delivery.Confirmation = ""
	denied(t, s, native, signDelivery("denied", r))
	submitReply(t, s, "denied", good)
}

func TestDeliveryOwnerConfirmationAndPermitFence(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	p.AllowExternal = true
	grant(t, s, b, "friend", "second")
	gen := beginMediaInbox(t, s, b, 0)
	texts := []string{"确认发送 aabb11cc", "send sample", "确认发送 aabb11cc", "不要确认发送 aabb11cc", "/取消发送 aabb11cc", "/确认发送 AaBb11CC", "确认发送 aabb11cc"}
	var messages []model.Inbound
	for i, text := range texts {
		m := incomingDM(string(rune('1'+i)), "friend")
		m.LocalID, m.Text = int64(i+1), text
		if i == 2 {
			m.SenderID, m.Conversation.ID = "second", "second"
		}
		messages = append(messages, m)
	}
	if err := s.AcceptInbox(b, 0, gen, int64(len(messages)), messages); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != len(messages) {
		t.Fatal("missing native events", err)
	}
	id := func(i int) string { return page.Items[i].EventID }
	r := deliveryRequest(b, "owner_dm", "123@chatroom")
	r.Delivery.OriginEventID = id(1)
	for _, c := range []string{"", id(1) + ":aabb11cc", id(0) + ":aabb11cc", id(2) + ":aabb11cc", id(3) + ":aabb11cc", id(4) + ":aabb11cc", id(5) + ":00000000", id(5), strings.Repeat("a", 63), strings.Repeat("A", 64)} {
		r.Delivery.Confirmation = c
		denied(t, s, native, signDelivery("denied", r))
	}
	r.Delivery.Confirmation = id(5) + ":aabb11cc"
	a := submitReply(t, s, "first", signDelivery("first", r))
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	p.AllowExternal = false
	if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("sandbox bypass at permit", err)
	}
	p.AllowExternal = true
	r.Target = model.Target{Type: "contact", ID: "other"}
	r.Delivery.Confirmation = id(6) + ":aabb11cc"
	second := submitReply(t, s, "second", signDelivery("second", r))
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	p.KeyHex = strings.Repeat("a2", 32)
	if w, err := s.Permit(b, second.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("stale key bypass at permit", err)
	}
}

func TestDeliveryMediaRecoveryAndRevocation(t *testing.T) {
	s, b, path := setup(t)
	p := testDeliveryPolicy(s, b)
	p.AllowExternal = true
	grant(t, s, b, "friend")
	r := deliveryRequest(b, "webui", "123@chatroom")
	r.Delivery.Confirmation = strings.Repeat("b", 64)
	for _, k := range []string{"image", "native_gif", "file", "video"} {
		r.Content = model.Content{Type: k, MediaID: "media", SHA256: strings.Repeat("a", 64)}
		bad := signDelivery("denied", r)
		bad.Content.MediaID = "other"
		denied(t, s, native, bad)
		bad = signDelivery("denied", r)
		bad.Content.SHA256 = strings.Repeat("b", 64)
		denied(t, s, native, bad)
		submitReply(t, s, k, signDelivery(k, r))
	}
	a, err := s.ByKey(native, b, "image")
	if err != nil {
		t.Fatal(err)
	}
	w := authorize(t, s, a)
	if _, err := s.Report(model.Report{Binding: b, ActionID: a.ActionID, Permit: w.Permit, NativeID: "1122", State: "unknown"}); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	p = testDeliveryPolicy(s, b)
	p.AllowExternal = true
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	grant(t, s, b)
	for _, k := range []string{"native_gif", "file", "video"} {
		if x, err := s.ByKey(native, b, k); err != nil || x.State != "cancelled" {
			t.Fatal("stale authority", err)
		}
	}
	a, replay, err := s.Submit(native, "image", w.Request)
	if err != nil || !replay || a.State != "unknown" {
		t.Fatal("ambiguous submission was not preserved", err)
	}
	if _, err := s.Prepare(b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("ambiguous replay requeued", err)
	}
	if pending, err := s.LookupReconcile(native, b, a.ActionID); err != nil || pending.Permit != w.Permit || pending.NativeID != "1122" {
		t.Fatal("missing read-only reconciliation", err)
	}
	if _, err := hex.DecodeString(w.Request.Delivery.Signature); err != nil {
		t.Fatal("invalid retained evidence")
	}
}

func TestOwnerDMDirectStillRequiresLivePrivateOwnerEvent(t *testing.T) {
	s, b, _ := setup(t)
	events := favoriteEvents(t, s, b)
	s.now = func() time.Time { return events[3].OccurredAt.Add(replyWindow - time.Minute) }
	policy := testDeliveryPolicy(s, b)
	r := deliveryRequest(b, "owner_dm", "123@chatroom")
	r.Delivery.OriginEventID = events[3].EventID
	r.Deadline = s.now().Add(5 * time.Minute).Truncate(time.Second)
	r.Delivery.Confirmation = strings.Repeat("d", 64)
	denied(t, s, native, signDelivery("denied", r))
	policy.AllowProactiveExternal = true
	for _, source := range []string{"", strings.Repeat("0", 48), events[1].EventID, events[2].EventID} {
		r.Delivery.OriginEventID = source
		denied(t, s, native, signDelivery("denied", r))
	}
	r.Delivery.OriginEventID = events[3].EventID
	denied(t, s, owner, signDelivery("denied", r))
	forged := signDelivery("denied", r)
	forged.Delivery.Confirmation = strings.Repeat("f", 64)
	denied(t, s, native, forged)
	event := submitReply(t, s, "direct-dm", signDelivery("direct-dm", r))
	if _, err := s.Prepare(b); err != nil {
		t.Fatal(err)
	}
	s.now = func() time.Time { return events[3].OccurredAt.Add(replyWindow) }
	// New attempts with a stale event fail even for validly signed envelopes.
	r.Deadline = s.now().Add(time.Minute).Truncate(time.Second)
	denied(t, s, native, signDelivery("denied", r))
	if w, err := s.Permit(b, event.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("expired origin was still permitted")
	}
}
