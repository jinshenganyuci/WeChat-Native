package media

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"hash/crc32"
	"image"
	"image/color"
	"image/gif"
	"image/jpeg"
	"image/png"
	"os"
	"testing"
)

func checkFormatBytes(t *testing.T, data []byte, kind, mime string) bool {
	t.Helper()
	f, err := os.CreateTemp(t.TempDir(), "media-")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err := f.Write(data); err != nil {
		t.Fatal(err)
	}
	// Leave the cursor at EOF, as it would be after hashing.
	return validFormat(f, kind, mime)
}

func formatTestGIF(t *testing.T, count int) []byte {
	t.Helper()
	g := &gif.GIF{}
	palette := color.Palette{color.Black, color.White}
	for i := 0; i < count; i++ {
		frame := image.NewPaletted(image.Rect(0, 0, 2, 2), palette)
		frame.SetColorIndex(0, 0, uint8(i%2))
		g.Image = append(g.Image, frame)
		g.Delay = append(g.Delay, 10)
	}
	var buf bytes.Buffer
	if err := gif.EncodeAll(&buf, g); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func TestMediaFormatValidation(t *testing.T) {
	img := image.NewRGBA(image.Rect(0, 0, 2, 2))
	var pngBuf, jpgBuf bytes.Buffer
	if err := png.Encode(&pngBuf, img); err != nil {
		t.Fatal(err)
	}
	if err := jpeg.Encode(&jpgBuf, img, nil); err != nil {
		t.Fatal(err)
	}
	pngData, jpgData := pngBuf.Bytes(), jpgBuf.Bytes()
	motion := formatTestGIF(t, 2)
	slow := bytes.Clone(motion)
	i := bytes.Index(slow, []byte{0x21, 0xf9, 4})
	if i < 0 {
		t.Fatal("graphic control extension missing")
	}
	binary.LittleEndian.PutUint16(slow[i+4:], 6000)
	oversize := bytes.Clone(motion)
	binary.LittleEndian.PutUint16(oversize[6:8], 5000)
	binary.LittleEndian.PutUint16(oversize[8:10], 5000)
	badCRC := bytes.Clone(pngData)
	badCRC[len(badCRC)-1] ^= 1
	badScan := bytes.Clone(jpgData)
	startScan := bytes.Index(badScan, []byte{0xff, 0xda})
	if startScan < 0 {
		t.Fatal("JPEG scan marker missing")
	}
	badScan[startScan+5] = 127 // unknown frame component
	tinyScreen := bytes.Clone(motion)
	binary.LittleEndian.PutUint16(tinyScreen[6:8], 1)
	for _, tc := range []struct {
		name, kind, mime string
		data             []byte
		want             bool
	}{
		{"png", "image", "image/png", pngData, true},
		{"jpeg", "image", "image/jpeg", jpgData, true},
		{"wrong mime", "image", "image/jpeg", pngData, false},
		{"missing IEND", "image", "image/png", pngData[:len(pngData)-12], false},
		{"bad PNG chunk CRC", "image", "image/png", badCRC, false},
		{"missing EOI", "image", "image/jpeg", jpgData[:len(jpgData)-2], false},
		{"JPEG unknown scan component", "image", "image/jpeg", badScan, false},
		{"JPEG trailing data", "image", "image/jpeg", append(bytes.Clone(jpgData), 0), false},
		{"still", "native_gif", "image/gif", formatTestGIF(t, 1), true},
		{"animation", "native_gif", "image/gif", motion, true},
		{"GIF needs its native kind", "image", "image/gif", motion, false},
		{"truncated animation", "native_gif", "image/gif", motion[:len(motion)-1], false},
		{"large logical screen", "native_gif", "image/gif", oversize, true},
		{"frame outside screen", "native_gif", "image/gif", tinyScreen, false},
		{"many GIF frames", "native_gif", "image/gif", formatTestGIF(t, 241), true},
		{"long GIF duration", "native_gif", "image/gif", slow, true},
		{"opaque", "file", "application/octet-stream", []byte{0x00, 0xff}, true},
		{"utf8", "file", "text/plain", []byte("中文，替换字符 \ufffd"), true},
		{"binary", "file", "text/plain", []byte("a\x00b"), false},
		{"broken utf8", "file", "text/plain", []byte{0xff}, false},
		{"unknown", "file", "text/html", []byte("name"), false},
		{"pdf envelope", "file", "application/pdf", []byte("%PDF-1.4\nxref\n0 1\n0000000000 65535 f \ntrailer\n<< /Size 1 >>\nstartxref\n9\n%%EOF\n"), true},
		{"pdf bogus pointer", "file", "application/pdf", []byte("%PDF-1.4\nstartxref\n9000\n%%EOF"), false},
		{"pdf magic only", "file", "application/pdf", []byte("%PDF-1.4\n"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := checkFormatBytes(t, tc.data, tc.kind, tc.mime); got != tc.want {
				t.Fatalf("validFormat returned %t, want %t", got, tc.want)
			}
		})
	}
}

func TestLargeRasterImages(t *testing.T) {
	img := image.NewGray(image.Rect(0, 0, 4100, 3000))
	for _, tc := range []struct {
		mime string
		make func(*bytes.Buffer) error
	}{
		{"image/png", func(b *bytes.Buffer) error { return png.Encode(b, img) }},
		{"image/jpeg", func(b *bytes.Buffer) error { return jpeg.Encode(b, img, nil) }},
	} {
		t.Run(tc.mime, func(t *testing.T) {
			var data bytes.Buffer
			if err := tc.make(&data); err != nil {
				t.Fatal(err)
			}
			if !checkFormatBytes(t, data.Bytes(), "image", tc.mime) {
				t.Fatal("preflight refused a valid image above the former pixel limit")
			}
		})
	}
}

func TestPNGPreflightSplitZlibHeader(t *testing.T) {
	writeChunk := func(out *bytes.Buffer, kind string, p []byte) {
		out.Write(binary.BigEndian.AppendUint32(nil, uint32(len(p))))
		out.WriteString(kind)
		out.Write(p)
		sum := crc32.Update(crc32.ChecksumIEEE([]byte(kind)), crc32.IEEETable, p)
		out.Write(binary.BigEndian.AppendUint32(nil, sum))
	}
	var src bytes.Buffer
	if err := png.Encode(&src, image.NewGray(image.Rect(0, 0, 2, 2))); err != nil {
		t.Fatal(err)
	}
	data := src.Bytes()
	var idat []byte
	for pos := 8; pos < len(data); {
		n := int(binary.BigEndian.Uint32(data[pos:]))
		if string(data[pos+4:pos+8]) == "IDAT" {
			idat = append(idat, data[pos+8:pos+8+n]...)
		}
		pos += 12 + n
	}
	if len(idat) < 2 {
		t.Fatal("original PNG has no IDAT zlib header")
	}
	for _, validHeader := range []bool{true, false} {
		var split bytes.Buffer
		split.Write(data[:33]) // signature and IHDR
		writeChunk(&split, "IDAT", nil)
		prefix := bytes.Clone(idat[:1])
		if !validHeader {
			prefix[0] = 0
		}
		writeChunk(&split, "IDAT", prefix)
		writeChunk(&split, "IDAT", idat[1:])
		writeChunk(&split, "IEND", nil)
		if got := checkFormatBytes(t, split.Bytes(), "image", "image/png"); got != validHeader {
			t.Fatalf("PNG with valid zlib header %t yielded %t", validHeader, got)
		}
	}
}

func TestGIFPreflightBoundaries(t *testing.T) {
	data := formatTestGIF(t, 2)
	valid := func(data []byte) bool { return scanGIF(bufio.NewReader(bytes.NewReader(data))) }
	if !valid(data) {
		t.Fatal("expected valid two-frame GIF")
	}
	for end := 0; end < len(data); end++ {
		if valid(data[:end]) {
			t.Fatalf("accepted prefix of length %d", end)
		}
	}
	if valid(append(bytes.Clone(data), 0)) {
		t.Fatal("accepted data after the trailer")
	}
	withoutPalette := []byte("GIF89a\x01\x00\x01\x00\x00\x00\x00\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00\x3b")
	if valid(withoutPalette) {
		t.Fatal("accepted a frame without a color table")
	}
	var large bytes.Buffer
	large.Write(data[:len(data)-1])
	large.Write([]byte{0x21, 0xfe}) // Comment extension with many sized sub-blocks.
	var comment [256]byte
	comment[0] = 255
	for large.Len() < 6<<20 {
		large.Write(comment[:])
	}
	large.Write([]byte{0, 0x3b})
	if !checkFormatBytes(t, large.Bytes(), "native_gif", "image/gif") {
		t.Fatal("preflight refused a structurally valid GIF above the former byte limit")
	}
}
