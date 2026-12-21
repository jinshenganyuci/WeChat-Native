package media

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"hash/crc32"
	"io"
	"os"
	"strconv"
	"unicode/utf8"
)

const formatBuffer = 32 << 10

func validKind(kind, mime string) bool {
	switch kind {
	case "image":
		return mime == "image/png" || mime == "image/jpeg"
	case "native_gif":
		return mime == "image/gif"
	case "file":
		return mime == "application/octet-stream" || mime == "text/plain" || mime == "application/pdf"
	case "video":
		return mime == "video/mp4"
	}
	return false
}

// Use ReadAt-backed sections so validation starts at byte zero even if the
// caller just streamed the entire file into a hash.
func validFormat(f *os.File, kind, mime string) bool {
	if f == nil {
		return false
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return false
	}
	return validMedia(f, info.Size(), kind, mime)
}

func validMedia(input io.ReaderAt, size int64, kind, mime string) bool {
	if size <= 0 || size > MaxBytes || !validKind(kind, mime) {
		return false
	}
	section := func() *io.SectionReader { return io.NewSectionReader(input, 0, size) }
	switch mime {
	case "video/mp4":
		return validMP4(input, size)
	case "image/png":
		return scanPNG(bufio.NewReaderSize(section(), formatBuffer), size)
	case "image/jpeg":
		return scanJPEG(bufio.NewReaderSize(section(), formatBuffer))
	case "image/gif":
		return scanGIF(bufio.NewReaderSize(section(), formatBuffer))
	case "text/plain":
		r := bufio.NewReader(section())
		for {
			ch, n, err := r.ReadRune()
			if err != nil {
				return err == io.EOF
			}
			if ch == 0 || (ch == utf8.RuneError && n == 1) {
				return false
			}
		}
	case "application/pdf":
		return pdfEnvelope(input, size)
	case "application/octet-stream":
		return true
	}
	return false
}

// Raster checks walk the on-disk structure without inflating pixels. Their
// buffers are independent of image dimensions, data size and frame count.
func scanPNG(r *bufio.Reader, size int64) bool {
	var sig [8]byte
	if _, err := io.ReadFull(r, sig[:]); err != nil || string(sig[:]) != "\x89PNG\r\n\x1a\n" {
		return false
	}
	var header [8]byte
	var checksum [4]byte
	var block [formatBuffer]byte
	var zlibHeader [2]byte
	var depth, color byte
	var haveHeader, havePalette, haveData, endedData bool
	var dataBytes int64
	for remaining := size - 8; remaining >= 12; {
		if _, err := io.ReadFull(r, header[:]); err != nil {
			return false
		}
		n := int64(binary.BigEndian.Uint32(header[:4]))
		if n > remaining-12 || n >= 1<<31 {
			return false
		}
		for _, c := range header[4:] {
			if lower := c | 0x20; lower < 'a' || lower > 'z' {
				return false
			}
		}
		kind := string(header[4:])
		if !haveHeader && kind != "IHDR" {
			return false
		}
		switch kind {
		case "IHDR":
			if haveHeader || n != 13 {
				return false
			}
		case "PLTE":
			if havePalette || haveData || color == 0 || color == 4 || n == 0 || n%3 != 0 || n > 3*256 ||
				(color == 3 && n/3 > 1<<depth) {
				return false
			}
			havePalette = true
		case "IDAT":
			if endedData || (color == 3 && !havePalette) {
				return false
			}
			haveData = true
		case "IEND":
			if n != 0 || remaining != 12 || dataBytes < 8 {
				return false
			}
		default:
			if header[4]&0x20 == 0 { // unknown critical chunk
				return false
			}
		}
		if haveData && kind != "IDAT" {
			endedData = true
		}
		sum := crc32.ChecksumIEEE(header[4:])
		for left := n; left > 0; {
			piece := block[:min(left, int64(len(block)))]
			if _, err := io.ReadFull(r, piece); err != nil {
				return false
			}
			sum = crc32.Update(sum, crc32.IEEETable, piece)
			switch kind {
			case "IHDR":
				width, height := binary.BigEndian.Uint32(piece[:4]), binary.BigEndian.Uint32(piece[4:8])
				depth, color = piece[8], piece[9]
				if width == 0 || height == 0 || width >= 1<<31 || height >= 1<<31 ||
					!validPNGColor(depth, color) || piece[10] != 0 || piece[11] != 0 || piece[12] > 1 {
					return false
				}
				haveHeader = true
			case "IDAT":
				if dataBytes < 2 {
					copy(zlibHeader[dataBytes:], piece)
				}
				dataBytes += int64(len(piece))
			}
			left -= int64(len(piece))
		}
		if _, err := io.ReadFull(r, checksum[:]); err != nil || binary.BigEndian.Uint32(checksum[:]) != sum {
			return false
		}
		if kind == "IEND" {
			cmf, flg := zlibHeader[0], zlibHeader[1]
			return cmf&15 == 8 && cmf>>4 <= 7 && flg&0x20 == 0 && binary.BigEndian.Uint16(zlibHeader[:])%31 == 0
		}
		remaining -= n + 12
	}
	return false
}

func validPNGColor(depth, color byte) bool {
	switch color {
	case 0:
		return depth == 1 || depth == 2 || depth == 4 || depth == 8 || depth == 16
	case 2, 4, 6:
		return depth == 8 || depth == 16
	case 3:
		return depth == 1 || depth == 2 || depth == 4 || depth == 8
	}
	return false
}

func discardFormat(r *bufio.Reader, n int) bool {
	_, err := r.Discard(n)
	return err == nil
}

func atFormatEnd(r *bufio.Reader) bool {
	_, err := r.ReadByte()
	return err == io.EOF
}

// A JPEG may have multiple scans. Walk segments and marker escapes in scan
// data, without entropy decoding or allocating coefficients.
func scanJPEG(r *bufio.Reader) bool {
	var length [2]byte
	if _, err := io.ReadFull(r, length[:]); err != nil || length != [2]byte{0xff, 0xd8} {
		return false
	}
	var componentID, componentQuant [4]byte
	var quant, scanned uint8
	var huffman [2]uint8
	var components int
	var progressive, inScan, scanData bool
	var segment [128]byte
	for {
		if inScan {
			p, err := r.ReadSlice(0xff)
			scanData = scanData || len(p) > 1
			if err == bufio.ErrBufferFull {
				continue
			}
			if err != nil {
				return false
			}
		} else if b, err := r.ReadByte(); err != nil || b != 0xff {
			return false
		}
		m, err := r.ReadByte()
		for err == nil && m == 0xff {
			m, err = r.ReadByte()
		}
		if err != nil {
			return false
		}
		if inScan {
			if m == 0 {
				scanData = true
				continue
			}
			if m >= 0xd0 && m <= 0xd7 {
				continue
			}
			if !scanData {
				return false
			}
			inScan = false
		}
		if m == 0xd9 {
			return components > 0 && scanned == (1<<components)-1 && atFormatEnd(r)
		}
		if _, err = io.ReadFull(r, length[:]); err != nil {
			return false
		}
		n := int(binary.BigEndian.Uint16(length[:])) - 2
		if n < 0 {
			return false
		}
		switch {
		case m >= 0xc0 && m <= 0xc2: // sequential and progressive Huffman JPEG
			if components != 0 || n < 9 || n > 18 {
				return false
			}
			if _, err = io.ReadFull(r, segment[:n]); err != nil {
				return false
			}
			components = int(segment[5])
			if (components != 1 && components != 3 && components != 4) || n != 6+3*components || segment[0] != 8 ||
				binary.BigEndian.Uint16(segment[1:3]) == 0 || binary.BigEndian.Uint16(segment[3:5]) == 0 {
				return false
			}
			for i := 0; i < components; i++ {
				p := segment[6+i*3:]
				id, h, v, q := p[0], p[1]>>4, p[1]&15, p[2]
				if bytes.IndexByte(componentID[:i], id) >= 0 || h == 0 || h > 4 || v == 0 || v > 4 || q > 3 {
					return false
				}
				componentID[i], componentQuant[i] = id, q
			}
			progressive = m == 0xc2
		case m == 0xdb: // quantization tables
			if n == 0 {
				return false
			}
			for n > 0 {
				b, err := r.ReadByte()
				precision, id := b>>4, b&15
				width := 1 + int(precision)
				if err != nil || precision > 1 || id > 3 || n < 1+64*width {
					return false
				}
				if _, err = io.ReadFull(r, segment[:64*width]); err != nil {
					return false
				}
				for i := 0; i < 64*width; i += width {
					if segment[i] == 0 && (width == 1 || segment[i+1] == 0) {
						return false
					}
				}
				quant |= 1 << id
				n -= 1 + 64*width
			}
		case m == 0xc4: // Huffman code lengths and symbols
			if n == 0 {
				return false
			}
			for n > 0 {
				if n < 17 {
					return false
				}
				if _, err = io.ReadFull(r, segment[:17]); err != nil {
					return false
				}
				class, id := segment[0]>>4, segment[0]&15
				if class > 1 || id > 3 {
					return false
				}
				count, slots := 0, 1
				for _, c := range segment[1:17] {
					count += int(c)
					slots = 2*slots - int(c)
					if slots < 0 {
						return false
					}
				}
				if count == 0 || count > 256 || count > n-17 || !discardFormat(r, count) {
					return false
				}
				huffman[class] |= 1 << id
				n -= 17 + count
			}
		case m == 0xda: // start of scan
			if components == 0 || n < 6 || n > 12 {
				return false
			}
			if _, err = io.ReadFull(r, segment[:n]); err != nil {
				return false
			}
			count := int(segment[0])
			start, end, approx := segment[n-3], segment[n-2], segment[n-1]
			hi, lo := approx>>4, approx&15
			if count < 1 || count > components || n != 4+2*count {
				return false
			}
			if progressive {
				if start > end || end > 63 || (start == 0 && end != 0) || (start > 0 && count != 1) ||
					hi > 13 || lo > 13 || (hi != 0 && hi != lo+1) {
					return false
				}
			} else if start != 0 || end != 63 || approx != 0 {
				return false
			}
			var mask uint8
			for i := 0; i < count; i++ {
				id, selector := segment[1+i*2], segment[2+i*2]
				c := bytes.IndexByte(componentID[:components], id)
				dc, ac := selector>>4, selector&15
				if c < 0 || mask&(1<<c) != 0 || quant&(1<<componentQuant[c]) == 0 || dc > 3 || ac > 3 ||
					((!progressive || (start == 0 && hi == 0)) && huffman[0]&(1<<dc) == 0) ||
					((!progressive || start != 0) && huffman[1]&(1<<ac) == 0) {
					return false
				}
				mask |= 1 << c
			}
			if start == 0 && hi == 0 {
				scanned |= mask
			}
			inScan, scanData = true, false
		case m == 0xdd: // restart interval
			if n != 2 || !discardFormat(r, n) {
				return false
			}
		case (m >= 0xe0 && m <= 0xef) || m == 0xfe:
			if !discardFormat(r, n) {
				return false
			}
		default:
			return false
		}
	}
}

func gifPaletteSize(packed byte) int {
	if packed&0x80 == 0 {
		return 0
	}
	return 6 << (packed & 7)
}

func gifBlocks(r *bufio.Reader, minimumBytes int) bool {
	for {
		n, err := r.ReadByte()
		if err != nil {
			return false
		}
		if n == 0 {
			return minimumBytes == 0
		}
		if !discardFormat(r, int(n)) {
			return false
		}
		minimumBytes = max(0, minimumBytes-int(n))
	}
}

// Each image descriptor must fit its logical screen and have an active color
// table. LZW sub-blocks remain compressed and the trailer must be at EOF.
func scanGIF(r *bufio.Reader) bool {
	var header [13]byte
	if _, err := io.ReadFull(r, header[:]); err != nil || (string(header[:6]) != "GIF87a" && string(header[:6]) != "GIF89a") {
		return false
	}
	word := func(data []byte) int { return int(binary.LittleEndian.Uint16(data)) }
	width, height := word(header[6:]), word(header[8:])
	global := gifPaletteSize(header[10])
	if width == 0 || height == 0 || !discardFormat(r, global) {
		return false
	}
	var descriptor [9]byte
	haveImage := false
	for {
		block, err := r.ReadByte()
		if err != nil {
			return false
		}
		switch block {
		case 0x3b: // trailer
			return haveImage && atFormatEnd(r)
		case 0x21: // extension
			label, err := r.ReadByte()
			if err != nil {
				return false
			}
			var fixed byte
			switch label {
			case 0xf9:
				fixed = 4
			case 0xff:
				fixed = 11
			case 0x01:
				fixed = 12
			case 0xfe: // comment
			default:
				return false
			}
			if fixed != 0 {
				n, err := r.ReadByte()
				if err != nil || n != fixed || !discardFormat(r, int(n)) {
					return false
				}
			}
			if label == 0xf9 {
				if terminator, err := r.ReadByte(); err != nil || terminator != 0 {
					return false
				}
			} else if !gifBlocks(r, 0) {
				return false
			}
		case 0x2c: // image descriptor, optional local color table, and image data
			if _, err := io.ReadFull(r, descriptor[:]); err != nil {
				return false
			}
			left, top, w, h := word(descriptor[:2]), word(descriptor[2:4]), word(descriptor[4:6]), word(descriptor[6:8])
			local := gifPaletteSize(descriptor[8])
			if w == 0 || h == 0 || left+w > width || top+h > height || (local == 0 && global == 0) || !discardFormat(r, local) {
				return false
			}
			codeSize, err := r.ReadByte()
			// Even a single pixel and the LZW control codes take two bytes.
			if err != nil || codeSize < 2 || codeSize > 8 || !gifBlocks(r, 2) {
				return false
			}
			haveImage = true
		default:
			return false
		}
	}
}

// PDF attachments remain opaque. Check the version, final trailer and the
// cross-reference pointer without interpreting objects or executing content.
func pdfEnvelope(f io.ReaderAt, size int64) bool {
	var header [9]byte
	if size < int64(len(header)) {
		return false
	}
	if _, err := f.ReadAt(header[:], 0); err != nil || string(header[:5]) != "%PDF-" ||
		(header[8] != '\n' && header[8] != '\r') {
		return false
	}
	if string(header[5:8]) != "2.0" && (string(header[5:7]) != "1." || header[7] < '0' || header[7] > '7') {
		return false
	}
	tail := make([]byte, min(size, 1024))
	if _, err := f.ReadAt(tail, size-int64(len(tail))); err != nil {
		return false
	}
	fields := bytes.Fields(tail)
	n := len(fields)
	if n < 3 || string(fields[n-1]) != "%%EOF" || string(fields[n-3]) != "startxref" {
		return false
	}
	offset, err := strconv.ParseInt(string(fields[n-2]), 10, 64)
	if err != nil || offset < 9 || offset >= size {
		return false
	}
	block := make([]byte, min(size-offset, 128))
	if _, err := f.ReadAt(block, offset); err != nil {
		return false
	}
	ref := bytes.Fields(block)
	if len(ref) < 3 {
		return false
	}
	if string(ref[0]) == "xref" {
		return true
	}
	_, objErr := strconv.ParseUint(string(ref[0]), 10, 32)
	_, genErr := strconv.ParseUint(string(ref[1]), 10, 16)
	return objErr == nil && genErr == nil && bytes.HasPrefix(ref[2], []byte("obj"))
}
