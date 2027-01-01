// Package bridge keeps delivery state independent of the HTTPS listener.
package bridge

import (
	"crypto/rand"
	"errors"
	"sync"
	"time"

	"mobileprobe/internal/ledger"
	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

type Service struct {
	*ledger.Store
	files             *media.Store
	install, ledgerID string
	wake              chan struct{}
	manual            chan model.Work
	mu                sync.Mutex
	current           *peer
	bound             model.Binding
	last              time.Time
	power             string
	cursorKey         [32]byte
	favoriteOwner     func() string
	typingLeases      map[string]typingLease // current binding only, under mu
}

var _ model.Backend = (*Service)(nil)

func New(l *ledger.Store, m *media.Store, installID string) (*Service, error) {
	if l == nil || m == nil || installID == "" {
		return nil, model.ErrInvalid
	}
	b, err := l.Current()
	if err != nil {
		return nil, err
	}
	if b.InstallationID != "" && b.InstallationID != installID {
		return nil, model.ErrBinding
	}
	s := &Service{Store: l, files: m, install: installID, ledgerID: b.LedgerID, wake: make(chan struct{}, 1), manual: make(chan model.Work, 8)}
	if _, err = rand.Read(s.cursorKey[:]); err != nil {
		return nil, err
	}
	return s, nil
}
func (s *Service) Status() model.Status {
	s.mu.Lock()
	defer s.mu.Unlock()
	st := model.Status{LedgerID: s.ledgerID, InstallationID: s.install, Service: "degraded", Hook: "offline"}
	if s.bound.AccountID == "" {
		return st
	}
	b, ts := s.bound, s.last
	st.Binding = &b
	st.LastProbeAt = &ts
	st.WeChatBuild = 3240
	st.AdapterID = "wechat-3240-pjz110-u999"
	if s.current != nil {
		st.Hook = "stalled"
		if time.Since(ts) < 14*time.Second {
			st.Hook = "ready"
			st.Service = "ready"
			st.PowerLease = s.power
		}
	}
	return st
}
func (s *Service) Capabilities() []model.Capability {
	list := []model.Capability{
		{Name: "text", Direction: "send"},
		{Name: "image", Direction: "send", MaxBytes: media.MaxBytes, MIMETypes: []string{"image/png", "image/jpeg"}},
		{Name: "native_gif", Direction: "send", MaxBytes: media.MaxGIFBytes, MIMETypes: []string{"image/gif"}},
		{Name: "file", Direction: "send", MaxBytes: media.MaxBytes, MIMETypes: []string{"application/octet-stream", "text/plain", "application/pdf"}},
	}
	s.mu.Lock()
	ready := s.current != nil && time.Since(s.last) < 14*time.Second
	if s.current != nil && s.current.m3 {
		list = append(list,
			model.Capability{Name: "text", Direction: "receive"},
			model.Capability{Name: "contacts", Direction: "read"},
			model.Capability{Name: "owner_dm_direct", Direction: "send"},
			model.Capability{Name: "owner_room_direct", Direction: "send"},
			model.Capability{Name: "room_members", Direction: "read"})
		if s.current.applications != nil {
			list = append(list, model.Capability{Name: "friend_requests", Direction: "read"}, model.Capability{Name: "friend_requests", Direction: "send"})
		}
		if s.current.favorites != nil {
			list = append(list, model.Capability{Name: "favorites_owner", Direction: "read"},
				model.Capability{Name: "favorites_owner", Direction: "send"})
		}
		if s.current.fetches != nil {
			for _, capability := range list {
				if capability.Direction == "send" && capability.MaxBytes > 0 {
					capability.Direction = "receive"
					if capability.Name == "native_gif" {
						capability.MIMETypes = []string{"image/gif", "image/png", "image/jpeg", "image/webp"}
					}
					list = append(list, capability)
				}
			}
		}
		if s.current.support.Phase2 {
			for _, direction := range []string{"send", "receive"} {
				list = append(list,
					model.Capability{Name: "video", Direction: direction, MaxBytes: media.MaxVideoBytes, MIMETypes: []string{"video/mp4"}},
					model.Capability{Name: "quote", Direction: direction})
			}
		}
		if s.current.voiceText {
			list = append(list, model.Capability{Name: "voice", Direction: "receive"})
		}
		if s.current.roomGrants {
			list = append(list, model.Capability{Name: "room_grants", Direction: "receive"})
		}
		if s.current.typings != nil {
			list = append(list, model.Capability{Name: "typing", Direction: "send"})
		}
		if s.current.support.RoomMentionBatch {
			list = append(list, model.Capability{Name: "room_mention_batch", Direction: "send"},
				model.Capability{Name: "room_mention_cron", Direction: "send"})
		}
		if s.current.support.RoomMention {
			list = append(list, model.Capability{Name: "room_mention", Direction: "send"})
		}
	}
	s.mu.Unlock()
	for i := range list {
		list[i].Enabled = ready
		if !ready {
			list[i].DisabledReason = "wechat_not_ready"
		}
	}
	return list
}
func (s *Service) signal() {
	select {
	case s.wake <- struct{}{}:
	default:
	}
}

// Wake an idle worker when a grant starts or an outstanding scan is revoked.
func (s *Service) ReplacePeople(client string, b model.Binding, people []string) error {
	return s.ReplaceGrants(client, b, people, nil)
}

func (s *Service) ReplaceGrants(client string, b model.Binding, people, rooms []string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(rooms) != 0 && (s.current == nil || !s.current.roomGrants || time.Since(s.last) >= 14*time.Second) {
		// Never block revocation (including a subset) on the Hook being online.
		_, current, err := s.Store.Grants(client, b)
		if err != nil {
			return err
		}
		kept := make(map[string]bool, len(current))
		for _, room := range current {
			kept[room] = true
		}
		for _, room := range rooms {
			if !kept[room] {
				if s.current == nil || time.Since(s.last) >= 14*time.Second {
					return model.ErrOffline
				}
				return model.ErrUnsupported
			}
		}
	}
	if err := s.Store.ReplaceGrants(client, b, people, rooms); err != nil {
		return err
	}
	s.signal()
	return nil
}

func (s *Service) Submit(client, key string, r model.ActionRequest) (model.Action, bool, error) {
	if r.Content.Type == "voice" {
		return model.Action{}, false, model.ErrUnsupported
	}
	if _, err := s.ByKey(client, r.Binding, key); errors.Is(err, model.ErrNotFound) {
		if time.Until(r.Deadline) > time.Hour {
			return model.Action{}, false, model.ErrInvalid
		}
		if r.Content.Type == "mention" {
			// Keep the live negotiated peer pinned through acceptance. A
			// later reconnect is fenced again when selecting and permitting work.
			s.mu.Lock()
			defer s.mu.Unlock()
			if r.Binding != s.bound {
				return model.Action{}, false, model.ErrBinding
			}
			if s.current == nil || time.Since(s.last) >= 14*time.Second {
				return model.Action{}, false, model.ErrOffline
			}
			if !s.current.support.Supports(r) {
				return model.Action{}, false, model.ErrUnsupported
			}
			a, replay, err := s.SubmitReady(client, key, r, true)
			if err == nil && !replay {
				s.signal()
			}
			return a, replay, err
		}
		if model.RequiresPhase2(r.Content.Type) {
			s.mu.Lock()
			legacy := s.current != nil && !s.current.support.Phase2
			s.mu.Unlock()
			if legacy {
				return model.Action{}, false, model.ErrUnsupported
			}
		}
		if r.Content.HasMedia() {
			if _, _, _, err = s.files.ResolveUntil(client, r.Binding, r.Content, r.Deadline); err != nil {
				return model.Action{}, false, err
			}
		}
	} else if err != nil {
		return model.Action{}, false, err
	}
	st := s.Status()
	if st.Binding == nil || r.Binding != *st.Binding {
		return model.Action{}, false, model.ErrBinding
	}
	s.mu.Lock()
	ready := st.Hook == "ready" && s.current != nil && (isHelper(r.Target) || s.current.m3)
	s.mu.Unlock()
	a, replay, err := s.SubmitReady(client, key, r, ready)
	if err == nil && !replay {
		s.signal()
	}
	return a, replay, err
}
func (s *Service) Reconcile(client string, b model.Binding, id string) (model.Action, error) {
	a, err := s.Get(client, b, id)
	if err != nil || a.State != "unknown" {
		return a, err
	}
	w, err := s.LookupReconcile(client, b, id)
	if errors.Is(err, model.ErrNotFound) {
		return a, nil
	}
	if err != nil {
		return a, err
	}
	if s.Status().Hook != "ready" {
		return a, model.ErrOffline
	}
	if w.Request.Content.Type == "mention" {
		s.mu.Lock()
		recoverable := s.current != nil && s.current.support.Supports(w.Request)
		s.mu.Unlock()
		if !recoverable {
			return a, model.ErrUnsupported
		}
	}
	select {
	case s.manual <- w:
		s.signal()
		return a, nil
	default:
		return a, model.ErrFull
	}
}
