package ledger

import (
	"database/sql"
	"strings"
	"time"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

// Trust mention evidence only from the paired local executor. A display name,
// @ in the text, or the room ID alone can never establish who was mentioned.
func eligible(m model.Inbound) bool {
	if m.Direction != "incoming" || !model.ValidPerson(m.SenderID) {
		return false
	}
	if m.OwnerBotQuote != "" {
		// This marker is the only no-mention room path. It must bind to the
		// exact quoted native server ID and cannot be combined with a followup
		// anchor or any mention metadata. The owner pin is checked by
		// appendInbound with the current delivery policy.
		return m.Conversation.Type == "room" && model.ValidRoom(m.Conversation.ID) &&
			m.Kind == "quote" && nativeMessageID(m.OwnerBotQuote) && m.Quoted != nil &&
			m.Quoted.MessageID == m.OwnerBotQuote && nativeMessageID(m.MessageID) &&
			!m.MentionsSelf && !m.MentionsVerified && !m.MentionsAll &&
			len(m.NativeMentions) == 0 && m.OwnerFollowup == ""
	}
	if m.OwnerFollowup != "" {
		// Shape only. A continuation needs a live native anchor in AcceptInbox.
		return m.Conversation.Type == "room" && model.ValidRoom(m.Conversation.ID) &&
			nativeMessageID(m.MessageID) && nativeMessageID(m.OwnerFollowup) && m.MessageID != m.OwnerFollowup &&
			!m.MentionsSelf && !m.MentionsVerified && !m.MentionsAll && len(m.NativeMentions) == 0
	}
	switch m.Conversation.Type {
	case "contact":
		return m.Conversation.ID == m.SenderID && len(m.NativeMentions) == 0 && !m.MentionsSelf && !m.MentionsAll
	case "room":
		if !model.ValidRoom(m.Conversation.ID) || !m.MentionsSelf || !m.MentionsVerified || m.MentionsAll ||
			len(m.NativeMentions) == 0 || len(m.NativeMentions) > 512 {
			return false
		}
		seen := make(map[string]bool, len(m.NativeMentions))
		for _, id := range m.NativeMentions {
			if !model.ValidPerson(id) || seen[id] {
				return false
			}
			seen[id] = true
		}
		return len(seen) > 1 || !seen[m.SenderID]
	default:
		return false
	}
}

// Incoming commits the dedupe marker and sequence in one transaction. A lost
// acknowledgement can be retried. Ignored messages do not reserve a sequence
// or leave their bodies, sender IDs or mention lists in SQLite.
func (s *Store) Incoming(client string, b model.Binding, m model.Inbound) error {
	if client != model.NativeClient {
		return model.ErrForbidden
	}
	// Direct imports cannot mint a readable locator. Only AcceptInbox has
	// checked the native cursor and the grant's starting watermark.
	m.LocalID = 0
	policy := s.delivery()
	_, err := transact(s, &b, func(tx *sql.Tx, now time.Time) (bool, error) {
		return appendInbound(tx, now, client, b, m, policy)
	})
	return err
}

func validQuote(q *model.Quoted) bool {
	if q == nil || !nativeMessageID(q.MessageID) {
		return false
	}
	if !q.Available {
		return q.Kind == "unknown" && q.Text == ""
	}
	switch q.Kind {
	case "text", "quote":
		return utf8.ValidString(q.Text) && utf8.RuneCountInString(q.Text) <= 8000
	case "image", "native_gif", "file", "voice", "video":
		return q.Text == ""
	}
	return false
}

func appendInbound(tx *sql.Tx, now time.Time, client string, b model.Binding, m model.Inbound, policy *DeliveryPolicy) (bool, error) {
	localID := m.LocalID
	m.LocalID = 0 // DB offsets are private to the phone.
	m.CreatedMS = 0
	if !eligible(m) || ((m.OwnerFollowup != "" || m.OwnerBotQuote != "") && localID <= 0) {
		return false, nil
	}
	// A no-mention owner quote is a privileged native proof. Keep the owner
	// pin check in the ledger so a forged/imported marker cannot authorize an
	// ordinary granted friend.
	if m.OwnerBotQuote != "" && (policy == nil || policy.ActivePair == "" || !policy.isOwner(b, m.SenderID)) {
		return false, nil
	}
	ok, err := allowed(tx, client, b.Epoch, m.SenderID)
	if err != nil || !ok {
		return false, err
	}
	if m.Kind == "voice" {
		// Voice events carry only the original message identity. Native text
		// is released separately after rechecking the live event grant.
		m.Text = ""
	}
	if !validID(m.MessageID) || (model.RequiresPhase2(m.Kind) && !nativeMessageID(m.MessageID)) ||
		!utf8.ValidString(m.Text) || utf8.RuneCountInString(m.Text) > 8000 {
		return false, model.ErrInvalid
	}
	if m.Kind == "quote" {
		if !validQuote(m.Quoted) || m.Quoted.MessageID == m.MessageID {
			return false, model.ErrInvalid
		}
		if m.OwnerBotQuote != "" && (!m.Quoted.Available || m.Quoted.Kind == "unknown" ||
			m.MentionsSelf || m.MentionsVerified || m.MentionsAll ||
			len(m.NativeMentions) != 0 || m.OwnerFollowup != "" ||
			m.Quoted.MessageID != m.OwnerBotQuote) {
			return false, model.ErrInvalid
		}
	} else if m.OwnerBotQuote != "" {
		return false, model.ErrInvalid
	} else if m.Quoted != nil {
		return false, model.ErrInvalid
	}
	locator := sql.NullInt64{Int64: localID, Valid: localID > 0 && nativeMessageID(m.MessageID)}
	switch m.Kind {
	case "text", "quote":
		if strings.TrimSpace(m.Text) == "" {
			return false, model.ErrInvalid
		}
	case "image", "native_gif", "file", "video", "voice":
	default:
		return false, model.ErrUnsupported
	}
	var seen bool
	if err := tx.QueryRow(`SELECT EXISTS(SELECT 1 FROM incoming WHERE client=? AND epoch=? AND message_id=?)`,
		client, b.Epoch, m.MessageID).Scan(&seen); err != nil || seen {
		return false, err
	}
	if m.NativeMentions == nil {
		m.NativeMentions = []string{}
	}
	id, err := emit(tx, client, b.Epoch, now, "message", m)
	if err != nil {
		return false, err
	}
	_, err = tx.Exec(`INSERT INTO incoming(client,epoch,message_id,event_id,sender,local_id)
			VALUES(?,?,?,?,?,?)`, client, b.Epoch, m.MessageID, id, m.SenderID, locator)
	return true, err
}
