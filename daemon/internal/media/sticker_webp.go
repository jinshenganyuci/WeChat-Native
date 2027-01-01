package media

import (
	"encoding/binary"
	"io"
)

// Walk WebP container bounds and frame dimensions without allocating an image
// or decoding the compressed pixel stream. Only inbound stickers use WebP.
func validStickerWebP(r io.ReaderAt, size int64) bool {
	var header [12]byte
	if size < 20 || size > MaxBytes {
		return false
	}
	if _, err := r.ReadAt(header[:], 0); err != nil || string(header[:4]) != "RIFF" ||
		string(header[8:]) != "WEBP" || int64(binary.LittleEndian.Uint32(header[4:])) != size-8 {
		return false
	}
	return webPChunks(r, 12, size, 0, 0)
}

func webPUint24(b []byte) int64 {
	return int64(b[0]) | int64(b[1])<<8 | int64(b[2])<<16
}

// ANMF contains a single image. It cannot introduce another canvas or an
// animation, so the maximum call depth is two.
func webPChunks(r io.ReaderAt, start, end, width, height int64) bool {
	frame := width != 0
	var extended, animation, control, image, alpha bool
	var head [8]byte
	var data [16]byte
	for pos := start; pos < end; {
		if end-pos < 8 {
			return false
		}
		if _, err := r.ReadAt(head[:], pos); err != nil {
			return false
		}
		kind := string(head[:4])
		n := int64(binary.LittleEndian.Uint32(head[4:]))
		body := pos + 8
		next := body + n + n%2
		if next > end {
			return false
		}
		if _, err := r.ReadAt(data[:min(n, int64(len(data)))], body); err != nil {
			return false
		}
		switch kind {
		case "VP8X":
			if frame || pos != start || n != 10 || data[0]&0xc1 != 0 || webPUint24(data[1:]) != 0 {
				return false
			}
			extended, animation = true, data[0]&2 != 0
			width, height = webPUint24(data[4:])+1, webPUint24(data[7:])+1
			if width*height >= 1<<32 {
				return false
			}
		case "ANIM":
			if !animation || control || n != 6 {
				return false
			}
			control = true
		case "ANMF":
			if !control || n <= 16 || data[15]&0xfc != 0 {
				return false
			}
			x, y := webPUint24(data[:])*2, webPUint24(data[3:])*2
			w, h := webPUint24(data[6:])+1, webPUint24(data[9:])+1
			if x+w > width || y+h > height || !webPChunks(r, body+16, body+n, w, h) {
				return false
			}
			image = true
		case "ALPH":
			if animation || image || alpha || width == 0 || n < 2 || data[0]&3 > 1 ||
				(data[0]&3 == 0 && n != 1+width*height) {
				return false
			}
			alpha = true
		case "VP8 ", "VP8L":
			if animation || image {
				return false
			}
			var w, h int64
			if kind == "VP8 " {
				if n <= 10 || data[0]&1 != 0 || string(data[3:6]) != "\x9d\x01\x2a" || webPUint24(data[:])>>5 >= n-10 {
					return false
				}
				w = int64(binary.LittleEndian.Uint16(data[6:]) & 0x3fff)
				h = int64(binary.LittleEndian.Uint16(data[8:]) & 0x3fff)
			} else {
				if n <= 5 || alpha || data[0] != 0x2f || data[4]&0xe0 != 0 {
					return false
				}
				bits := binary.LittleEndian.Uint32(data[1:])
				w, h = int64(bits&0x3fff)+1, int64((bits>>14)&0x3fff)+1
			}
			if w == 0 || h == 0 || width != 0 && (w != width || h != height) {
				return false
			}
			image = true
		default:
			// Ancillary chunks are opaque. Never treat one as a frame.
			if !extended && !image {
				return false
			}
		}
		pos = next
	}
	return image
}
