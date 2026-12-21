package bridge

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

type captureLab struct {
	*ipcLab
	c     *tls.Conn
	b     model.Binding
	event string
	kind  string
	asked bool
}

func newCapture(t *testing.T, kind string) *captureLab {
	t.Helper()
	l := startIPC(t, t.TempDir())
	c := l.pair(t)
	phase2 := model.RequiresPhase2(kind)
	bound := exchange(t, c, message{Op: "hello", Account: strings.Repeat("a", 64), UID: 99910355, Build: 3240, M3: true, M4: true, Phase2: phase2, VoiceText: kind == "voice"}, "bound")
	if bound.Phase2 != phase2 || bound.VoiceText != (kind == "voice") {
		t.Fatal("wrong capability negotiation")
	}
	b := bound.Binding
	if err := l.Store.ReplacePeople(model.NativeClient, b, []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	after, _, gen, err := l.Inbox(b)
	if err != nil || after != -1 {
		t.Fatal("missing initial grant watermark", err)
	}
	if err := l.AcceptInbox(b, after, gen, 10, nil); err != nil {
		t.Fatal(err)
	}
	probe := hookCommand(b, "poll", "")
	if r := exchange(t, c, probe, "inbox"); string(r.After) != "10" || r.Phase2 != phase2 {
		t.Fatal("missing initial read")
	}
	item := model.Inbound{LocalID: 11, MessageID: "9223372036854775807", Direction: "incoming", Kind: kind,
		SenderID: "alice", Conversation: model.Target{Type: "contact", ID: "alice"}}
	m := hookCommand(b, "incoming", "")
	m.Items, _ = json.Marshal([]model.Inbound{item})
	m.After = &item.LocalID
	exchange(t, c, m, "recorded")
	page, err := l.Events(model.NativeClient, b, 0, 1)
	if err != nil || len(page.Items) != 1 {
		t.Fatal("missing media event", err)
	}
	return &captureLab{ipcLab: l, c: c, b: b, event: page.Items[0].EventID, kind: kind}
}

func (l *captureLab) start(t *testing.T, ctx context.Context, w io.Writer) (string, <-chan fetchResult) {
	t.Helper()
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	t.Cleanup(cancel)
	result := make(chan fetchResult, 1)
	go func() {
		if l.kind == "voice" {
			transcript, err := l.Transcript(ctx, model.NativeClient, l.b, l.event)
			result <- fetchResult{file: model.Attachment{State: transcript.State}, text: transcript.Text, err: err}
			return
		}
		file, err := l.FetchMedia(ctx, model.NativeClient, l.b, l.event, w)
		result <- fetchResult{file: file, err: err}
	}()
	r := exchange(t, l.c, hookCommand(l.b, "poll", ""), "fetch")
	if r.Binding != l.b || r.LocalID != 11 || r.MessageID != "9223372036854775807" || r.Kind != l.kind ||
		r.SenderID != "alice" || r.Target != "alice" || len(r.ID) != 32 || r.ID == l.event {
		t.Fatal("fetch did not resolve native event")
	}
	if r.StartDownload == nil || *r.StartDownload != (!l.asked && l.kind != "native_gif") {
		t.Fatal("wrong native download permission")
	}
	l.asked = true
	return r.ID, result
}

func TestFetchLostDownloadReplyNeverReissuesPermission(t *testing.T) {
	l := newCapture(t, "file")
	_, done := l.start(t, context.Background(), io.Discard)
	// Native may already have started the download. Disconnect before the
	// first response and rebind to the same account, then ask for it again.
	l.c.Close()
	if got := <-done; !errors.Is(got.err, model.ErrOffline) {
		t.Fatal("disconnect did not invalidate pending transfer", got)
	}
	l.c = l.pair(t)
	if r := exchange(t, l.c, message{Op: "hello", Account: l.b.AccountID, UID: 99910355, Build: 3240, M3: true, M4: true}, "bound"); r.Binding != l.b {
		t.Fatal("same account changed binding")
	}
	exchange(t, l.c, hookCommand(l.b, "poll", ""), "inbox")
	scan := hookCommand(l.b, "incoming", "")
	scan.Unavailable = true
	exchange(t, l.c, scan, "recorded")
	id, result := l.start(t, context.Background(), io.Discard)
	m := hookCommand(l.b, "attachment", id)
	m.State = "pending"
	exchange(t, l.c, m, "recorded")
	if got := <-result; got.err != nil || got.file.State != "pending" {
		t.Fatal("read-only retry failed", got)
	}
}

func (l *captureLab) piece(t *testing.T, id string, offset int64, data []byte, expect string) {
	t.Helper()
	m := hookCommand(l.b, "piece", id)
	m.Offset, m.Length = offset, len(data)
	r, err := ipcFrame(l.c, m, data)
	if err != nil || r.Op != expect {
		t.Fatalf("piece expected %s, got %s (%v)", expect, r.Op, err)
	}
}

func fileHeader(b model.Binding, id string, size int) message {
	m := hookCommand(b, "attachment", id)
	m.State, m.Size, m.Filename, m.MIME = "ready", int64(size), "报告 ① #&+.dat", "application/octet-stream"
	return m
}

func TestFetchBinaryMedia(t *testing.T) {
	l := newCapture(t, "file")
	ctx := context.Background()
	if _, err := l.FetchMedia(ctx, "mac-lab", l.b, l.event, io.Discard); !errors.Is(err, model.ErrForbidden) {
		t.Fatal("legacy peer authorized", err)
	}
	if _, err := l.FetchMedia(ctx, model.NativeClient, l.b, "11", io.Discard); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("native row ID accepted", err)
	}
	var dst bytes.Buffer
	id, done := l.start(t, ctx, &dst)
	data := bytes.Repeat([]byte{0, 0xff, 0x7e}, pieceLimit/3+1)
	header := fileHeader(l.b, id, len(data))
	exchange(t, l.c, header, "recorded")
	l.piece(t, id, 0, data[:pieceLimit], "recorded")
	l.piece(t, id, pieceLimit, data[pieceLimit:], "recorded")
	finish := hookCommand(l.b, "finish", id)
	sum := sha256.Sum256(data)
	finish.SHA256 = hex.EncodeToString(sum[:])
	exchange(t, l.c, finish, "recorded")
	got := <-done
	if got.err != nil || !bytes.Equal(data, dst.Bytes()) || got.file.Size != header.Size || got.file.SHA256 != finish.SHA256 ||
		got.file.State != "ready" || got.file.Kind != "file" || got.file.Filename != header.Filename || got.file.MIME != header.MIME {
		t.Fatal("bad attachment", got)
	}
	// An inbound transfer must never create an outbound action or permit.
	if _, err := l.Prepare(l.b); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("fetch created outgoing work", err)
	}
}

func TestFetchUnavailableAndLegacy(t *testing.T) {
	l := newCapture(t, "image")
	mediaCount := func() int {
		n := 0
		for _, c := range l.Capabilities() {
			if c.Direction == "receive" && c.Enabled && c.MaxBytes > 0 {
				n++
			}
		}
		return n
	}
	if mediaCount() != 3 {
		t.Fatal("missing M4 receive capabilities")
	}
	for _, state := range []string{"pending", "too_large", "unavailable", "thumbnail"} {
		var dst bytes.Buffer
		id, done := l.start(t, context.Background(), &dst)
		m := hookCommand(l.b, "attachment", id)
		m.State = state
		exchange(t, l.c, m, "recorded")
		if got := <-done; got.err != nil || got.file != (model.Attachment{State: state, Kind: "image"}) || dst.Len() != 0 {
			t.Fatal("non-original became readable", got)
		}
	}
	_, b := connectNative(t, l.ipcLab, "a")
	if mediaCount() != 0 {
		t.Fatal("M3 peer advertised M4 media")
	}
	if _, err := l.FetchMedia(context.Background(), model.NativeClient, b, l.event, io.Discard); !errors.Is(err, model.ErrOffline) {
		t.Fatal("M3 peer accepted M4 fetch", err)
	}
}

func TestPartialFetchDoesNotBlockQueuedSend(t *testing.T) {
	l := newCapture(t, "native_gif")
	id, done := l.start(t, context.Background(), io.Discard)
	header := fileHeader(l.b, id, 32)
	header.Filename, header.MIME = "测试.gif", "image/gif"
	exchange(t, l.c, header, "recorded")
	l.piece(t, id, 0, []byte("GIF89a"), "recorded")
	r := sendRequest(l.b)
	r.Target.ID, r.ReplyToEventID = "alice", l.event
	a, _, err := l.Submit(model.NativeClient, "queued-send", r)
	if err != nil {
		t.Fatal(err)
	}
	m := hookCommand(l.b, "attachment", id)
	m.State = "unavailable"
	exchange(t, l.c, m, "recorded")
	if got := <-done; got.err != nil || got.file.State != "unavailable" || got.file.Size != 0 || got.file.Filename != "" {
		t.Fatal("native cancellation published partial media", got)
	}
	if prep := exchange(t, l.c, hookCommand(l.b, "poll", ""), "prepare"); prep.ID != a.ActionID {
		t.Fatal("queued send did not resume")
	}
}

func TestFetchRefusesPartialOrStaleMedia(t *testing.T) {
	for _, test := range []string{"wrong-id", "path", "mime", "large", "offset", "overflow", "digest", "revoke", "switch", "cancel", "partial", "oversized-piece"} {
		t.Run(test, func(t *testing.T) {
			l := newCapture(t, "file")
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var dst bytes.Buffer
			id, done := l.start(t, ctx, &dst)
			header := fileHeader(l.b, id, 3)
			switch test {
			case "wrong-id":
				header.ID += "0"
			case "path":
				header.Filename = "../other-user"
			case "mime":
				header.MIME = "image/gif"
			case "large":
				header.Size = media.MaxBytes + 1
			}
			switch test {
			case "wrong-id", "path", "mime", "large":
				exchange(t, l.c, header, "denied")
			default:
				exchange(t, l.c, header, "recorded")
			}
			switch test {
			case "offset":
				l.piece(t, id, 1, []byte("ab"), "denied")
			case "overflow":
				l.piece(t, id, 0, []byte("abcd"), "denied")
			case "digest", "partial":
				if test == "digest" {
					l.piece(t, id, 0, []byte("abc"), "recorded")
				}
				finish := hookCommand(l.b, "finish", id)
				finish.SHA256 = strings.Repeat("0", 64)
				exchange(t, l.c, finish, "denied")
			case "revoke":
				if err := l.ReplacePeople(model.NativeClient, l.b, nil); err != nil {
					t.Fatal(err)
				}
				l.piece(t, id, 0, []byte("abc"), "denied")
			case "switch":
				connectNative(t, l.ipcLab, "b")
			case "cancel":
				cancel()
				l.piece(t, id, 0, []byte("abc"), "denied")
			case "oversized-piece":
				m := hookCommand(l.b, "piece", id)
				m.Length = pieceLimit + 1
				_, err := ipcExchange(l.c, m)
				rejected(t, err)
			}
			if got := <-done; got.err == nil || got.file != (model.Attachment{}) || (test != "digest" && dst.Len() != 0) {
				t.Fatal("published invalid media", got)
			}
		})
	}
}
