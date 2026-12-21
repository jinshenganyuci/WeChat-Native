package model

// Typing acknowledges a transient signal accepted by the bound native client.
// It does not assert that the recipient saw the signal.
type Typing struct {
	Binding Binding `json:"binding"`
	EventID string  `json:"event_id"`
	Active  bool    `json:"active"`
}
