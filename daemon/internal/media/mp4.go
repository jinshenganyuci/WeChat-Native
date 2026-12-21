package media

import (
	"bufio"
	"encoding/binary"
	"io"
	"math"
)

// Inspect self-contained AVC MP4 files without loading atoms, sample tables,
// or video payloads into memory. Box offsets and row counts are bounded by
// their enclosing regions. Fragmented video is outside the native send path.
type mp4Box struct {
	r          io.ReaderAt
	start, end int64 // payload offsets, excluding the header
}

func (b mp4Box) read(p []byte, offset int64) bool {
	if b.r == nil || offset < 0 || offset > b.end-b.start-int64(len(p)) {
		return false
	}
	n, err := b.r.ReadAt(p, b.start+offset)
	return n == len(p) && (err == nil || err == io.EOF)
}

func (b mp4Box) reader(offset int64) *bufio.Reader {
	return bufio.NewReader(io.NewSectionReader(b.r, b.start+offset, b.end-b.start-offset))
}

type mp4Iter struct {
	box    mp4Box
	pos    int64
	bad    bool
	header [16]byte
}

func (b mp4Box) children(skip int64) mp4Iter {
	return mp4Iter{box: b, pos: skip, bad: b.r == nil || skip > b.end-b.start}
}

func (i *mp4Iter) next() (kind [4]byte, b mp4Box) {
	left := i.box.end - i.box.start - i.pos
	if i.bad || left == 0 {
		return kind, b
	}
	if !i.box.read(i.header[:8], i.pos) {
		i.bad = true
		return kind, b
	}
	copy(kind[:], i.header[4:8])
	size := int64(binary.BigEndian.Uint32(i.header[:]))
	h := int64(8)
	switch size {
	case 0: // extends to EOF, only allowed for the final top-level media block
		if string(kind[:]) != "mdat" || i.box.start != 0 {
			i.bad = true
			return kind, b
		}
		size = left
	case 1:
		if !i.box.read(i.header[8:], i.pos+8) {
			i.bad = true
			return kind, b
		}
		h, size = 16, int64(binary.BigEndian.Uint64(i.header[8:]))
	}
	if string(kind[:]) == "uuid" {
		h += 16 // extended box type
	}
	if size < h || size > left {
		i.bad = true
		return kind, b
	}
	b = mp4Box{i.box.r, i.box.start + i.pos + h, i.box.start + i.pos + size}
	i.pos += size
	return kind, b
}

type mp4Child struct {
	name string
	box  mp4Box
}

// Store only the boxes the validator knows how to interpret. Other atoms
// are skipped by length regardless of how many or how large they are.
func (b mp4Box) selectChildren(skip int64, children []mp4Child) bool {
	it := b.children(skip)
	for name, child := it.next(); child.r != nil; name, child = it.next() {
		for j := range children {
			if children[j].name == string(name[:]) {
				if children[j].box.r != nil {
					return false
				}
				children[j].box = child
				break
			}
		}
	}
	return !it.bad
}

func mp4Brand(b mp4Box) bool {
	size := b.end - b.start
	if size < 8 || size%4 != 0 {
		return false
	}
	r := b.reader(0)
	var word [4]byte
	found := false
	for pos := int64(0); pos < size; pos += 4 {
		if _, err := io.ReadFull(r, word[:]); err != nil {
			return false
		}
		if pos == 4 { // minor version
			continue
		}
		switch string(word[:]) {
		case "qt  ": // QuickTime MOV
			return false
		case "isom", "iso2", "iso3", "iso4", "iso5", "iso6", "iso7", "iso8", "iso9", "avc1", "mp41", "mp42", "M4V ", "MSNV":
			found = true
		}
	}
	return found
}

func mp4Duration(b mp4Box, nativeSeconds bool) bool {
	var p [32]byte
	if !b.read(p[:20], 0) {
		return false
	}
	var duration, timescale uint64
	switch p[0] {
	case 0:
		timescale, duration = uint64(binary.BigEndian.Uint32(p[12:])), uint64(binary.BigEndian.Uint32(p[16:]))
		if duration == math.MaxUint32 {
			return false
		}
	case 1:
		if !b.read(p[:], 0) {
			return false
		}
		timescale, duration = uint64(binary.BigEndian.Uint32(p[20:])), binary.BigEndian.Uint64(p[24:])
		if duration == math.MaxUint64 {
			return false
		}
	default:
		return false
	}
	if timescale == 0 || duration == 0 {
		return false
	}
	if nativeSeconds {
		// The action carries a positive signed Java int in rounded seconds.
		// Positive sub-second durations can use one second on that wire.
		seconds := duration / timescale
		if duration%timescale >= (timescale+1)/2 {
			seconds++
		}
		return seconds <= math.MaxInt32
	}
	return true
}

// Keep the box-header and access-unit scans independent of the table reads.
// Successive short reads have constant memory and do not need a syscall each.
type mp4Window struct {
	r           io.ReaderAt
	size, start int64
	n           int
	buf         [16 << 10]byte
}

func (w *mp4Window) ReadAt(p []byte, offset int64) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	if offset < 0 || offset >= w.size || int64(len(p)) > w.size-offset {
		return 0, io.EOF
	}
	if len(p) > len(w.buf) {
		return w.r.ReadAt(p, offset)
	}
	if offset < w.start || offset-w.start > int64(w.n-len(p)) {
		w.start, w.n = offset, 0
		n, err := w.r.ReadAt(w.buf[:min(int64(len(w.buf)), w.size-offset)], offset)
		if err != nil && err != io.EOF {
			return 0, err
		}
		w.n = n
	}
	n := copy(p, w.buf[offset-w.start:int64(w.n)])
	if n != len(p) {
		return n, io.EOF
	}
	return n, nil
}

func validMP4(r io.ReaderAt, size int64) bool {
	if size <= 0 || size > MaxVideoBytes {
		return false
	}
	file := mp4Box{&mp4Window{r: r, size: size}, 0, size}
	root := file.children(0)
	name, ftyp := root.next()
	if string(name[:]) != "ftyp" || !mp4Brand(ftyp) {
		return false
	}
	var moov mp4Box
	var mediaBytes int64
	for name, box := root.next(); box.r != nil; name, box = root.next() {
		switch string(name[:]) {
		case "ftyp", "moof":
			return false
		case "moov":
			if moov.r != nil {
				return false
			}
			moov = box
		case "mdat":
			mediaBytes += box.end - box.start
		}
	}
	if root.bad || mediaBytes == 0 || moov.r == nil {
		return false
	}
	movie := moov.children(0)
	var movieClock, videoMedia mp4Box
	for name, box := movie.next(); box.r != nil; name, box = movie.next() {
		switch string(name[:]) {
		case "mvex":
			return false
		case "mvhd":
			if movieClock.r != nil || !mp4Duration(box, false) {
				return false
			}
			movieClock = box
		case "trak":
			track := []mp4Child{{name: "mdia"}}
			if !box.selectChildren(0, track) {
				return false
			}
			media := track[0].box
			boxes := []mp4Child{{name: "hdlr"}}
			var handler [12]byte
			if !media.selectChildren(0, boxes) || !boxes[0].box.read(handler[:], 0) {
				return false
			}
			if string(handler[8:]) != "vide" {
				continue
			}
			// Android's gallery handoff requires one video track.
			if videoMedia.r != nil {
				return false
			}
			videoMedia = media
		}
	}
	if movie.bad || movieClock.r == nil || videoMedia.r == nil {
		return false
	}
	media := []mp4Child{{name: "mdhd"}, {name: "minf"}}
	info := []mp4Child{{name: "stbl"}, {name: "dinf"}}
	if !videoMedia.selectChildren(0, media) || !mp4Duration(media[0].box, true) ||
		!media[1].box.selectChildren(0, info) || !mp4LocalData(info[1].box) {
		return false
	}
	return validSamples(info[0].box, file, &mp4Window{r: r, size: size}, mediaBytes)
}

// Sample descriptions reference the first data source. When a data-reference
// box is present, reject external URLs even if the sample offsets hit mdat.
func mp4LocalData(info mp4Box) bool {
	if info.r == nil {
		return true
	}
	children := []mp4Child{{name: "dref"}}
	var header [8]byte
	if !info.selectChildren(0, children) || !children[0].box.read(header[:], 0) ||
		binary.BigEndian.Uint32(header[:4]) != 0 || binary.BigEndian.Uint32(header[4:]) == 0 {
		return false
	}
	it := children[0].box.children(8)
	name, source := it.next()
	if (string(name[:]) != "url " && string(name[:]) != "urn ") || !source.read(header[:4], 0) || binary.BigEndian.Uint32(header[:4]) != 1 {
		return false
	}
	count := uint32(1)
	for _, source := it.next(); source.r != nil; _, source = it.next() {
		count++
	}
	return !it.bad && count == binary.BigEndian.Uint32(header[4:])
}

// AVC sample description with dimensions, SPS and PPS. The declared length
// width must agree with the NAL headers at the referenced sample offsets.
func avcLengthSize(stsd mp4Box) int {
	var header [8]byte
	if !stsd.read(header[:], 0) || binary.BigEndian.Uint64(header[:]) != 1 {
		return 0
	}
	it := stsd.children(8)
	name, codec := it.next()
	if string(name[:]) != "avc1" && string(name[:]) != "avc3" {
		return 0
	}
	if _, extra := it.next(); extra.r != nil || it.bad {
		return 0
	}
	var visual [78]byte
	if !codec.read(visual[:], 0) || binary.BigEndian.Uint16(visual[6:]) != 1 ||
		binary.BigEndian.Uint16(visual[24:]) == 0 || binary.BigEndian.Uint16(visual[26:]) == 0 {
		return 0
	}
	boxes := []mp4Child{{name: "avcC"}}
	if !codec.selectChildren(78, boxes) {
		return 0
	}
	config := boxes[0].box
	if !config.read(header[:5], 0) || header[0] != 1 || header[4]&3 == 2 {
		return 0
	}
	width := int(header[4]&3) + 1
	pos := int64(5)
	for _, kind := range []byte{7, 8} {
		if !config.read(header[:1], pos) {
			return 0
		}
		count := int(header[0])
		pos++
		if kind == 7 {
			count &= 31
		}
		if count == 0 {
			return 0
		}
		for j := 0; j < count; j++ {
			if !config.read(header[:3], pos) {
				return 0
			}
			n := int64(binary.BigEndian.Uint16(header[:2]))
			pos += 2
			if n < 2 || n > config.end-config.start-pos || header[2]&0x9f != kind {
				return 0
			}
			pos += n
		}
	}
	return width
}

// Each counted table must have exactly enough bytes for its declared rows.
// Reading sequentially through separate buffers keeps table size out of memory.
func mp4Table(box mp4Box, stride int64) (*bufio.Reader, int64) {
	var h [8]byte
	if !box.read(h[:], 0) || binary.BigEndian.Uint32(h[:4]) != 0 {
		return nil, 0
	}
	n := int64(binary.BigEndian.Uint32(h[4:]))
	if n == 0 || box.end-box.start != 8+n*stride {
		return nil, 0
	}
	return box.reader(8), n
}

type mp4SampleSizes struct {
	count, fixed int64
	r            *bufio.Reader
	bits         byte
	half         bool
	buf          [4]byte
}

func (s *mp4SampleSizes) open(stsz, stz2 mp4Box) bool {
	if (stsz.r == nil) == (stz2.r == nil) {
		return false
	}
	box := stsz
	if box.r == nil {
		box = stz2
	}
	var h [12]byte
	if !box.read(h[:], 0) || binary.BigEndian.Uint32(h[:4]) != 0 {
		return false
	}
	s.count = int64(binary.BigEndian.Uint32(h[8:]))
	if s.count == 0 {
		return false
	}
	if stsz.r != nil {
		s.fixed = int64(binary.BigEndian.Uint32(h[4:]))
		if s.fixed != 0 {
			return box.end-box.start == 12
		}
		s.bits = 32
	} else {
		if h[4] != 0 || h[5] != 0 || h[6] != 0 || (h[7] != 4 && h[7] != 8 && h[7] != 16) {
			return false
		}
		s.bits = h[7]
	}
	if box.end-box.start != 12+(s.count*int64(s.bits)+7)/8 {
		return false
	}
	s.r = box.reader(12)
	return true
}

func (s *mp4SampleSizes) next() int64 {
	if s.fixed != 0 {
		return s.fixed
	}
	if s.bits == 4 {
		if s.half {
			s.half = false
			return int64(s.buf[0] & 15)
		}
		b, err := s.r.ReadByte()
		if err != nil {
			return 0
		}
		s.buf[0], s.half = b, true
		return int64(b >> 4)
	}
	clear(s.buf[:])
	if _, err := io.ReadFull(s.r, s.buf[4-s.bits/8:]); err != nil {
		return 0
	}
	return int64(binary.BigEndian.Uint32(s.buf[:]))
}

func validSamples(stbl, file mp4Box, access io.ReaderAt, mediaBytes int64) bool {
	table := []mp4Child{{name: "stsd"}, {name: "stsz"}, {name: "stz2"}, {name: "stts"}, {name: "stco"}, {name: "co64"}, {name: "stsc"}}
	if !stbl.selectChildren(0, table) {
		return false
	}
	width := avcLengthSize(table[0].box)
	minSample := int64(width + 2) // the length, NAL header, and some slice data
	var sizes mp4SampleSizes
	if width == 0 || !sizes.open(table[1].box, table[2].box) || sizes.count > mediaBytes/max(minSample, sizes.fixed) {
		return false
	}
	times, timeRows := mp4Table(table[3].box, 8)
	left := sizes.count
	var row [12]byte
	for j := int64(0); j < timeRows; j++ {
		if _, err := io.ReadFull(times, row[:8]); err != nil {
			return false
		}
		n := int64(binary.BigEndian.Uint32(row[:4]))
		if n <= 0 || n > left || binary.BigEndian.Uint32(row[4:8]) == 0 {
			return false
		}
		left -= n
	}
	if left != 0 || (table[4].box.r == nil) == (table[5].box.r == nil) {
		return false
	}
	stride := int64(4)
	offsetBox := table[4].box
	if offsetBox.r == nil {
		offsetBox, stride = table[5].box, 8
	}
	offsets, offsetRows := mp4Table(offsetBox, stride)
	chunks, chunkRows := mp4Table(table[6].box, 12)
	if offsetRows == 0 || chunkRows == 0 || offsetRows > sizes.count {
		return false
	}
	var chunk [12]byte
	readChunk := func(after int64) (int64, bool) {
		if chunkRows == 0 {
			return offsetRows + 1, true
		}
		chunkRows--
		if _, err := io.ReadFull(chunks, chunk[:]); err != nil {
			return 0, false
		}
		at := int64(binary.BigEndian.Uint32(chunk[:4]))
		return at, at > after && at <= offsetRows && binary.BigEndian.Uint32(chunk[8:]) == 1
	}
	next, ok := readChunk(0)
	if !ok || next != 1 {
		return false
	}
	var perChunk, sample, last int64
	var mdat mp4Box
	blocks := file.children(0)
	var nalHeader [5]byte
	for index := int64(1); index <= offsetRows; index++ {
		if next == index {
			perChunk = int64(binary.BigEndian.Uint32(chunk[4:8]))
			if next, ok = readChunk(index); !ok {
				return false
			}
		}
		if perChunk < 1 || perChunk > sizes.count-sample {
			return false
		}
		clear(row[:8])
		if _, err := io.ReadFull(offsets, row[8-stride:8]); err != nil {
			return false
		}
		pos := int64(binary.BigEndian.Uint64(row[:8]))
		if pos < last {
			return false
		}
		for mdat.end <= pos {
			name, block := blocks.next()
			if block.r == nil {
				return false
			}
			if string(name[:]) == "mdat" {
				mdat = block
			}
		}
		if pos < mdat.start {
			return false
		}
		for j := int64(0); j < perChunk; j++ {
			n := sizes.next()
			if n < minSample || n > mdat.end-pos || !validAccessUnit(access, pos, pos+n, width, sample == 0, &nalHeader) {
				return false
			}
			pos += n
			sample++
		}
		last = pos
	}
	return sample == sizes.count
}

func validAccessUnit(r io.ReaderAt, pos, end int64, width int, first bool, header *[5]byte) bool {
	picture := false
	for pos < end {
		if end-pos <= int64(width) {
			return false
		}
		if _, err := r.ReadAt(header[4-width:], pos); err != nil {
			return false
		}
		pos += int64(width)
		n := int64(binary.BigEndian.Uint32(header[:4]))
		kind := header[4] & 31
		if n < 1 || n > end-pos || header[4]&0x80 != 0 || kind == 0 || kind > 23 {
			return false
		}
		if kind == 5 || (!first && kind == 1) {
			if n < 2 {
				return false
			}
			picture = true
		}
		pos += n
	}
	return picture
}
