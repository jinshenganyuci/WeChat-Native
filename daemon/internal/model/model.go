// Package model contains the binding and action contract shared by all transports.
package model

import (
	"encoding/json"
	"errors"
	"slices"
	"time"
)

var (
	ErrInvalid     = errors.New("invalid")
	ErrConflict    = errors.New("conflict")
	ErrBinding     = errors.New("binding_mismatch")
	ErrOffline     = errors.New("offline")
	ErrNotFound    = errors.New("not_found")
	ErrExpired     = errors.New("expired")
	ErrGap         = errors.New("cursor_gap")
	ErrFull        = errors.New("capacity")
	ErrUnsupported = errors.New("unsupported")
	ErrForbidden   = errors.New("target_denied")
)

type Binding struct {
	LedgerID       string `json:"ledger_id"`
	InstallationID string `json:"installation_id"`
	AccountID      string `json:"account_id"`
	Epoch          int64  `json:"binding_epoch"`
}
type Target struct {
	Type string `json:"type"`
	ID   string `json:"id"`
}
type Content struct {
	Type      string   `json:"type"`
	Text      string   `json:"text,omitempty"`
	MediaID   string   `json:"media_id,omitempty"`
	SHA256    string   `json:"sha256,omitempty"`
	MemberID  string   `json:"member_id,omitempty"`
	MemberIDs []string `json:"member_ids,omitempty"`
}

// Equal compares the ordered recipients across the prepare/permit boundary.
func (c Content) Equal(other Content) bool {
	return c.Type == other.Type && c.Text == other.Text && c.MediaID == other.MediaID && c.SHA256 == other.SHA256 &&
		c.MemberID == other.MemberID && slices.Equal(c.MemberIDs, other.MemberIDs)
}

func RequiresPhase2(kind string) bool {
	return kind == "voice" || kind == "video" || kind == "quote"
}

func (c Content) HasMedia() bool {
	switch c.Type {
	case "image", "native_gif", "file", "video":
		return true
	}
	return false
}

type ActionRequest struct {
	Binding           Binding   `json:"binding"`
	Target            Target    `json:"target"`
	Action            string    `json:"action"`
	Content           Content   `json:"content"`
	Deadline          time.Time `json:"deadline"`
	OfflinePolicy     string    `json:"offline_policy,omitempty"`
	DependsOnActionID string    `json:"depends_on_action_id,omitempty"`
	ReplyToEventID    string    `json:"reply_to_event_id,omitempty"`
	Delivery          *Delivery `json:"delivery,omitempty"`
}

// Delivery is restricted to the paired owner's proactive send path.
// It never enters a client's event stream or the native IPC envelope.
type Delivery struct {
	Channel       string `json:"channel"`
	OwnerID       string `json:"owner_id"`
	OriginEventID string `json:"origin_event_id,omitempty"`
	Confirmation  string `json:"confirmation,omitempty"`
	Signature     string `json:"signature"`
}
type Action struct {
	Binding    Binding   `json:"binding"`
	ActionID   string    `json:"action_id"`
	State      string    `json:"state"`
	UpdatedAt  time.Time `json:"updated_at"`
	ReasonCode string    `json:"reason_code,omitempty"`
}
type Work struct {
	Action                   Action
	Request                  ActionRequest
	Client, Permit, NativeID string
	// Only the local adapter gets the ledger-resolved source ID. A client
	// can request a quote by event ID, never by native server ID.
	QuoteMessageID string `json:"-"`
}
type Report struct {
	Binding                                       Binding
	ActionID, Permit, NativeID, State, ReasonCode string
}
type Event struct {
	Binding    Binding         `json:"binding"`
	EventID    string          `json:"event_id"`
	Seq        int64           `json:"seq"`
	OccurredAt time.Time       `json:"occurred_at"`
	Type       string          `json:"type"`
	Data       json.RawMessage `json:"data"`
}
type EventPage struct {
	Binding   Binding `json:"binding"`
	Items     []Event `json:"items"`
	NextAfter int64   `json:"next_after"`
	HasMore   bool    `json:"has_more"`
}
type CursorRange struct {
	MinAfter int64 `json:"min_after"`
	Latest   int64 `json:"latest"`
}
type Status struct {
	LedgerID       string     `json:"ledger_id"`
	InstallationID string     `json:"installation_id"`
	Binding        *Binding   `json:"binding,omitempty"`
	Service        string     `json:"service"`
	Hook           string     `json:"hook"`
	WeChatBuild    int        `json:"wechat_build,omitempty"`
	AdapterID      string     `json:"adapter_id,omitempty"`
	LastProbeAt    *time.Time `json:"last_probe_at,omitempty"`
	PowerLease     string     `json:"power_lease,omitempty"`
}
type Capability struct {
	Name           string   `json:"name"`
	Direction      string   `json:"direction"`
	Enabled        bool     `json:"enabled"`
	DisabledReason string   `json:"disabled_reason,omitempty"`
	MaxBytes       int64    `json:"max_bytes,omitempty"`
	MIMETypes      []string `json:"mime_types,omitempty"`
}

// ReadWrite is implemented by Store and embedded by the API application.
type ReadWrite interface {
	Submit(client, key string, r ActionRequest) (action Action, replay bool, err error)
	Get(client string, b Binding, id string) (Action, error)
	ByKey(client string, b Binding, key string) (Action, error)
	Cancel(client string, b Binding, id string) (Action, error)
	Events(client string, b Binding, after int64, limit int) (EventPage, error)
	Range(client string, b Binding) (CursorRange, error)
	Ack(client string, b Binding, after int64) error
}
type Backend interface {
	ReadWrite
	Status() Status
	Capabilities() []Capability
	Reconcile(client string, b Binding, id string) (Action, error)
}
type Ledger interface {
	ReadWrite
	Close() error
	Bind(installationID, accountID string) (Binding, error)
	Current() (Binding, error)
	Prepare(b Binding) (Work, error)
	Permit(b Binding, id string) (Work, error)
	Report(r Report) (Action, error)
	PendingReconcile(b Binding, limit int) ([]Work, error)
}
