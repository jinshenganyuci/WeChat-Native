package ledger

import (
	"database/sql"
	"time"

	"mobileprobe/internal/model"
)

const TypingWindow = 2 * time.Minute

type TypingSource struct {
	LocalID           int64
	MessageID, Target string
	ImportedAt        time.Time
}

// TypingOrigin resolves an authorized original private message, including the
// private native locator and the phone's trusted import time. It changes no state.
func (s *Store) TypingOrigin(client string, b model.Binding, eventID string) (TypingSource, error) {
	return transact(s, &b, func(tx *sql.Tx, now time.Time) (TypingSource, error) {
		m, err := nativeEvent(tx, now, client, b, eventID)
		if err != nil {
			return TypingSource{}, err
		}
		if m.Conversation.Type != "contact" || m.Conversation.ID != m.SenderID ||
			!model.ValidPerson(m.SenderID) || m.MentionsVerified || m.LocalID <= 0 {
			return TypingSource{}, model.ErrForbidden
		}
		imported := m.MediaUntil.Add(-replyWindow)
		if !now.Before(imported.Add(TypingWindow)) {
			return TypingSource{}, model.ErrNotFound
		}
		return TypingSource{LocalID: m.LocalID, MessageID: m.MessageID, Target: m.SenderID, ImportedAt: imported}, nil
	})
}
