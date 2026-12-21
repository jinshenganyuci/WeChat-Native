package media

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"mobileprobe/internal/model"
)

func avWords(values ...uint32) []byte {
	var out []byte
	for _, value := range values {
		out = binary.BigEndian.AppendUint32(out, value)
	}
	return out
}

func avBox(name string, parts ...[]byte) []byte {
	box := append(make([]byte, 4), name...)
	for _, data := range parts {
		box = append(box, data...)
	}
	binary.BigEndian.PutUint32(box, uint32(len(box)))
	return box
}

// Small structural sample for targeted table corruption. The ffmpeg test
// below separately exercises encoded H.264 with interleaved audio.
func videoExample() []byte {
	return videoFixture(2, nil, nil, nil)
}

func videoFixture(samples uint32, brands, rootPadding, moviePadding []byte) []byte {
	brand := avBox("ftyp", []byte("isom"), avWords(1), []byte("mp42"), brands)
	data := avBox("mdat", avWords(3), []byte{0x65, 0x88, 0x80}, bytes.Repeat(append(avWords(3), 0x41, 0x88, 0x80), int(samples)-1))
	avc := avBox("avcC", []byte{1, 66, 0, 10, 255, 225, 0, 4, 0x67, 66, 0, 10, 1, 0, 2, 0x68, 0x80})
	visual := make([]byte, 78)
	visual[7], visual[25], visual[27] = 1, 16, 16
	table := avBox("stbl",
		avBox("stsd", avWords(0, 1), avBox("avc1", visual, avc)),
		avBox("stts", avWords(0, 1, samples, 40)),
		avBox("stsz", avWords(0, 0, samples), bytes.Repeat(avWords(7), int(samples))),
		avBox("stsc", avWords(0, 1, 1, samples, 1)),
		avBox("stco", avWords(0, 1, uint32(len(brand)+len(rootPadding)+8))))
	clock := avWords(0, 0, 0, 1000, 40*samples)
	media := avBox("mdia", avBox("mdhd", clock), avBox("hdlr", avWords(0, 0), []byte("vide")), avBox("minf", table))
	return bytes.Join([][]byte{brand, rootPadding, data, avBox("moov", moviePadding, avBox("mvhd", clock), avBox("trak", media))}, nil)
}

func TestVideoRejectsCoverAndInvalidTables(t *testing.T) {
	data := videoExample()
	valid := func(p []byte) bool { return validMP4(bytes.NewReader(p), int64(len(p))) }
	if !valid(data) {
		t.Fatal("MP4 structural fixture rejected")
	}
	for i := range data {
		if valid(data[:i]) {
			t.Fatalf("truncated movie accepted at %d", i)
		}
	}
	for _, tc := range []struct {
		name, target string
		offset       int
		value        byte
	}{
		{"audio-only", "vide", 0, 's'}, {"no AVC entry", "avc1", 0, 'h'},
		{"missing SPS", "avcC", 9, 0xe0}, {"invalid NAL width", "avcC", 8, 0xfe},
		{"invalid first NAL", "mdat", 8, 0x06}, {"overlong NAL", "mdat", 7, 5},
		{"chunk outside mdat", "stco", 15, 0}, {"short size table", "stsz", 15, 1},
		{"sample count mismatch", "stts", 15, 3}, {"no duration", "stts", 19, 0},
		{"wrong description", "stsc", 23, 2}, {"table count overflow", "stsz", 12, 255},
		{"bad nested size", "trak", -4, 255}, {"bad root size", "moov", -4, 255},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bad := bytes.Clone(data)
			bad[bytes.Index(bad, []byte(tc.target))+tc.offset] = tc.value
			if valid(bad) {
				t.Fatal("corrupt MP4 accepted")
			}
		})
	}
	for _, bad := range [][]byte{[]byte("\xff\xd8\xff fake .mp4"), formatTestGIF(t, 2),
		append(data, avBox("moof")...), append(data, data...), append(data, 0),
		append(avWords(1), []byte("ftyp\xff\xff\xff\xff\xff\xff\xff\xff")...)} {
		if valid(bad) {
			t.Fatal("unsupported MP4 accepted")
		}
	}
	for from, to := range map[string]string{"isom": "qt  ", "avc1": "hvc1"} {
		if valid(bytes.Replace(data, []byte(from), []byte(to), 1)) {
			t.Fatalf("accepted incompatible %q branding or codec", to)
		}
	}
}

func TestVideoStructuralChecksWithoutSizeCountBudgets(t *testing.T) {
	for _, tc := range []struct {
		name string
		data func() []byte
	}{
		{"single subsecond frame", func() []byte { return videoFixture(1, nil, nil, nil) }},
		{"large tables and metadata", func() []byte {
			return videoFixture(300001, bytes.Repeat([]byte("mp42"), 1024), bytes.Repeat(avBox("free"), 4097), avBox("free", make([]byte, 8<<20)))
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			data := tc.data()
			if !validMP4(bytes.NewReader(data), int64(len(data))) {
				t.Fatal("valid AVC MP4 rejected")
			}
		})
	}
}

func TestVideoLargeMediaDataBox(t *testing.T) {
	data := videoExample()
	mdatAt := bytes.Index(data, []byte("mdat")) - 4
	moovAt := bytes.Index(data, []byte("moov")) - 4
	const mdatBytes = 129 << 20
	binary.BigEndian.PutUint32(data[mdatAt:], mdatBytes)
	f, err := os.CreateTemp(t.TempDir(), "large-*.mp4")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err = f.Write(data[:moovAt]); err != nil {
		t.Fatal(err)
	}
	if _, err = f.WriteAt(data[moovAt:], int64(mdatAt)+mdatBytes); err != nil {
		t.Fatal(err)
	}
	if !validMP4(f, int64(mdatAt)+mdatBytes+int64(len(data)-moovAt)) {
		t.Fatal("rejected valid MP4 with a media data box above 128 MiB")
	}
}

func TestEncodedAVC(t *testing.T) {
	ffmpeg, err := exec.LookPath("ffmpeg")
	if err != nil {
		t.Skip("ffmpeg not installed on build VM")
	}
	name := filepath.Join(t.TempDir(), "encoded.mp4")
	cmd := exec.Command(ffmpeg, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=15:duration=1",
		"-f", "lavfi", "-i", "sine=duration=1", "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-movflags", "+faststart", name)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("ffmpeg: %v %.240s", err, out)
	}
	f, err := os.Open(name)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if !validFormat(f, "video", "video/mp4") {
		t.Fatal("H.264 and AAC movie rejected")
	}
}

func TestAVUsesSignedNativeLength(t *testing.T) {
	s, d := newStoreFixture(t)
	for _, a := range []struct {
		kind, mime string
		limit      int64
	}{{"video", "video/mp4", MaxVideoBytes},
		{"image", "image/png", MaxBytes}, {"file", "application/octet-stream", MaxBytes},
		{"native_gif", "image/gif", MaxGIFBytes}} {
		d.Kind, d.MIME, d.Bytes = a.kind, a.mime, a.limit
		if err := d.validate(); err != nil {
			t.Fatalf("%s at limit: %v", a.kind, err)
		}
		d.Bytes++
		if !errors.Is(d.validate(), errLarge) {
			t.Fatalf("oversize %s accepted", a.kind)
		}
	}
	d.Kind, d.MIME, d.Bytes = "voice", "audio/amr", 10
	if _, _, err := s.create("client", d); !errors.Is(err, errFormat) {
		t.Fatal("retired raw voice upload accepted")
	}
}

func TestAVResumeAndResolve(t *testing.T) {
	for _, tc := range []struct {
		kind, mime, name string
		body             []byte
	}{{"video", "video/mp4", "视频.mp4", videoExample()}} {
		s, d := newStoreFixture(t)
		d.Kind, d.MIME, d.Filename, d.Bytes = tc.kind, tc.mime, tc.name, int64(len(tc.body))
		d.SHA256 = fmt.Sprintf("%x", sha256.Sum256(tc.body))
		id, _, err := s.create("client", d)
		if err != nil {
			t.Fatal(err)
		}
		if err = appendFixture(s, id, d, 0, bytes.NewReader(tc.body[:8])); err != nil {
			t.Fatal(err)
		}
		s, err = Open(s.dir)
		if err != nil {
			t.Fatal(err)
		}
		if err = appendFixture(s, id, d, 8, bytes.NewReader(tc.body[8:])); err != nil {
			t.Fatal(err)
		}
		if _, err = s.complete(id, "client", d.Binding); err != nil {
			t.Fatal(err)
		}
		c := model.Content{Type: tc.kind, MediaID: "m_" + id, SHA256: d.SHA256}
		_, name, mime, err := s.Resolve("client", d.Binding, c)
		if err != nil || name != tc.name || mime != tc.mime {
			t.Fatalf("wrong %s after resume: %v", tc.kind, err)
		}
		c.Type = "file"
		if _, _, _, err := s.Resolve("client", d.Binding, c); !errors.Is(err, model.ErrInvalid) {
			t.Fatal("typed media downgraded to file")
		}
	}
}
