package media_test

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
)

type testAPIClient struct {
	store   *media.Store
	client  string
	binding model.Binding
}

func testAPIOpen(t *testing.T, dir string) testAPIClient {
	t.Helper()
	s, err := media.Open(filepath.Join(dir, "media"))
	if err != nil {
		t.Fatal(err)
	}
	return testAPIClient{
		store:   s,
		client:  "client-1",
		binding: model.Binding{LedgerID: "ledger", InstallationID: "install", AccountID: "account", Epoch: 1},
	}
}

func (a testAPIClient) testAPICall(method, path string, body io.Reader, headers ...string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, "/v1/"+path, body)
	if path == "uploads" {
		r.Header.Set("Content-Type", "application/json")
	} else {
		r.Header.Set("X-Ledger-Id", a.binding.LedgerID)
		r.Header.Set("X-Installation-Id", a.binding.InstallationID)
		r.Header.Set("X-Account-Id", a.binding.AccountID)
		r.Header.Set("X-Binding-Epoch", strconv.FormatInt(a.binding.Epoch, 10))
	}
	if method == "PATCH" {
		r.Header.Set("Content-Type", "application/octet-stream")
	}
	for i := 0; i < len(headers); i += 2 {
		r.Header.Add(headers[i], headers[i+1])
	}
	w := httptest.NewRecorder()
	a.store.Serve(w, r, a.client, a.binding)
	return w
}

func testAPIStatus(t *testing.T, w *httptest.ResponseRecorder, want ...int) {
	t.Helper()
	for _, code := range want {
		if w.Code == code {
			return
		}
	}
	t.Fatalf("status %d, want one of %v, body %q", w.Code, want, w.Body.String())
}

func testAPIDigest(data string) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(data)))
}

func testAPIManifest(b model.Binding, data, filename string) io.Reader {
	body, err := json.Marshal(map[string]any{
		"binding": b, "kind": "file", "filename": filename, "mime_type": "application/octet-stream",
		"bytes": len(data), "sha256": testAPIDigest(data),
	})
	if err != nil {
		panic(err)
	}
	return bytes.NewReader(body)
}

func (a testAPIClient) testAPICreate(t *testing.T, data string) string {
	t.Helper()
	w := a.testAPICall("POST", "uploads", testAPIManifest(a.binding, data, "分身.bin"))
	testAPIStatus(t, w, 201)
	var u struct {
		ID      string        `json:"upload_id"`
		Binding model.Binding `json:"binding"`
		Offset  *int64        `json:"offset"`
		Expires time.Time     `json:"expires_at"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &u); err != nil {
		t.Fatal(err)
	}
	if u.ID == "" || u.Binding != a.binding || u.Offset == nil || *u.Offset != 0 || !u.Expires.After(time.Now()) {
		t.Fatalf("incorrect upload metadata %+v", u)
	}
	return "uploads/" + u.ID
}

func (a testAPIClient) testAPIOffset(t *testing.T, path, want string) {
	t.Helper()
	w := a.testAPICall("HEAD", path, nil)
	testAPIStatus(t, w, 200)
	if got := w.Header().Get("Upload-Offset"); got != want || w.Body.Len() != 0 {
		t.Fatalf("offset %q, want %q with no body", got, want)
	}
}

func TestAPIReuseRequiresMatchingPublishedUploadAndExplicitOptIn(t *testing.T) {
	const data = "same file for several groups"
	dir := t.TempDir()
	a := testAPIOpen(t, dir)
	path := a.testAPICreate(t, data)
	check := func(peer testAPIClient, name, content string, hit bool) {
		t.Helper()
		w := peer.testAPICall("POST", "uploads", testAPIManifest(peer.binding, content, name), "X-Media-Reuse", "1")
		testAPIStatus(t, w, 201)
		var created struct {
			ID     string `json:"upload_id"`
			Offset int    `json:"offset"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil {
			t.Fatal(err)
		}
		if ("uploads/"+created.ID == path) != hit || (hit && created.Offset != len(data)) || (!hit && created.Offset != 0) {
			t.Fatalf("wrong reuse: %+v, expected hit=%t", created, hit)
		}
	}
	check(a, "分身.bin", data, false)
	testAPIStatus(t, a.testAPICall("PATCH", path, strings.NewReader(data), "Upload-Offset", "0"), 204)
	testAPIStatus(t, a.testAPICall("POST", path+"/complete", nil), 200)
	a = testAPIOpen(t, dir)
	check(a, "分身.bin", data, true)
	testAPIStatus(t, a.testAPICall("POST", path+"/complete", nil), 200)
	check(a, "new.bin", data, false)
	check(a, "分身.bin", strings.ToUpper(data), false)
	other := a
	other.binding.Epoch++
	check(other, "分身.bin", data, false)
	other = a
	other.client = "client-2"
	check(other, "分身.bin", data, false)
	if fresh := a.testAPICreate(t, data); fresh == path {
		t.Fatal("unexpected reuse for legacy client")
	}
	testAPIStatus(t, a.testAPICall("POST", "uploads", testAPIManifest(a.binding, data, "分身.bin"), "X-Media-Reuse", "2"), 400)
}

func TestAPIResumePublishAndResolve(t *testing.T) {
	const data = "abcdefghij"
	dir := t.TempDir()
	a := testAPIOpen(t, dir)
	path := a.testAPICreate(t, data)
	a.testAPIOffset(t, path, "0")
	w := a.testAPICall("PATCH", path, strings.NewReader(data[:4]), "Upload-Offset", "0")
	testAPIStatus(t, w, 204)
	if w.Header().Get("Upload-Offset") != "4" || w.Body.Len() != 0 {
		t.Fatal("missing durable offset after first PATCH")
	}
	a = testAPIOpen(t, dir)
	a.testAPIOffset(t, path, "4")
	testAPIStatus(t, a.testAPICall("POST", path+"/complete", nil), 409)
	testAPIStatus(t, a.testAPICall("PATCH", path, strings.NewReader(data[:4]), "Upload-Offset", "0"), 409)
	testAPIStatus(t, a.testAPICall("PATCH", path, strings.NewReader(data[4:]+"!"), "Upload-Offset", "4"), 409, 413)
	a.testAPIOffset(t, path, "4")
	content := model.Content{Type: "file", SHA256: testAPIDigest(data), MediaID: strings.TrimPrefix(path, "uploads/")}
	if _, _, _, err := a.store.Resolve(a.client, a.binding, content); err == nil {
		t.Fatal("resolved unpublished content")
	}
	testAPIStatus(t, a.testAPICall("GET", "media/"+content.MediaID, nil), 404, 409)
	testAPIStatus(t, a.testAPICall("PATCH", path, strings.NewReader(data[4:]), "Upload-Offset", "4"), 204)
	a.testAPIOffset(t, path, "10")
	w = a.testAPICall("POST", path+"/complete", nil)
	testAPIStatus(t, w, 200)
	var published struct {
		ID      string        `json:"media_id"`
		Binding model.Binding `json:"binding"`
		Kind    string        `json:"kind"`
		Bytes   int           `json:"bytes"`
		SHA256  string        `json:"sha256"`
		MIME    string        `json:"mime_type"`
		Quality string        `json:"quality"`
		Expires time.Time     `json:"expires_at"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &published); err != nil {
		t.Fatal(err)
	}
	if published.ID == "" || published.Binding != a.binding || published.Kind != "file" ||
		published.Bytes != len(data) || published.SHA256 != content.SHA256 ||
		published.MIME != "application/octet-stream" || published.Quality != "original" ||
		!published.Expires.After(time.Now()) {
		t.Fatalf("incorrect media metadata %+v", published)
	}
	content.MediaID = published.ID
	a = testAPIOpen(t, dir)
	again := a.testAPICall("POST", path+"/complete", nil)
	testAPIStatus(t, again, 200)
	var result struct {
		ID string `json:"media_id"`
	}
	if err := json.Unmarshal(again.Body.Bytes(), &result); err != nil || result.ID != published.ID {
		t.Fatal("completion returned a different reference after restart")
	}
	local, name, mime, err := a.store.Resolve(a.client, a.binding, content)
	if err != nil || name != "分身.bin" || mime != published.MIME {
		t.Fatalf("resolved filename %q MIME %q error %v", name, mime, err)
	}
	if got, err := os.ReadFile(local); err != nil || string(got) != data {
		t.Fatalf("invalid resolved payload %q, err %v", got, err)
	}
	for _, bad := range []model.Content{
		{Type: "image", MediaID: content.MediaID, SHA256: content.SHA256},
		{Type: "file", MediaID: content.MediaID, SHA256: testAPIDigest("other")},
		{Type: "file", MediaID: "../" + content.MediaID, SHA256: content.SHA256},
	} {
		if _, _, _, err := a.store.Resolve(a.client, a.binding, bad); err == nil {
			t.Fatal("invalid content reference resolved")
		}
	}
	testAPIRanges(t, a, content, data)
	testAPIIsolation(t, a, path, content)
}

func testAPIRanges(t *testing.T, a testAPIClient, content model.Content, data string) {
	t.Helper()
	path := "media/" + content.MediaID
	head := a.testAPICall("HEAD", path, nil)
	testAPIStatus(t, head, http.StatusOK)
	tag := head.Header().Get("ETag")
	if len(tag) < 3 || tag[0] != '"' || tag[len(tag)-1] != '"' || head.Header().Get("Accept-Ranges") != "bytes" ||
		head.Header().Get("Content-Length") != strconv.Itoa(len(data)) ||
		head.Header().Get("X-Content-SHA256") != content.SHA256 || head.Body.Len() != 0 {
		t.Fatalf("invalid HEAD response %+v", head.Header())
	}
	for _, tc := range []struct {
		headers []string
		status  int
		body    string
		span    string
	}{
		{nil, 200, data, ""},
		{[]string{"Range", "bytes=2-4", "If-Range", tag}, 206, data[2:5], "bytes 2-4/10"},
		{[]string{"Range", "bytes=-3"}, 206, data[7:], "bytes 7-9/10"},
		{[]string{"Range", "bytes=5-"}, 206, data[5:], "bytes 5-9/10"},
		{[]string{"Range", "bytes=5-99"}, 206, data[5:], "bytes 5-9/10"},
		{[]string{"Range", "bytes=1-2", "If-Range", `"stale"`}, 200, data, ""},
	} {
		w := a.testAPICall("GET", path, nil, tc.headers...)
		testAPIStatus(t, w, tc.status)
		h := w.Header()
		if w.Body.String() != tc.body || h.Get("Content-Range") != tc.span ||
			h.Get("ETag") != tag || h.Get("Accept-Ranges") != "bytes" ||
			h.Get("X-Content-SHA256") != content.SHA256 || h.Get("Content-Length") != strconv.Itoa(len(tc.body)) {
			t.Fatalf("invalid download for %v, headers %+v body %q", tc.headers, h, w.Body.String())
		}
	}
	testAPIStatus(t, a.testAPICall("GET", path, nil, "Range", "bytes=0-1,3-4"), 400)
	testAPIStatus(t, a.testAPICall("GET", path, nil, "Range", "bytes=10-"), 416)
}

func testAPIIsolation(t *testing.T, a testAPIClient, upload string, content model.Content) {
	t.Helper()
	for _, mutate := range []func(*testAPIClient){
		func(x *testAPIClient) { x.client = "client-2" },
		func(x *testAPIClient) { x.binding.LedgerID = "other" },
		func(x *testAPIClient) { x.binding.InstallationID = "other" },
		func(x *testAPIClient) { x.binding.AccountID = "other" },
		func(x *testAPIClient) { x.binding.Epoch++ },
	} {
		x := a
		mutate(&x)
		head := x.testAPICall("HEAD", upload, nil)
		testAPIStatus(t, head, 403, 404, 409)
		if head.Body.Len() != 0 || head.Header().Get("Upload-Offset") != "" ||
			head.Header().Get("X-Error-Code") == "" || head.Header().Get("X-Retryable") == "" {
			t.Fatal("invalid HEAD error or leaked upload offset")
		}
		testAPIStatus(t, x.testAPICall("GET", "media/"+content.MediaID, nil), 403, 404, 409)
		testAPIStatus(t, x.testAPICall("POST", upload+"/complete", nil), 403, 404, 409)
		if _, _, _, err := x.store.Resolve(x.client, x.binding, content); err == nil {
			t.Fatal("resolved content for another caller or binding")
		}
	}
}

type testAPIInterrupted struct{}

func (testAPIInterrupted) Read([]byte) (int, error) { return 0, io.ErrUnexpectedEOF }

func TestAPIRejectsInvalidManifestAndFailedPayload(t *testing.T) {
	dir := t.TempDir()
	a := testAPIOpen(t, dir)
	for _, name := range []string{"..", "/absolute.bin", "../file.bin", "dir\\file.bin", "https://bad.invalid/x", "file\x00.bin"} {
		testAPIStatus(t, a.testAPICall("POST", "uploads", testAPIManifest(a.binding, "data", name)), 400, 422)
	}
	wrong := a.binding
	wrong.Epoch++
	testAPIStatus(t, a.testAPICall("POST", "uploads", testAPIManifest(wrong, "data", "test.bin")), 409)
	path := a.testAPICreate(t, "data")
	body := io.MultiReader(strings.NewReader("da"), testAPIInterrupted{})
	testAPIStatus(t, a.testAPICall("PATCH", path, body, "Upload-Offset", "0"), 400, 409, 503)
	a = testAPIOpen(t, dir)
	a.testAPIOffset(t, path, "0")
	testAPIStatus(t, a.testAPICall("PATCH", path, strings.NewReader("bad!"), "Upload-Offset", "0"), 204)
	w := a.testAPICall("POST", path+"/complete", nil)
	testAPIStatus(t, w, 409)
	if !strings.Contains(w.Body.String(), "digest_mismatch") {
		t.Fatal("missing digest mismatch error")
	}
}

func TestCompleteAsFileKeepsOriginalAfterRestart(t *testing.T) {
	for kind, mime := range map[string]string{"image": "image/png", "video": "video/mp4", "native_gif": "image/gif"} {
		t.Run(kind, func(t *testing.T) {
			const body = "unsupported encoding"
			const name = "Original 文档.bin"
			dir := t.TempDir()
			a := testAPIOpen(t, dir)
			create := func(mime, sha string) *httptest.ResponseRecorder {
				data, err := json.Marshal(map[string]any{
					"binding": a.binding, "kind": kind, "mime_type": mime, "filename": name,
					"bytes": len(body), "sha256": sha,
				})
				if err != nil {
					t.Fatal(err)
				}
				return a.testAPICall("POST", "uploads", bytes.NewReader(data))
			}
			refused := create("application/octet-stream", testAPIDigest(body))
			testAPIStatus(t, refused, 422)
			if refused.Header().Get("X-Error-Code") != "invalid_media" {
				t.Fatal("missing declaration refusal")
			}
			for _, digest := range []string{testAPIDigest("different"), testAPIDigest(body)} {
				u := create(mime, digest)
				testAPIStatus(t, u, 201)
				var response map[string]any
				if err := json.Unmarshal(u.Body.Bytes(), &response); err != nil {
					t.Fatal(err)
				}
				id := response["upload_id"].(string)
				path := "uploads/" + id
				testAPIStatus(t, a.testAPICall("PATCH", path, strings.NewReader(body), "Upload-Offset", "0"), 204)
				complete := a.testAPICall("POST", path+"/complete", nil)
				if digest != testAPIDigest(body) {
					testAPIStatus(t, complete, 409)
					continue
				}
				testAPIStatus(t, complete, 200)
				a = testAPIOpen(t, dir)
				again := a.testAPICall("POST", path+"/complete", nil)
				testAPIStatus(t, again, 200)
				if !bytes.Equal(complete.Body.Bytes(), again.Body.Bytes()) {
					t.Fatal("lost completion changed the media reference")
				}
				c := model.Content{Type: "file", MediaID: "m_" + id[2:], SHA256: digest}
				_, filename, actual, err := a.store.Resolve(a.client, a.binding, c)
				if err != nil || filename != name || actual != "application/octet-stream" {
					t.Fatalf("wrong fallback file: %s %s %v", filename, actual, err)
				}
				c.Type = kind
				if _, _, _, err = a.store.Resolve(a.client, a.binding, c); err == nil {
					t.Fatal("unusable native kind still accepted")
				}
			}
		})
	}
}
