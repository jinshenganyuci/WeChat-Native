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
		func(r *model.ActionRequest) { r.Delivery.Channel = "external" },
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
	if _, err := s.PrepareCompatible(b, model.HookSupport{Phase2: true}); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("preparing without negotiation exposed unsupported content", err)
	}
	if got, err := s.PrepareCompatible(b, model.HookSupport{Phase2: true, RoomMention: true}); err != nil || got.Action.ActionID != a.ActionID || !got.Request.Content.Equal(r.Content) {
		t.Fatal("prepare lost signed content", err)
	}
	policy.AllowExternal = false
	if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("revoked room mention still permitted", err)
	}
}

func TestPreparedMentionDeclineExplainsMemberChangeWithoutLeakingErrors(t *testing.T) {
	for _, reason := range []string{"room_member_changed", "directory_unavailable", ""} {
		s, b, _ := setup(t)
		policy := testDeliveryPolicy(s, b)
		grant(t, s, b, "friend")
		policy.AllowProactiveExternal = true
		r := mentionRequest(b)
		a := submitReply(t, s, "mention", signDelivery("mention", r))
		if _, err := s.Decline(native, b, a.ActionID, reason); !errors.Is(err, model.ErrConflict) {
			t.Fatal("declined a task before preparation", err)
		}
		if _, err := s.PrepareCompatible(b, model.HookSupport{Phase2: true, RoomMention: true}); err != nil {
			t.Fatal(err)
		}
		for _, invalid := range []string{"not_a_friend", "private_details"} {
			if _, err := s.Decline(native, b, a.ActionID, invalid); !errors.Is(err, model.ErrConflict) {
				t.Fatal("unexpected native reason", err)
			}
		}
		result, err := s.Decline(native, b, a.ActionID, reason)
		if reason == "" {
			reason = "directory_unavailable"
		}
		if err != nil || result.State != "cancelled" || result.ReasonCode != reason || consoleReason(result.ReasonCode) != reason {
			t.Fatal("incorrect native cancellation reason", result, err)
		}
		if work, err := s.Permit(b, a.ActionID); err == nil || work.Permit != "" {
			t.Fatal("issued a send permit after failure")
		}
	}
}

func batchRequest(b model.Binding) model.ActionRequest {
	r := mentionRequest(b)
	r.Delivery.Channel = "cron"
	r.Content = model.Content{Type: "mention", Text: "@演示\u2005@另一人\u2005测试\nhello", MemberIDs: []string{"wxid_sample", "wxid_other"}}
	return r
}

func TestBatchMentionCanonicalMAC(t *testing.T) {
	b := model.Binding{LedgerID: "ledger", InstallationID: "install", AccountID: "account", Epoch: 3}
	r := batchRequest(b)
	r.Delivery.OwnerID = "wxid_owner"
	r.Deadline = time.Unix(1800000000, 0).UTC()
	if signDelivery("mention-1", r).Delivery.Signature != "5e1fd67b22f3a95db3545935722b7d6c24540a32d2697e30b81340e581b907fa" {
		t.Fatal("batch mention signature differs from the Python client")
	}
	r.Delivery.Channel, r.Delivery.OriginEventID = "owner_room", strings.Repeat("a", 48)
	if signDelivery("mention-1", r).Delivery.Signature != "8e16494e57fc3b07eb0d61e2b3daaea4b2abb5c504e451f424832e5fd47623f3" {
		t.Fatal("owner room mention signature differs from the Python client")
	}
}

func TestBatchMentionCronAuthorityReplayAndMemberOrder(t *testing.T) {
	s, b, _ := setup(t)
	p := testDeliveryPolicy(s, b)
	grant(t, s, b, "friend", "second")
	r := batchRequest(b)
	denied(t, s, native, signDelivery("denied", r))
	p.AllowProactiveExternal = true
	for _, alter := range []func(*model.ActionRequest){
		func(r *model.ActionRequest) { r.Delivery.OwnerID = "second" },
		func(r *model.ActionRequest) { r.Delivery.Confirmation = "" },
		func(r *model.ActionRequest) { r.Delivery.OriginEventID = strings.Repeat("e", 48) },
		func(r *model.ActionRequest) { r.ReplyToEventID = "old-event" },
	} {
		changed := batchRequest(b)
		alter(&changed)
		denied(t, s, native, signDelivery("denied", changed))
	}
	for _, alter := range []func(*model.ActionRequest){
		func(r *model.ActionRequest) { r.Content.MemberIDs = []string{"wxid_other", "wxid_sample"} },
		func(r *model.ActionRequest) { r.Content.MemberIDs = []string{"wxid_sample", "wxid_third"} },
		func(r *model.ActionRequest) { r.Delivery.Channel = "webui" },
	} {
		changed := signDelivery("denied", r)
		alter(&changed)
		denied(t, s, native, changed)
	}
	signed := signDelivery("batch", r)
	a := submitReply(t, s, "batch", signed)
	if got, replay, err := s.Submit(native, "batch", signed); err != nil || !replay || got != a {
		t.Fatal("replayed mention did not recover original action", err)
	}
	signed.Content.MemberIDs = []string{"wxid_other", "wxid_sample"}
	if _, _, err := s.Submit(native, "batch", signDelivery("batch", signed)); !errors.Is(err, model.ErrConflict) {
		t.Fatal("member order changed on replay", err)
	}
	legacy := model.HookSupport{Phase2: true, RoomMention: true}
	if _, err := s.PrepareCompatible(b, legacy); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("unsupported batch left the queue", err)
	}
	current := model.HookSupport{Phase2: true, RoomMention: true, RoomMentionBatch: true}
	if w, err := s.PrepareCompatible(b, current); err != nil || !w.Request.Content.Equal(r.Content) {
		t.Fatal("ordered recipients lost during preparation", err)
	}
	p.AllowProactiveExternal = false
	if w, err := s.Permit(b, a.ActionID); !errors.Is(err, model.ErrForbidden) || w.Permit != "" {
		t.Fatal("revoked authority survived until permit", err)
	}
}

func TestCronCanDeliverFileThenTextAndRemindersAcrossRecipients(t *testing.T) {
	s, b, _ := setup(t)
	grant(t, s, b, "friend")
	policy := testDeliveryPolicy(s, b)
	policy.AllowProactiveExternal = true
	file := deliveryRequest(b, "cron", "wxid_target")
	file.Content = model.Content{Type: "file", MediaID: "m_123", SHA256: strings.Repeat("a", 64)}
	first := submitReply(t, s, "file", signDelivery("file", file))
	follow := deliveryRequest(b, "cron", "wxid_target")
	follow.DependsOnActionID = first.ActionID
	second := submitReply(t, s, "follow", signDelivery("follow", follow))
	batch := batchRequest(b)
	batch.DependsOnActionID = second.ActionID
	third := submitReply(t, s, "group-1", signDelivery("group-1", batch))
	single := mentionRequest(b)
	single.Delivery.Channel, single.Target.ID = "cron", "second@chatroom"
	single.DependsOnActionID = third.ActionID
	fourth := submitReply(t, s, "group-2", signDelivery("group-2", single))
	current := model.HookSupport{Phase2: true, RoomMention: true, RoomMentionBatch: true}
	for i, action := range []model.Action{first, second, third, fourth} {
		prep, err := s.PrepareCompatible(b, current)
		if err != nil || prep.Action.ActionID != action.ActionID {
			t.Fatal("delivery chain out of order", i, err)
		}
		w, err := s.Permit(b, action.ActionID)
		if err != nil || w.Permit == "" {
			t.Fatal("no permit", err)
		}
		if _, err := s.PrepareCompatible(b, current); !errors.Is(err, model.ErrNotFound) {
			t.Fatal("dependent delivery ran before the receipt", err)
		}
		if _, err := s.Report(model.Report{Binding: b, ActionID: action.ActionID, Permit: w.Permit,
			NativeID: []string{"101", "102", "103", "104"}[i], State: "sent"}); err != nil {
			t.Fatal("receipt not committed", err)
		}
	}
	if got, replay, err := s.Submit(native, "group-1", signDelivery("group-1", batch)); err != nil || !replay || got.State != "sent" || got.ActionID != third.ActionID {
		t.Fatal("retry did not return its own completed action", err)
	}
}
