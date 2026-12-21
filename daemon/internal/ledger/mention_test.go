package ledger

import (
	"errors"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func mentionRequest(b model.Binding) model.ActionRequest {
	r := deliveryRequest(b, "webui", "123@chatroom")
	r.OfflinePolicy = "reject"
	r.Content = model.Content{Type: "mention", Text: "@测试成员\u2005内容\n第二行", MemberID: "wxid_member"}
	r.Delivery.Confirmation = strings.Repeat("b", 64)
	return r
}

func TestRoomMentionCanonicalMAC(t *testing.T) {
	b := model.Binding{LedgerID: "ledger", InstallationID: "install", AccountID: "account", Epoch: 3}
	r := mentionRequest(b)
	r.Delivery.OwnerID = "wxid_owner"
	r.Deadline = time.Unix(1800000000, 0).UTC()
	if signDelivery("mention-1", r).Delivery.Signature != "755c283243897fcd5d4c5159e2d35f22fd9251713a06514088e647defc1aac6c" {
		t.Fatal("not interoperable with a canonical signature including the member")
	}
}

func TestRoomMentionRequiresSignedOwnerApprovalAtEveryStage(t *testing.T) {
	s, b, _ := setup(t)
	policy := testDeliveryPolicy(s, b)
	grant(t, s, b, "friend")
	r := mentionRequest(b)
	r.Content.MemberID = "friend" // The administrator may differ from the clone.
	denied(t, s, native, signDelivery("denied", r))
	policy.AllowExternal = true
	denied(t, s, owner, signDelivery("denied", r))
	unsigned := r
	unsigned.Delivery = nil
	denied(t, s, native, unsigned)
	for _, alter := range []func(*model.ActionRequest){
		func(r *model.ActionRequest) { r.Delivery.Channel = "cron" },
		func(r *model.ActionRequest) { r.Delivery.Confirmation = "" },
		func(r *model.ActionRequest) { r.ReplyToEventID = "reply" },
	} {
		changed := signDelivery("denied", r)
		alter(&changed)
		denied(t, s, native, signDelivery("denied", changed))
	}
	for _, alter := range []func(*model.ActionRequest){
		func(r *model.ActionRequest) { r.Content.MemberID = "other_member" },
		func(r *model.ActionRequest) { r.Content.Text += "!" },
		func(r *model.ActionRequest) { r.Target.ID = "124@chatroom" },
	} {
		changed := signDelivery("denied", r)
		alter(&changed)
		denied(t, s, native, changed)
	}
	queued := signDelivery("queue", r)
	queued.OfflinePolicy = "queue_until_deadline"
	if _, _, err := s.Submit(native, "queue", signDelivery("queue", queued)); !errors.Is(err, model.ErrInvalid) {
		t.Fatal("room mention could be staged offline", err)
	}
	a := submitReply(t, s, "mention", signDelivery("mention", r))
	if _, err := s.PrepareCompatible(b, true, false); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("preparing without negotiation exposed unsupported content", err)
	}
	if got, err := s.PrepareCompatible(b, true, true); err != nil || got.Action.ActionID != a.ActionID || got.Request.Content != r.Content {
		t.Fatal("prepare lost signed content", err)
	}
	policy.AllowExternal = false
	if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("revoked room mention still permitted", err)
	}
}
