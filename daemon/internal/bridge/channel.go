package bridge

import (
	"context"
	"crypto/subtle"
	"crypto/tls"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"os"
	"regexp"
	"sync"
	"time"
	"unicode/utf8"

	"mobileprobe/internal/model"
)

type message struct {
	Op, Account, ID, Permit, State, Native, Reason string
	UID, Build                                     int
	Offset                                         int64
	Binding                                        model.Binding
	Lease                                          *bool
	M3, M4, Phase2, Unavailable                    bool
	Size                                           int64
	Length                                         int
	Filename, MIME, SHA256                         string
	Items                                          json.RawMessage
	After                                          *int64
	VoiceText                                      bool            `json:"voice_text"`
	QuotedMedia                                    bool            `json:"quoted_media"`
	RoomGrants                                     bool            `json:"room_grants"`
	Text                                           *string         `json:"text"`
	NextCursor                                     string          `json:"next_cursor"`
	Applications                                   bool            `json:"friend_requests"`
	Favorites                                      bool            `json:"favorites"`
	Typing                                         bool            `json:"typing"`
	RoomMention                                    bool            `json:"room_mention"`
	RoomMentionBatch                               bool            `json:"room_mention_batch"`
	Result                                         json.RawMessage `json:"result"`
}
type reply map[string]any
type peer struct {
	s            *Service
	c            net.Conn
	b            model.Binding
	task         model.Work
	query        bool
	lastRead     bool
	file         *os.File
	size         int64
	m3           bool
	support      model.HookSupport
	voiceText    bool
	quotedMedia  bool
	roomGrants   bool
	directory    chan *directoryCall
	fetches      chan *fetchCall
	fetch        *fetchCall
	done         chan struct{}
	page         *directoryCall
	scan         *inboxScan
	applications chan *friendCall
	application  *friendCall
	favorites    chan *favoriteCall
	favorite     *favoriteCall
	lastExtra    bool
	nextScan     time.Time
	typings      chan *typingCall
	typing       *typingCall
}

var accountPattern = regexp.MustCompile("^[a-f0-9]{64}$")
var nativePattern = regexp.MustCompile("^[1-9][0-9]{0,18}$")

func (s *Service) Run(ctx context.Context, listener net.Listener, cert tls.Certificate, secret []byte) error {
	if len(secret) != 32 {
		return model.ErrInvalid
	}
	defer listener.Close()
	cfg := &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS13, SessionTicketsDisabled: true}
	stop := context.AfterFunc(ctx, func() { listener.Close() })
	defer stop()
	var wg sync.WaitGroup
	defer wg.Wait()
	slots := make(chan struct{}, 6)
	for {
		c, err := listener.Accept()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		select {
		case slots <- struct{}{}:
		default:
			c.Close()
			continue
		}
		wg.Add(1)
		go func(c net.Conn) {
			defer wg.Done()
			defer func() { <-slots }()
			defer c.Close()
			abort := context.AfterFunc(ctx, func() { c.Close() })
			defer abort()
			t := tls.Server(c, cfg)
			_ = t.SetDeadline(time.Now().Add(5 * time.Second))
			key := make([]byte, 32)
			if _, e := io.ReadFull(t, key); e != nil || subtle.ConstantTimeCompare(secret, key) != 1 {
				return
			}
			if _, e := t.Write([]byte{1}); e != nil {
				return
			}
			p := &peer{s: s, c: t}
			defer p.drop()
			p.run(ctx)
		}(c)
	}
}
func (p *peer) drop() {
	if p.done != nil {
		close(p.done)
	}
	if p.file != nil {
		p.file.Close()
	}
	s := p.s
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.current == p {
		s.current = nil
		log.Print("hook_offline")
	}
}
func (p *peer) run(ctx context.Context) {
	for ctx.Err() == nil {
		_ = p.c.SetDeadline(time.Now().Add(25 * time.Second))
		var n uint32
		if binary.Read(p.c, binary.BigEndian, &n) != nil || n < 2 || n > 196608 {
			return
		}
		data := make([]byte, n)
		if _, e := io.ReadFull(p.c, data); e != nil {
			return
		}
		var m message
		if !utf8.Valid(data) || json.Unmarshal(data, &m) != nil {
			return
		}
		// Only an outstanding M4 read can extend a control frame with raw
		// bytes. Consume them before handle rechecks the session. No service
		// lock is held while receiving bytes from the peer.
		if m.Op == "piece" && !p.readPiece(m) {
			return
		}
		res, e := p.handle(ctx, m)
		if e != nil {
			if errors.Is(e, model.ErrNotFound) || errors.Is(e, model.ErrExpired) || errors.Is(e, model.ErrConflict) || errors.Is(e, model.ErrForbidden) {
				res = reply{"op": "denied"}
			} else {
				log.Print("hook_request_rejected")
				return
			}
		}
		data, e = json.Marshal(res)
		if e != nil || len(data) > 196608 || binary.Write(p.c, binary.BigEndian, uint32(len(data))) != nil {
			return
		}
		if _, e = p.c.Write(data); e != nil {
			return
		}
	}
}
func (p *peer) enter(ctx context.Context, m message) (reply, error) {
	s := p.s
	s.mu.Lock()
	defer s.mu.Unlock()
	if ctx.Err() != nil || m.UID != 99910355 || m.Build != 3240 || !accountPattern.MatchString(m.Account) || p.b.Epoch != 0 {
		return nil, model.ErrBinding
	}
	b, err := s.Bind(s.install, m.Account)
	if err != nil {
		return nil, err
	}
	if s.current != nil {
		s.current.c.Close()
	}
	if s.bound != b {
		s.typingLeases = nil
	}
	s.current = p
	s.bound = b
	s.last = time.Now().UTC()
	p.b = b
	p.m3 = m.M3
	if p.m3 {
		p.done = make(chan struct{})
		p.directory = make(chan *directoryCall, 8)
		if m.Typing {
			p.typings = make(chan *typingCall)
			if s.typingLeases == nil {
				s.typingLeases = make(map[string]typingLease)
			}
		}
		if m.M4 {
			p.fetches = make(chan *fetchCall, 4)
			p.support.Phase2 = m.Phase2
			p.voiceText = p.support.Phase2 && m.VoiceText
			p.quotedMedia = p.support.Phase2 && m.QuotedMedia
			p.roomGrants = p.support.Phase2 && m.RoomGrants
			p.support.RoomMention = p.support.Phase2 && m.RoomMention
			p.support.RoomMentionBatch = p.support.RoomMention && m.RoomMentionBatch
			if m.Applications {
				p.applications = make(chan *friendCall, 4)
			}
			if m.Favorites {
				p.favorites = make(chan *favoriteCall, 4)
			}
		}
	}
	s.power = "unverified"
	log.Printf("hook_bound_3240_999 typing=%t", p.typings != nil)
	return reply{"op": "bound", "binding": b, "phase2": p.support.Phase2, "voice_text": p.voiceText,
		"quoted_media": p.quotedMedia, "room_grants": p.roomGrants,
		"friend_requests": p.applications != nil, "favorites": p.favorites != nil, "pre_submit_failure": true, "typing": p.typings != nil,
		"room_mention": p.support.RoomMention, "room_mention_batch": p.support.RoomMentionBatch}, nil
}

func (p *peer) handle(ctx context.Context, m message) (reply, error) {
	if m.Op == "hello" {
		return p.enter(ctx, m)
	}
	s := p.s
	s.mu.Lock()
	if s.current != p || p.b != m.Binding || m.Account != p.b.AccountID {
		s.mu.Unlock()
		return nil, model.ErrBinding
	}
	s.last = time.Now().UTC()
	if m.Op == "poll" && m.Lease != nil {
		s.power = "unconfirmed"
		if *m.Lease {
			s.power = "registered"
		}
	}
	if m.Op == "logout" {
		_, e := s.Rebind(s.install, "locked")
		s.bound = model.Binding{}
		s.current = nil
		s.mu.Unlock()
		return reply{"op": "locked"}, e
	}
	if p.fetch != nil {
		s.mu.Unlock()
		return p.receiveFetch(m)
	}
	if p.application != nil || m.Op == "friend_requests" {
		defer s.mu.Unlock()
		return p.completeFriend(m)
	}
	if p.favorite != nil || m.Op == "favorites" {
		defer s.mu.Unlock()
		return p.completeFavorite(m)
	}
	if p.page != nil || p.scan != nil || m.Op == "page" || m.Op == "incoming" {
		defer s.mu.Unlock()
		return p.completeRead(m)
	}
	if m.Op == "typing" {
		defer s.mu.Unlock()
		return p.completeTyping(m), nil
	}
	if p.typing != nil {
		// A dropped typing reply must never hold up subsequent normal work.
		p.typing.result <- model.ErrOffline
		p.typing = nil
	}
	s.mu.Unlock()
	if m.Op == "poll" {
		if p.file != nil {
			p.file.Close()
			p.file = nil
		}
		p.task = model.Work{}
		p.query = false
		return p.poll(ctx)
	}
	if m.Op == "report" {
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.current != p || s.bound != p.b {
			return nil, model.ErrBinding
		}
		if m.Native != "" && !nativePattern.MatchString(m.Native) {
			return nil, model.ErrInvalid
		}
		if m.ID == "" || m.Permit == "" || m.ID != p.task.Action.ActionID || m.Permit != p.task.Permit {
			return nil, model.ErrConflict
		}
		if p.query && (m.Native != p.task.NativeID || m.State == "submitting") {
			return nil, model.ErrConflict
		}
		a, e := s.Report(model.Report{Binding: p.b, ActionID: m.ID, Permit: m.Permit, NativeID: m.Native, State: m.State, ReasonCode: m.Reason})
		return reply{"op": "recorded", "state": a.State}, e
	}
	if m.ID == "" || m.ID != p.task.Action.ActionID {
		if m.Op == "decline" {
			return nil, model.ErrConflict
		}
		return nil, model.ErrInvalid
	}
	switch m.Op {
	case "chunk":
		if p.file == nil || m.Offset < 0 || m.Offset >= p.size {
			return nil, model.ErrInvalid
		}
		chunk := make([]byte, 96*1024)
		n, e := p.file.ReadAt(chunk, m.Offset)
		if e != nil && e != io.EOF || n == 0 {
			return nil, model.ErrInvalid
		}
		return reply{"op": "chunk", "bytes": chunk[:n]}, nil
	case "permit", "decline":
		s.mu.Lock()
		defer s.mu.Unlock()
		if p.query || p.task.Permit != "" || s.current != p || p.b != s.bound || !p.validWork(p.task) {
			return nil, model.ErrConflict
		}
		// The paired worker can decline only its own unpermitted native
		// preparation, e.g. if the recipient is no longer a friend.
		if m.Op == "decline" {
			if isHelper(p.task.Request.Target) {
				return nil, model.ErrConflict
			}
			a, err := s.Decline(p.task.Client, p.b, m.ID, m.Reason)
			if err != nil {
				return nil, err
			}
			p.task = model.Work{}
			return reply{"op": "recorded", "state": a.State}, nil
		}
		w, e := s.Permit(p.b, m.ID)
		if e != nil {
			return nil, e
		}
		if !p.validWork(w) || w.Request.Target != p.task.Request.Target || !w.Request.Content.Equal(p.task.Request.Content) ||
			w.Client != p.task.Client || w.QuoteMessageID != p.task.QuoteMessageID {
			return nil, model.ErrBinding
		}
		p.task = w
		resp := reply{"op": "permit", "id": m.ID, "permit": w.Permit, "target": w.Request.Target.ID, "controlled": !isHelper(w.Request.Target)}
		if w.QuoteMessageID != "" {
			resp["quote_message_id"] = w.QuoteMessageID
		}
		if c := w.Request.Content; c.Type == "mention" {
			if c.MemberIDs != nil {
				resp["member_ids"] = c.MemberIDs
			} else {
				resp["member_id"] = c.MemberID
			}
		}
		return resp, nil
	}
	return nil, model.ErrInvalid
}

func (p *peer) poll(ctx context.Context) (reply, error) {
	s := p.s
	// Always give outgoing work a turn after a directory or inbox request.
	if p.m3 && !p.lastExtra {
		if task, err := p.nextRead(); task != nil || err != nil {
			return task, err
		}
	}
	p.lastExtra = false
	var w model.Work
	// Bound the delay of new actions when late receipts are arriving in bulk.
	if !p.lastRead {
		select {
		case q := <-s.manual:
			if q.Action.Binding == p.b {
				fresh, err := s.LookupReconcile(q.Client, p.b, q.Action.ActionID)
				if err == nil {
					w = fresh
					p.query = true
				}
			}
		default:
		}
		if !p.query {
			qs, e := s.PendingReconcile(p.b, 1)
			if e != nil {
				return nil, e
			}
			if len(qs) > 0 {
				w = qs[0]
				p.query = true
			}
		}
	}
	p.lastRead = p.query
	if !p.query {
		var e error
		w, e = s.PrepareCompatible(p.b, p.support)
		if errors.Is(e, model.ErrNotFound) {
			return p.wait(ctx)
		}
		if e != nil {
			return nil, e
		}
	}
	r := w.Request
	if (!p.m3 && !isHelper(r.Target)) || !p.support.Supports(r) {
		// Do not expose any controlled work to a legacy peer.
		return p.wait(ctx)
	}
	if !p.validWork(w) {
		return nil, model.ErrBinding
	}
	resp := reply{"op": "prepare", "binding": p.b, "id": w.Action.ActionID, "target": r.Target.ID, "controlled": !isHelper(r.Target), "content": r.Content, "until": r.Deadline.UnixMilli()}
	if p.query {
		resp["op"] = "query"
		resp["native"] = w.NativeID
		resp["permit"] = w.Permit
	}
	if w.QuoteMessageID != "" {
		resp["quote_message_id"] = w.QuoteMessageID
	}
	// Video receipts use the recorded native row and SHA-256.
	// Never reopen a payload for those probes. Its upload may have expired.
	if r.Content.HasMedia() && !(p.query && model.RequiresPhase2(r.Content.Type)) {
		path, name, _, e := s.files.Resolve(w.Client, p.b, r.Content)
		if e != nil {
			if !p.query {
				_, _ = s.Cancel(w.Client, p.b, w.Action.ActionID)
			}
			return reply{"op": "idle"}, nil
		}
		f, e := os.Open(path)
		if e != nil {
			return nil, e
		}
		p.file = f
		st, e := f.Stat()
		if e != nil {
			return nil, e
		}
		p.size = st.Size()
		resp["filename"] = name
		resp["size"] = p.size
	}
	p.task = w
	return resp, nil
}
