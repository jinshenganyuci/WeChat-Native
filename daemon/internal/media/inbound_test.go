package media

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/jpeg"
	"image/png"
	"io"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

const mediaTestEvent = "event-1"

type eventFixture struct {
	b            model.Binding
	in           model.Inbound
	data         []byte
	info         model.Attachment
	fetches      int
	allowed      bool
	after        func()
	afterReserve func()
}

func attachmentFixture(b model.Binding, kind, mime, name string, data []byte) *eventFixture {
	return &eventFixture{
		b: b, in: model.Inbound{LocalID: 531, MessageID: "1802", Kind: kind, MediaUntil: time.Now().UTC().Add(time.Hour)},
		data: data, allowed: true,
		info: model.Attachment{State: "ready", Kind: kind, Size: int64(len(data)), SHA256: fmt.Sprintf("%x", sha256.Sum256(data)),
			Filename: name, MIME: mime},
	}
}

func (f *eventFixture) InboundMedia(client string, b model.Binding, id string) (model.Inbound, error) {
	if b != f.b {
		return model.Inbound{}, model.ErrBinding
	}
	if !f.allowed || client != model.NativeClient || id != mediaTestEvent {
		return model.Inbound{}, model.ErrNotFound
	}
	return f.in, nil
}

func (f *eventFixture) FetchMedia(ctx context.Context, client string, b model.Binding, id string, w io.Writer) (model.Attachment, error) {
	f.fetches++
	if _, err := f.InboundMedia(client, b, id); err != nil {
		return model.Attachment{}, err
	}
	if f.info.State != "ready" {
		return f.info, ctx.Err()
	}
	if sink, ok := w.(interface{ ReserveAttachment(model.Attachment) error }); ok {
		if err := sink.ReserveAttachment(f.info); err != nil {
			return model.Attachment{}, err
		}
	}
	if f.afterReserve != nil {
		f.afterReserve()
	}
	if _, err := w.Write(f.data); err != nil {
		return model.Attachment{}, err
	}
	if f.after != nil {
		f.after()
	}
	return f.info, ctx.Err()
}

func (f *eventFixture) request(t *testing.T, s *Store, method, path string, want int, span string) *httptest.ResponseRecorder {
	t.Helper()
	r := httptest.NewRequest(method, "/v1/"+path, nil)
	if span != "" {
		r.Header.Set("Range", span)
	}
	w := httptest.NewRecorder()
	s.WithEvents(f)(w, r, model.NativeClient, f.b)
	if w.Code != want {
		t.Fatalf("%s %s: want %d got %d %.120s", method, path, want, w.Code, w.Body.String())
	}
	return w
}

func TestIncomingReferencesAreBoundReadOnlyAndResumable(t *testing.T) {
	s, d := newStoreFixture(t)
	var pngData, jpegData bytes.Buffer
	img := image.NewRGBA(image.Rect(0, 0, 2, 2))
	if err := png.Encode(&pngData, img); err != nil {
		t.Fatal(err)
	}
	if err := jpeg.Encode(&jpegData, img, nil); err != nil {
		t.Fatal(err)
	}
	for _, src := range []*eventFixture{
		attachmentFixture(d.Binding, "image", "image/png", "图片 1.png", pngData.Bytes()),
		attachmentFixture(d.Binding, "native_gif", "image/gif", "动图.gif", formatTestGIF(t, 2)),
		attachmentFixture(d.Binding, "native_gif", "image/png", "静态表情.png", pngData.Bytes()),
		attachmentFixture(d.Binding, "native_gif", "image/jpeg", "自定义表情.jpg", jpegData.Bytes()),
		attachmentFixture(d.Binding, "native_gif", "image/webp", "商店表情.webp", stickerBytes(t, animatedWebP)),
		attachmentFixture(d.Binding, "file", "application/octet-stream", "operations.md", bytes.Repeat([]byte("# doc\n"), 1707)),
		attachmentFixture(d.Binding, "file", "application/octet-stream", "项目 甲 #2 + & (附件).bin", []byte("0123456789")),
		attachmentFixture(d.Binding, "video", "video/mp4", "视频.mp4", videoExample()),
	} {
		if !ValidAttachmentHeader(d.Binding, src.info) {
			t.Fatal("valid attachment envelope rejected")
		}
		if src.in.Kind == "native_gif" && src.info.MIME != "image/gif" {
			if _, _, err := s.create(model.NativeClient, incomingDeclaration(d.Binding, src.info)); !errors.Is(err, errFormat) {
				t.Fatal("sticker encoding became an outbound GIF", src.info.MIME, err)
			}
		}
		s, err := Open(filepath.Join(s.dir, src.in.Kind+filepath.Ext(src.info.Filename)))
		if err != nil {
			t.Fatal(err)
		}
		const resolve = "events/" + mediaTestEvent + "/media"
		w := src.request(t, s, "POST", resolve, 200, "")
		var result map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil {
			t.Fatal(err)
		}
		ref, ok := result["media_id"].(string)
		if !ok || !strings.HasPrefix(ref, "m_") || result["state"] != "ready" || result["kind"] != src.in.Kind ||
			result["sha256"] != src.info.SHA256 || result["filename"] != src.info.Filename ||
			result["bytes"] != float64(len(src.data)) || result["mime_type"] != src.info.MIME ||
			result["quality"] != "original" || result["event_id"] != mediaTestEvent ||
			result["expires_at"] != src.in.MediaUntil.Format(time.RFC3339Nano) ||
			strings.Contains(w.Body.String(), "local_id") || strings.Contains(w.Body.String(), s.dir) {
			t.Fatalf("bad attachment metadata %v", result)
		}
		rows, err := s.load()
		if err != nil || len(rows) != 1 || rows[strings.TrimPrefix(ref, "m_")].validate() != nil {
			t.Fatal("non-legacy catalog declaration during upgrade", err)
		}
		s, err = Open(s.dir)
		if err != nil {
			t.Fatal(err)
		}
		w = src.request(t, s, "POST", resolve, 200, "")
		if !strings.Contains(w.Body.String(), ref) || src.fetches != 1 {
			t.Fatal("lost response created another copy")
		}
		path := "media/" + ref
		if got := src.request(t, s, "GET", path, 200, ""); !bytes.Equal(got.Body.Bytes(), src.data) {
			t.Fatal("wrong original after restart")
		}
		w = src.request(t, s, "HEAD", path, 200, "")
		if w.Body.Len() != 0 || w.Header().Get("ETag") != `"`+src.info.SHA256+`"` {
			t.Fatal("missing strong ETag")
		}
		w = src.request(t, s, "GET", path, 206, "bytes=1-5")
		if !bytes.Equal(src.data[1:6], w.Body.Bytes()) || w.Header().Get("X-Content-SHA256") != src.info.SHA256 {
			t.Fatal("range did not refer to original bytes")
		}
		upload := "uploads/u_" + strings.TrimPrefix(ref, "m_")
		src.request(t, s, "POST", upload+"/complete", 404, "")
		src.request(t, s, "HEAD", upload, 404, "")
		content := model.Content{Type: src.in.Kind, MediaID: ref, SHA256: src.info.SHA256}
		if _, _, _, err = s.Resolve(model.NativeClient, d.Binding, content); !errors.Is(err, model.ErrNotFound) {
			t.Fatal("event attachment available for direct forwarding")
		}
		for _, client := range []string{"mac-lab", model.NativeClient} {
			w = httptest.NewRecorder()
			s.Serve(w, httptest.NewRequest("GET", "/v1/"+path, nil), client, d.Binding)
			if w.Code != 404 {
				t.Fatal("ordinary upload access could read an event")
			}
		}
		src.b.Epoch++
		src.request(t, s, "GET", path, 409, "")
		src.b.Epoch--
		src.allowed = false
		src.request(t, s, "POST", resolve, 404, "")
		src.request(t, s, "GET", path, 404, "bytes=3-")
		src.request(t, s, "HEAD", path, 404, "")
		if src.fetches != 1 {
			t.Fatal("denied request reached the peer")
		}
	}
}

// Original 3x2 solid-color WebP samples (VP8, lossless, alpha and animated).
const animatedWebP = "524946468600000057454250565038580a00000002000000020000010000414e494d06000000000000000000414e4d462a000000000000000000020000010000280000025650384c110000002f0240000007508f7217afff8188e87f0000414e4d4628000000000000000000020000010000280000005650384c0f0000002f024000000710d1fffe0722a2ff0100"

func stickerBytes(t *testing.T, encoded string) []byte {
	t.Helper()
	raw, err := hex.DecodeString(encoded)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func TestStickerWebPBoundsAndContent(t *testing.T) {
	for _, encoded := range []string{
		"524946463800000057454250565038202c0000007001009d012a0300020001402625a0027401884000feeeff9dd27ea7fa2ffef60bfff760bfff760bfd6c0000",
		"524946461e000000574542505650384c110000002f0240000007508f7217afff8188e87f0000",
		"524946465a00000057454250565038580a00000010000000020000010000414c50480700000000dcdcdcdcdcdc00565038202c0000009001009d012a0300020001402625a00274ba00039800feeeff9f2291632b7ff7b05ffbd00ffbd00febe00000",
		animatedWebP,
	} {
		data := stickerBytes(t, encoded)
		if !validStickerWebP(bytes.NewReader(data), int64(len(data))) {
			t.Fatalf("valid WebP rejected: %s", data[12:16])
		}
		if validStickerWebP(bytes.NewReader(data), int64(len(data)-1)) {
			t.Fatal("truncated WebP accepted")
		}
	}
	s, d := newStoreFixture(t)
	const path = "events/" + mediaTestEvent + "/media"
	for _, at := range []int{0, 4, 8, 12, 16, 20, 48, 52, 58, 68, 72, 76} {
		data := stickerBytes(t, animatedWebP)
		data[at] = 0xff // signature, length, frame, canvas bounds or codec
		f := attachmentFixture(d.Binding, "native_gif", "image/webp", "sticker.webp", data)
		f.request(t, s, "POST", path, 422, "")
	}
	for _, mime := range []string{"image/png", "image/jpeg", "image/webp"} {
		f := attachmentFixture(d.Binding, "native_gif", mime, "wrong", formatTestGIF(t, 1))
		f.request(t, s, "POST", path, 422, "")
	}
	if rows, err := s.load(); err != nil || len(rows) != 0 {
		t.Fatal("invalid stickers occupied the media catalog", err)
	}
}

func TestEventStagingRejectsIncompleteAndUnauthorizedFiles(t *testing.T) {
	s, d := newStoreFixture(t)
	const path = "events/" + mediaTestEvent + "/media"
	for _, tc := range []struct {
		mutate func(*eventFixture)
		status int
		code   string
	}{
		{func(f *eventFixture) { f.info.State = "thumbnail" }, 200, "thumbnail"},
		{func(f *eventFixture) { f.info.State = "unavailable" }, 200, "unavailable"},
		{func(f *eventFixture) { f.info.State = "pending" }, 200, "pending"},
		{func(f *eventFixture) { f.info.State = "too_large" }, 413, "payload_too_large"},
		{func(f *eventFixture) { f.info.Size++ }, 409, "length_mismatch"},
		{func(f *eventFixture) { f.info.SHA256 = strings.Repeat("a", 64) }, 409, "digest_mismatch"},
		{func(f *eventFixture) { f.info.Filename = "../x" }, 400, "invalid_request"},
		{func(f *eventFixture) { f.info.Kind = "image" }, 422, "invalid_content"},
		{func(f *eventFixture) { f.after = func() { f.allowed = false } }, 404, "not_found"},
	} {
		f := attachmentFixture(d.Binding, "file", "text/plain", "report.txt", []byte("test"))
		tc.mutate(f)
		w := f.request(t, s, "POST", path, tc.status, "")
		body := w.Body.String()
		if !strings.Contains(body, tc.code) || strings.Contains(body, "media_id") || strings.Contains(body, f.info.Filename) {
			t.Fatalf("unexpected state response %s", body)
		}
	}
	truncated := formatTestGIF(t, 1)
	f := attachmentFixture(d.Binding, "native_gif", "image/gif", "a.gif", truncated[:len(truncated)-1])
	f.request(t, s, "POST", path, 422, "")
	if blobs, err := filepath.Glob(filepath.Join(s.dir, "*.blob")); err != nil || len(blobs) != 0 {
		t.Fatal("failed import left staged files")
	}
	f.request(t, s, "POST", "events/unknown/media", 404, "")
	f.request(t, s, "POST", "events/../media", 404, "")
	if f.fetches != 1 {
		t.Fatal("non-event reached the peer")
	}
}

func TestEventStagingQuotaAndTamper(t *testing.T) {
	s, d := newStoreFixture(t)
	f := attachmentFixture(d.Binding, d.Kind, d.MIME, d.Filename, []byte("test"))
	r := f.request(t, s, "POST", "events/"+mediaTestEvent+"/media", 200, "")
	var result map[string]any
	if err := json.Unmarshal(r.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	id := result["media_id"].(string)
	path := s.path(strings.TrimPrefix(id, "m_"))
	if err := os.WriteFile(path, []byte("oops"), 0600); err != nil {
		t.Fatal(err)
	}
	f.request(t, s, "GET", "media/"+id, 409, "")
	now := time.Now().Add(2 * time.Hour)
	s.now = func() time.Time { return now }
	f.request(t, s, "GET", "media/"+id, 410, "")
	if err := s.Prune(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("expired attachment retained")
	}
	w := &boundedFile{remaining: 2}
	if n, err := w.Write(f.data); n != 0 || !errors.Is(err, errLarge) {
		t.Fatal("staging exceeded attachment limit")
	}
}

func TestStagingSharesReservationsWithOtherStoreHandles(t *testing.T) {
	s, d := newStoreFixture(t)
	other, err := Open(s.dir)
	if err != nil {
		t.Fatal(err)
	}
	free := int64(20)
	s.freeBytes = func() (int64, error) { return diskReserve + free, nil }
	other.freeBytes = s.freeBytes
	d.Bytes = 5
	if _, _, err := s.create("client", d); err != nil {
		t.Fatal(err)
	}
	f := attachmentFixture(d.Binding, d.Kind, d.MIME, d.Filename, []byte("0123456789"))
	f.afterReserve = func() {
		d.Bytes = 6
		if _, _, err := other.create("client", d); !errors.Is(err, model.ErrFull) {
			t.Fatalf("outgoing upload consumed reserved inbound space: %v", err)
		}
		f.request(t, other, "POST", "events/"+mediaTestEvent+"/media", 200, "")
		if f.fetches != 1 {
			t.Fatal("started a duplicate inbound fetch")
		}
	}
	f.after = func() { free -= int64(len(f.data)) }
	f.request(t, s, "POST", "events/"+mediaTestEvent+"/media", 200, "")
	d.Bytes = 5
	if _, _, err := other.create("client", d); err != nil {
		t.Fatalf("published inbound bytes were counted twice: %v", err)
	}
}

type revokingDownload struct {
	*httptest.ResponseRecorder
	src *eventFixture
}

func (w revokingDownload) Write(p []byte) (int, error) {
	w.src.allowed = false
	return w.ResponseRecorder.Write(p)
}

func TestEventDownloadRechecksGrantMidStream(t *testing.T) {
	s, d := newStoreFixture(t)
	f := attachmentFixture(d.Binding, d.Kind, d.MIME, d.Filename, bytes.Repeat([]byte{9}, 2<<20))
	r := f.request(t, s, "POST", "events/"+mediaTestEvent+"/media", 200, "")
	var info struct {
		ID string `json:"media_id"`
	}
	if err := json.Unmarshal(r.Body.Bytes(), &info); err != nil {
		t.Fatal(err)
	}
	w := revokingDownload{httptest.NewRecorder(), f}
	req := httptest.NewRequest("GET", "/v1/media/"+info.ID, nil)
	s.WithEvents(f)(w, req, model.NativeClient, d.Binding)
	if w.Code != 200 || w.Body.Len() != 1<<20 || w.Header().Get("Content-Length") != "2097152" {
		t.Fatalf("did not cut off revoked stream: %d status, %d bytes", w.Code, w.Body.Len())
	}
	f.request(t, s, "GET", "media/"+info.ID, 404, "bytes=1048576-")
}

func TestLegacyVoiceEntriesDoNotExposeRawAudioAfterUpgrade(t *testing.T) {
	s, d := newStoreFixture(t)
	src := attachmentFixture(d.Binding, "voice", "audio/silk", "旧语音.silk", []byte("legacy fixture"))
	id := strings.Repeat("a", 32)
	if err := os.WriteFile(s.path(id), src.data, 0600); err != nil {
		t.Fatal(err)
	}
	r := record{declaration: incomingDeclaration(d.Binding, src.info),
		Client: model.NativeClient, EventID: mediaTestEvent, Offset: src.info.Size,
		Expires: src.in.MediaUntil, Published: true}
	if err := s.save(index{id: r}); err != nil {
		t.Fatal(err)
	}
	s, err := Open(s.dir)
	if err != nil {
		t.Fatal("legacy items broke media startup", err)
	}
	src.request(t, s, "POST", "events/"+mediaTestEvent+"/media", 404, "")
	src.request(t, s, "GET", "media/m_"+id, 404, "")
	if src.fetches != 0 || ValidAttachmentHeader(d.Binding, src.info) {
		t.Fatal("legacy raw audio was fetchable")
	}
}
