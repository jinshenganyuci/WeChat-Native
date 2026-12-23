package bridge

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"hash"
	"io"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

const pieceLimit = 96 << 10

type fetchResult struct {
	file model.Attachment
	text string
	err  error
}

// A transfer lives on one connection. Only the peer mutates the attachment
// metadata and rolling hash. The HTTP caller can withdraw its sink at any time.
type fetchCall struct {
	ctx        context.Context
	event      string
	id         string
	result     chan fetchResult
	transcript bool

	mu     sync.Mutex
	writer io.Writer

	file   model.Attachment
	buf    []byte
	digest hash.Hash
	offset int64
}

// FetchMedia writes to private staging only. Until this returns a ready,
// verified result the caller must discard all bytes, including on cancellation.
func (s *Service) FetchMedia(ctx context.Context, client string, b model.Binding, eventID string, writer io.Writer) (model.Attachment, error) {
	if writer == nil {
		return model.Attachment{}, model.ErrInvalid
	}
	result, err := s.fetch(ctx, client, b, eventID, writer, false)
	return result.file, err
}

func (s *Service) Transcript(ctx context.Context, client string, b model.Binding, eventID string) (model.VoiceTranscript, error) {
	result, err := s.fetch(ctx, client, b, eventID, nil, true)
	if err != nil {
		return model.VoiceTranscript{}, err
	}
	return model.VoiceTranscript{Binding: b, EventID: eventID, State: result.file.State, Text: result.text}, nil
}

func (s *Service) fetch(ctx context.Context, client string, b model.Binding, eventID string, writer io.Writer, transcript bool) (fetchResult, error) {
	var empty fetchResult
	if client != model.NativeClient {
		return empty, model.ErrForbidden
	}
	s.mu.Lock()
	p, current, last := s.current, s.bound, s.last
	s.mu.Unlock()
	if current != b {
		return empty, model.ErrBinding
	}
	src, err := s.InboundMedia(client, b, eventID)
	if err != nil {
		return empty, err
	}
	if transcript != (src.Kind == "voice") {
		return empty, model.ErrNotFound
	}
	if p == nil || time.Since(last) >= 14*time.Second || ctx.Err() != nil {
		return empty, model.ErrOffline
	}
	if transcript && !p.voiceText {
		return empty, model.ErrUnsupported
	}
	if p.fetches == nil {
		return empty, model.ErrOffline
	}
	if (src.QuotedMedia && !p.quotedMedia) || (src.RoomGrant && !p.roomGrants) {
		return empty, model.ErrUnsupported
	}
	if !p.support.Phase2 && model.RequiresPhase2(src.Kind) {
		return empty, model.ErrUnsupported
	}
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return empty, err
	}
	timeout := 55 * time.Second
	if transcript {
		timeout = 8 * time.Second
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	call := &fetchCall{ctx: ctx, event: eventID, id: hex.EncodeToString(nonce[:]), writer: writer, transcript: transcript, result: make(chan fetchResult, 1)}
	defer func() {
		// A canceled HTTP handler can close its staging file as soon as we
		// return, even if a final piece was already in flight on this peer.
		call.mu.Lock()
		call.writer = nil
		call.mu.Unlock()
	}()
	select {
	case p.fetches <- call:
	default:
		return empty, model.ErrFull
	}
	select {
	case <-ctx.Done():
		return empty, model.ErrOffline
	case <-p.done:
		return empty, model.ErrOffline
	case result := <-call.result:
		if result.err != nil {
			return empty, result.err
		}
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.bound != b {
			return empty, model.ErrBinding
		}
		if s.current != p || ctx.Err() != nil {
			return empty, model.ErrOffline
		}
		if _, err := s.InboundMedia(client, b, eventID); err != nil {
			return empty, err
		}
		return result, nil
	}
}

func (p *peer) requestFetch(call *fetchCall) reply {
	p.s.mu.Lock()
	defer p.s.mu.Unlock()
	if call.ctx.Err() != nil {
		return reply{"op": "idle"}
	}
	if p.s.current != p || p.s.bound != p.b {
		call.result <- fetchResult{err: model.ErrOffline}
		return reply{"op": "idle"}
	}
	// Resolve again after queueing. All lookup fields originate in a committed
	// native event. No HTTP caller supplies a filename, local row ID or path.
	// Commit the one-time permission before the frame leaves this process.
	// An ambiguous disconnect can never authorize a second native download.
	claim := p.s.ClaimDownload
	if call.transcript {
		claim = p.s.ClaimTranscript
	}
	src, start, err := claim(model.NativeClient, p.b, call.event)
	if err != nil {
		call.result <- fetchResult{err: err}
		return reply{"op": "idle"}
	}
	call.file.Kind = src.Kind
	p.fetch = call
	p.lastExtra = true
	request := reply{"op": "fetch", "binding": p.b, "id": call.id, "kind": src.Kind,
		"start_download": start,
		"local_id":       src.LocalID, "message_id": src.MessageID, "target": src.Conversation.ID, "sender_id": src.SenderID}
	if src.QuotedMedia {
		request["quoted_message_id"] = src.Quoted.MessageID
	}
	if src.RoomGrant {
		request["room_grant"] = true
	}
	return request
}

// Each piece has a small JSON header followed by exactly length raw bytes on
// the authenticated TLS stream. A framing error closes the connection.
func (p *peer) readPiece(m message) bool {
	f := p.fetch
	if f == nil || m.Length <= 0 || m.Length > len(f.buf) || m.ID != f.id {
		return false
	}
	_, err := io.ReadFull(p.c, f.buf[:m.Length])
	return err == nil
}

func (f *fetchCall) appendPiece(data []byte) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.writer == nil || f.ctx.Err() != nil {
		return model.ErrOffline
	}
	n, err := f.writer.Write(data)
	if err != nil {
		return err
	}
	if n != len(data) {
		return io.ErrShortWrite
	}
	f.digest.Write(data)
	f.offset += int64(n)
	return nil
}

func (f *fetchCall) reserveAttachment() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.writer == nil || f.ctx.Err() != nil {
		return model.ErrOffline
	}
	if sink, ok := f.writer.(interface{ ReserveAttachment(model.Attachment) error }); ok {
		return sink.ReserveAttachment(f.file)
	}
	return nil
}

func (p *peer) endFetch(file model.Attachment, err error) (reply, error) {
	return p.completeFetch(fetchResult{file: file, err: err})
}

func (p *peer) completeFetch(result fetchResult) (reply, error) {
	p.fetch.result <- result
	p.fetch = nil
	if result.err != nil {
		return reply{"op": "denied"}, nil
	}
	return reply{"op": "recorded"}, nil
}

func (p *peer) receiveFetch(m message) (reply, error) {
	f := p.fetch
	var empty model.Attachment
	if m.ID != f.id || f.ctx.Err() != nil {
		return p.endFetch(empty, model.ErrOffline)
	}
	// A revocation, including revoke-then-regrant, invalidates the original
	// event. Do not continue staging it or let an old finish publish it.
	if _, err := p.s.InboundMedia(model.NativeClient, p.b, f.event); err != nil {
		return p.endFetch(empty, err)
	}
	if f.transcript {
		if m.Op != "transcript" {
			return p.endFetch(empty, model.ErrInvalid)
		}
		result := fetchResult{file: model.Attachment{State: m.State, Kind: "voice"}}
		switch m.State {
		case "ready":
			if m.Text == nil || !validVoiceText(*m.Text) {
				return p.endFetch(empty, model.ErrInvalid)
			}
			result.text = *m.Text
		case "pending", "unavailable":
			if m.Text != nil {
				return p.endFetch(empty, model.ErrInvalid)
			}
		default:
			return p.endFetch(empty, model.ErrInvalid)
		}
		return p.completeFetch(result)
	}
	switch m.Op {
	case "attachment":
		switch m.State {
		case "thumbnail", "pending", "unavailable", "too_large":
			return p.endFetch(model.Attachment{State: m.State, Kind: f.file.Kind}, nil)
		case "ready":
			if f.digest != nil {
				return p.endFetch(empty, model.ErrInvalid)
			}
			f.file.State, f.file.Size, f.file.Filename, f.file.MIME = m.State, m.Size, m.Filename, m.MIME
			if !media.ValidAttachmentHeader(p.b, f.file) {
				return p.endFetch(empty, model.ErrInvalid)
			}
			if err := f.reserveAttachment(); err != nil {
				return p.endFetch(empty, err)
			}
			f.digest = sha256.New()
			f.buf = make([]byte, pieceLimit)
		default:
			return p.endFetch(empty, model.ErrInvalid)
		}
	case "piece":
		if f.digest == nil || m.Offset != f.offset || m.Length <= 0 || m.Length > len(f.buf) || int64(m.Length) > f.file.Size-f.offset {
			return p.endFetch(empty, model.ErrInvalid)
		}
		if err := f.appendPiece(f.buf[:m.Length]); err != nil {
			return p.endFetch(empty, err)
		}
	case "finish":
		if f.digest == nil || f.offset != f.file.Size || hex.EncodeToString(f.digest.Sum(nil)) != m.SHA256 {
			return p.endFetch(empty, model.ErrInvalid)
		}
		f.file.SHA256 = m.SHA256
		return p.endFetch(f.file, nil)
	default:
		return nil, model.ErrInvalid
	}
	return reply{"op": "recorded"}, nil
}

func validVoiceText(text string) bool {
	return utf8.ValidString(text) && utf8.RuneCountInString(text) <= 8000 &&
		strings.TrimSpace(text) != "" && strings.IndexFunc(text, unicode.IsControl) < 0
}
