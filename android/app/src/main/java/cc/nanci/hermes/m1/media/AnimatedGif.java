package cc.nanci.hermes.m1.media;

import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.util.Objects;

/** Structural preflight with constant memory. Image data is never decoded here. */
public final class AnimatedGif {
    private AnimatedGif() {
    }

    public enum Failure {
        INVALID_FORMAT, TRUNCATED
    }

    public static final class Rejected extends IOException {
        private static final long serialVersionUID = 1L;

        public final Failure failure;

        private Rejected(Failure failure, String message) {
            super(message);
            this.failure = failure;
        }
    }

    public static final class Result {
        public final int width;
        public final int height;
        public final long frameCount;
        public final long byteCount;
        /** Sum of image frame delays for one pass. Renderers may clamp delays and honor loops. */
        public final long declaredDurationMillis;
        private Result(int width, int height, long frameCount, long byteCount, long declaredDurationMillis) {
            this.width = width;
            this.height = height;
            this.frameCount = frameCount;
            this.byteCount = byteCount;
            this.declaredDurationMillis = declaredDurationMillis;
        }

        /** True for two or more image descriptors, even if the rendered frames look identical. */
        public boolean isAnimated() {
            return frameCount >= 2;
        }
    }

    /** Consumes the stream on success. The caller owns the stream and supplies any I/O timeout. */
    public static Result inspect(InputStream input) throws IOException {
        Cursor cursor = new Cursor(Objects.requireNonNull(input));
        readHeader(cursor);
        int width = cursor.littleEndianWord();
        int height = cursor.littleEndianWord();
        if (width == 0 || height == 0) {
            throw invalid("GIF canvas must be nonempty");
        }
        int screenPacked = cursor.octet();
        cursor.skip(2); // Background color index and pixel aspect ratio.
        boolean hasGlobalPalette = (screenPacked & 0x80) != 0;
        if (hasGlobalPalette) {
            cursor.skip(colorTableBytes(screenPacked));
        }

        long frames = 0, totalDelay = 0;
        int pendingDelay = -1;
        while (true) {
            int block = cursor.octet();
            switch (block) {
                case 0x21: // Extension introducer.
                    switch (cursor.octet()) {
                        case 0xf9: // Graphic Control Extension.
                            if (pendingDelay >= 0) {
                                throw invalid("Multiple GIF controls for one graphic block");
                            }
                            requireBlockSize(cursor, 4);
                            cursor.octet(); // Flags and disposal method.
                            pendingDelay = cursor.littleEndianWord() * 10;
                            cursor.octet(); // Transparent color index.
                            requireBlockSize(cursor, 0);
                            break;
                        case 0xff: // Application Extension.
                            requireBlockSize(cursor, 11);
                            cursor.skip(11);
                            cursor.skipSubBlocks();
                            break;
                        case 0xfe: // Comment Extension.
                            cursor.skipSubBlocks();
                            break;
                        case 0x01: // Plain Text Extension is itself a graphic rendering block.
                            requireBlockSize(cursor, 12);
                            cursor.skip(12);
                            cursor.skipSubBlocks();
                            pendingDelay = -1;
                            break;
                        default:
                            // Future GIF extensions retain the same sub-block framing.
                            cursor.skipSubBlocks();
                            break;
                    }
                    break;
                case 0x2c: // Image descriptor, optional local palette, and LZW sub-blocks.
                    readImage(cursor, width, height, hasGlobalPalette);
                    frames++;
                    totalDelay += Math.max(pendingDelay, 0);
                    pendingDelay = -1;
                    break;
                case 0x3b: // Trailer.
                    if (frames == 0 || pendingDelay >= 0) {
                        throw invalid("GIF trailer requires image data and no unfinished graphic block");
                    }
                    cursor.requireEof();
                    return new Result(width, height, frames, cursor.count, totalDelay);
                default:
                    throw invalid("Unexpected GIF block marker");
            }
        }
    }

    private static void readHeader(Cursor cursor) throws IOException {
        if (cursor.octet() != 'G' || cursor.octet() != 'I' || cursor.octet() != 'F'
                || cursor.octet() != '8') {
            throw invalid("Expected a GIF87a or GIF89a signature");
        }
        int minor = cursor.octet();
        if ((minor != '7' && minor != '9') || cursor.octet() != 'a') {
            throw invalid("Expected a GIF87a or GIF89a signature");
        }
    }

    private static void readImage(Cursor cursor, int canvasWidth, int canvasHeight,
                                  boolean hasGlobalPalette) throws IOException {
        int left = cursor.littleEndianWord();
        int top = cursor.littleEndianWord();
        int width = cursor.littleEndianWord();
        int height = cursor.littleEndianWord();
        if (width == 0 || height == 0 || left + width > canvasWidth || top + height > canvasHeight) {
            throw invalid("GIF image rectangle is outside the logical screen");
        }
        int flags = cursor.octet();
        if ((flags & 0x80) != 0) {
            cursor.skip(colorTableBytes(flags));
        } else if (!hasGlobalPalette) {
            throw invalid("GIF image has no local or global color table");
        }
        int minCodeSize = cursor.octet();
        if (minCodeSize < 2 || minCodeSize > 8 || !cursor.skipSubBlocks()) {
            throw invalid("GIF image has an invalid LZW block structure");
        }
    }

    private static void requireBlockSize(Cursor cursor, int expected) throws IOException {
        if (cursor.octet() != expected) {
            throw invalid("Unexpected GIF extension block size");
        }
    }

    private static int colorTableBytes(int flags) {
        return 3 * (2 << (flags & 7));
    }

    private static Rejected invalid(String message) {
        return new Rejected(Failure.INVALID_FORMAT, message);
    }

    private static final class Cursor {
        private final InputStream input;
        private final byte[] discard = new byte[256];
        private long count;

        Cursor(InputStream input) {
            this.input = input;
        }

        int octet() throws IOException {
            if (Thread.currentThread().isInterrupted()) throw new InterruptedIOException();
            int value = input.read();
            if (value == -1) {
                throw new Rejected(Failure.TRUNCATED, "Unexpected end of GIF data");
            }
            count++;
            return value;
        }

        int littleEndianWord() throws IOException {
            return octet() | octet() << 8;
        }

        void skip(int length) throws IOException {
            while (length > 0) {
                int n = input.read(discard, 0, Math.min(length, discard.length));
                if (n == -1) {
                    throw new Rejected(Failure.TRUNCATED, "Unexpected end of GIF data block");
                }
                if (n == 0) {
                    octet();
                    length--;
                } else {
                    count += n;
                    length -= n;
                }
            }
        }

        boolean skipSubBlocks() throws IOException {
            boolean nonEmpty = false;
            for (int length; (length = octet()) != 0; ) {
                skip(length);
                nonEmpty = true;
            }
            return nonEmpty;
        }

        void requireEof() throws IOException {
            if (input.read() != -1) {
                throw invalid("Unexpected data after GIF trailer");
            }
        }
    }
}
