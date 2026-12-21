package ledger

import (
	"crypto/hmac"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"regexp"
	"strconv"
	"strings"
	"time"

	"mobileprobe/internal/model"
)

// DeliveryPolicy is a snapshot of the phone's private deployment policy.
// Only the local phone can opt into external delivery.
type DeliveryPolicy struct {
	OwnerPin               string
	KeyHex                 string
	AllowExternal          bool
	AllowOwnerRoomReplies  bool
	AllowProactiveExternal bool
}

// ConfigureDelivery is installed once before the daemon starts serving.
// Re-read it *outside* each SQLite transaction, including Prepare and Permit.
func (s *Store) ConfigureDelivery(load func() DeliveryPolicy) {
	s.deliveryPolicy = load
}

func (s *Store) delivery() *DeliveryPolicy {
	if s.deliveryPolicy == nil {
		return &DeliveryPolicy{}
	}
	p := s.deliveryPolicy()
	return &p
}

func (p *DeliveryPolicy) isOwner(b model.Binding, sender string) bool {
	return hmac.Equal([]byte(p.OwnerPin), []byte(FavoriteOwner(b, sender)))
}

func (p *DeliveryPolicy) permitsTarget(r model.ActionRequest) bool {
	if p.AllowExternal {
		return true
	}
	return r.Target.Type == "contact" && (r.Target.ID == "filehelper" || p.isOwner(r.Binding, r.Target.ID))
}

var (
	deliveryEvent  = regexp.MustCompile("^[0-9a-f]{48}$")
	confirmationID = regexp.MustCompile("^[0-9a-f]{48}:[0-9a-f]{8}$")
	confirmCommand = regexp.MustCompile("^/?确认发送[ \t]+([a-fA-F0-9]{8})$")
)

// Only text can contain newlines. Hash its exact UTF-8 bytes. All other
// fields are single-line tokens. The dependency is present even if empty.
func deliveryMAC(secret []byte, key string, r model.ActionRequest) string {
	d, b, c := r.Delivery, r.Binding, r.Content
	text := sha256.Sum256([]byte(c.Text))
	fields := []string{
		"wn-delivery-v1", b.LedgerID, b.InstallationID, b.AccountID, strconv.FormatInt(b.Epoch, 10),
		key, d.Channel, d.OwnerID, d.OriginEventID, d.Confirmation, r.Target.Type, r.Target.ID,
		c.Type, hex.EncodeToString(text[:]), c.MediaID, c.SHA256,
		strconv.FormatInt(r.Deadline.Unix(), 10), r.OfflinePolicy, r.DependsOnActionID,
	}
	if c.Type == "mention" && c.MemberIDs != nil {
		fields[0] = "wn-delivery-mention-v2"
		fields = append(fields, c.MemberIDs...)
	} else if c.Type == "mention" {
		fields[0] = "wn-delivery-mention-v1"
		fields = append(fields, c.MemberID)
	}
	mac := hmac.New(sha256.New, secret)
	mac.Write([]byte(strings.Join(fields, "\n")))
	return hex.EncodeToString(mac.Sum(nil))
}

// The channel signer attests to the authenticated WebUI action or an owner-created
// cron occurrence. A DM also needs independent proof from the phone inbox.
func (p *DeliveryPolicy) authorizeDelivery(tx *sql.Tx, now time.Time, client, key string, r model.ActionRequest) error {
	d, target := r.Delivery, r.Target
	if client != model.NativeClient || r.Action != "send" || r.ReplyToEventID != "" ||
		r.Content.Type == "quote" || r.Deadline.Nanosecond() != 0 || !keyPattern.MatchString(key) ||
		!model.ValidPerson(d.OwnerID) || !digestPattern.MatchString(p.KeyHex) || !digestPattern.MatchString(d.Signature) ||
		!p.isOwner(r.Binding, d.OwnerID) || (!p.AllowProactiveExternal && !p.permitsTarget(r)) {
		return model.ErrForbidden
	}
	self := target.Type == "contact" && (target.ID == d.OwnerID || target.ID == "filehelper")
	if !self && !(target.Type == "contact" && model.ValidPerson(target.ID) || target.Type == "room" && model.ValidRoom(target.ID)) {
		return model.ErrForbidden
	}
	if r.Content.Type == "mention" && (target.Type != "room" || !d.MentionChannel()) {
		return model.ErrForbidden
	}
	secret, err := hex.DecodeString(p.KeyHex)
	if err != nil || !hmac.Equal([]byte(d.Signature), []byte(deliveryMAC(secret, key, r))) {
		return model.ErrForbidden
	}
	ok, err := allowed(tx, client, r.Binding.Epoch, d.OwnerID)
	if err != nil {
		return err
	}
	if !ok {
		return model.ErrForbidden
	}
	switch d.Channel {
	case "webui", "cron":
		if d.OriginEventID != "" || !(d.Channel == "webui" && self && d.Confirmation == "" || digestPattern.MatchString(d.Confirmation)) {
			return model.ErrForbidden
		}
		return nil
	case "owner_dm":
		if !deliveryEvent.MatchString(d.OriginEventID) {
			return model.ErrForbidden
		}
		origin, err := favoriteAdmin(tx, now, client, r.Binding, p.OwnerPin, d.OriginEventID)
		if err != nil {
			return err
		}
		if origin.SenderID != d.OwnerID {
			return model.ErrForbidden
		}
		if self && d.Confirmation == "" {
			return nil
		}
		// The paired signer binds the current owner's private inbox event,
		// target and payload to a distinct operation. Never trust a supplied
		// owner ID without checking the event above. Older clients can still
		// complete an outstanding two-event confirmation below.
		if !self && digestPattern.MatchString(d.Confirmation) {
			return nil
		}
		if !confirmationID.MatchString(d.Confirmation) {
			return model.ErrForbidden
		}
		id, code, _ := strings.Cut(d.Confirmation, ":")
		confirmed, err := favoriteAdmin(tx, now, client, r.Binding, p.OwnerPin, id)
		if err != nil {
			return err
		}
		match := confirmCommand.FindStringSubmatch(strings.TrimSpace(confirmed.Text))
		if confirmed.Kind != "text" || confirmed.SenderID != d.OwnerID || confirmed.LocalID <= origin.LocalID ||
			match == nil || !strings.EqualFold(match[1], code) {
			return model.ErrForbidden
		}
		return nil
	default:
		return model.ErrForbidden
	}
}
