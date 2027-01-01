package bridge

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"time"

	"mobileprobe/internal/model"
)

type friendCall struct {
	ctx        context.Context
	client, id string
	binding    model.Binding
	query      model.FriendRequest
	result     chan friendResult
}
type friendResult struct {
	page model.FriendResponse
	err  error
}

func (s *Service) Applications(ctx context.Context, client string, b model.Binding, q model.FriendRequest) (model.FriendResponse, error) {
	var empty model.FriendResponse
	if _, err := s.FriendPermit(client, b, q, false); err != nil {
		return empty, err
	}
	ctx, cancel := context.WithTimeout(ctx, 17*time.Second)
	defer cancel()
	var id [16]byte
	if _, err := rand.Read(id[:]); err != nil {
		return empty, err
	}
	call := &friendCall{ctx, client, hex.EncodeToString(id[:]), b, q, make(chan friendResult, 1)}
	s.mu.Lock()
	p := s.current
	if p == nil || p.b != b || p.applications == nil || time.Since(s.last) > 14*time.Second {
		s.mu.Unlock()
		return empty, model.ErrOffline
	}
	s.mu.Unlock()
	select {
	case p.applications <- call:
	case <-p.done:
		return empty, model.ErrOffline
	case <-ctx.Done():
		return empty, ctx.Err()
	}
	select {
	case <-p.done:
		return empty, model.ErrOffline
	case <-ctx.Done():
		return empty, ctx.Err()
	case res := <-call.result:
		if res.err != nil {
			return empty, res.err
		}
		if _, err := s.FriendPermit(client, b, q, false); err != nil {
			return empty, err
		}
		return res.page, nil
	}
}

func (p *peer) requestFriend(call *friendCall) reply {
	s := p.s
	s.mu.Lock()
	defer s.mu.Unlock()
	idle := reply{"op": "idle"}
	if call.ctx.Err() != nil || s.current != p || p.b != call.binding || s.bound != p.b {
		call.result <- friendResult{err: model.ErrBinding}
		return idle
	}
	q := call.query
	permit, err := s.FriendPermit(call.client, p.b, q, true)
	if err != nil || permit.Replay != "" {
		call.result <- friendResult{model.FriendResponse{Binding: p.b, State: permit.Replay}, err}
		return idle
	}
	p.application = call
	p.lastExtra = true
	return reply{"op": "friend_requests", "id": call.id, "binding": p.b, "request": reply{
		"mode": q.Mode, "after": q.After, "row": q.Row, "code": q.Code, "remark": q.Remark, "target": permit.Target}}
}

func (p *peer) completeFriend(m message) (reply, error) {
	c := p.application
	if c == nil || m.Op != "friend_requests" || c.id != m.ID {
		return nil, model.ErrForbidden
	}
	p.application = nil
	var v struct {
		model.FriendResponse
		Target string `json:"target"`
	}
	if json.Unmarshal(m.Result, &v) != nil || !v.Valid(c.query) {
		c.result <- friendResult{err: model.ErrOffline}
		return reply{"op": "denied"}, nil
	}
	v.Binding = p.b
	if c.query.Mode != "scan" {
		if err := p.s.FinishFriend(p.b, c.query, v.State, v.Target); err != nil {
			c.result <- friendResult{err: err}
			return reply{"op": "denied"}, nil
		}
	}
	c.result <- friendResult{page: v.FriendResponse}
	return reply{"op": "recorded"}, nil
}
