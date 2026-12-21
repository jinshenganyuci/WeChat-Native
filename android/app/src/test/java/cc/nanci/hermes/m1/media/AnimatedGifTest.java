package cc.nanci.hermes.m1.media;

import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.util.Arrays;

import static cc.nanci.hermes.m1.media.AnimatedGif.Failure.INVALID_FORMAT;
import static cc.nanci.hermes.m1.media.AnimatedGif.Failure.TRUNCATED;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

public class AnimatedGifTest {
    @Test
    public void readsTwoActualImagesAndTheirTotalDelay() throws IOException {
        byte[] bytes = fixture(7, 125);
        AnimatedGif.Result result = AnimatedGif.inspect(stream(bytes));
        assertTrue(result.isAnimated());
        assertEquals(1, result.width);
        assertEquals(1, result.height);
        assertEquals(2, result.frameCount);
        assertEquals(bytes.length, result.byteCount);
        assertEquals(1320L, result.declaredDurationMillis);
    }

    @Test
    public void acceptsSingleFrameGif87a() throws IOException {
        byte[] bytes = fixture(-1);
        bytes[4] = '7';
        AnimatedGif.Result result = AnimatedGif.inspect(stream(bytes));
        assertFalse(result.isAnimated());
        assertEquals(1L, result.frameCount);
        assertEquals(0L, result.declaredDurationMillis);
    }

    @Test
    public void handlesExtensionsWithoutCountingEmbeddedMarkersAsFrames() throws IOException {
        ByteArrayOutputStream bytes = header(true);
        control(bytes, 11);
        write(bytes, 0x21, 0xfe, 4, 0x2c, 0x3b, 0x21, 0xf9, 0); // Comment with block markers.
        write(bytes, 0x21, 0xff, 11, 'N', 'E', 'T', 'S', 'C', 'A', 'P', 'E', '2', '.', '0',
                3, 1, 0, 0, 0); // Loop metadata is outside the declared single-pass duration.
        write(bytes, 0x21, 0xee, 2, 0x2c, 0x3b, 0); // Unknown extension uses general sub-block framing.
        image(bytes, false, 0);
        image(bytes, false, 1);
        write(bytes, 0x3b);
        AnimatedGif.Result result = AnimatedGif.inspect(stream(bytes.toByteArray()));
        assertEquals(2, result.frameCount);
        assertEquals(110L, result.declaredDurationMillis);
    }

    @Test
    public void plainTextConsumesItsOwnGraphicControl() throws IOException {
        ByteArrayOutputStream bytes = header(true);
        control(bytes, 30);
        write(bytes, 0x21, 1, 12, 0, 0, 0, 0, 1, 0, 1, 0, 1, 1, 1, 0, 1, 'A', 0);
        image(bytes, false, 0);
        image(bytes, false, 1);
        write(bytes, 0x3b);
        assertEquals(0L, AnimatedGif.inspect(stream(bytes.toByteArray())).declaredDurationMillis);
    }

    @Test
    public void acceptsOnlyLocalColorTablesWhenPresentForEachImage() throws IOException {
        ByteArrayOutputStream bytes = header(false);
        image(bytes, true, 0);
        image(bytes, true, 1);
        write(bytes, 0x3b);
        assertTrue(AnimatedGif.inspect(stream(bytes.toByteArray())).isAnimated());
        ByteArrayOutputStream noPalette = header(false);
        image(noPalette, false, 0);
        write(noPalette, 0x3b);
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(noPalette.toByteArray())));
    }

    @Test
    public void acceptsLargeCanvasManyFramesLongDurationAndLargeStream() throws IOException {
        byte[] head = header(true).toByteArray();
        head[6] = head[7] = head[8] = head[9] = (byte) 0xff;
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        bytes.write(head);
        write(bytes, 0x21, 0xfe);
        byte[] comment = new byte[255];
        for (int i = 0; i < 21000; i++) {
            bytes.write(255);
            bytes.write(comment);
        }
        bytes.write(0);
        for (int i = 0; i < 4000; i++) {
            control(bytes, 65535);
            image(bytes, false, i & 1);
        }
        write(bytes, 0x3b);
        AnimatedGif.Result result = AnimatedGif.inspect(stream(bytes.toByteArray()));
        assertEquals(65535, result.width);
        assertEquals(65535, result.height);
        assertEquals(4000L, result.frameCount);
        assertEquals(655350L * 4000, result.declaredDurationMillis);
        assertEquals(bytes.size(), result.byteCount);
        assertTrue(result.byteCount > (5L << 20));
    }

    @Test
    public void rejectsZeroDimensionsAndOutOfCanvasFrames() throws IOException {
        byte[] zeroWidth = fixture(-1);
        zeroWidth[6] = 0;
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(zeroWidth)));
        byte[] outOfCanvas = fixture(-1);
        outOfCanvas[20] = 1; // First image left offset immediately after image separator.
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(outOfCanvas)));
    }

    @Test
    public void rejectsEveryTruncatedPrefixAndAnyTrailingBytes() throws IOException {
        byte[] bytes = fixture(1, 2);
        for (int length = 0; length < bytes.length; length++) {
            byte[] prefix = Arrays.copyOf(bytes, length);
            reject(TRUNCATED, () -> AnimatedGif.inspect(stream(prefix)));
        }
        byte[] trailingByte = Arrays.copyOf(bytes, bytes.length + 1);
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(trailingByte)));
    }

    @Test
    public void rejectsMalformedSignatureExtensionAndLzwFraming() throws IOException {
        byte[] signature = fixture(-1);
        signature[0] = 'J';
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(signature)));
        ByteArrayOutputStream danglingControl = header(true);
        image(danglingControl, false, 0);
        control(danglingControl, 2);
        write(danglingControl, 0x3b);
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(danglingControl.toByteArray())));
        byte[] wrongControlBlockSize = fixture(1);
        wrongControlBlockSize[21] = 5;
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(wrongControlBlockSize)));
        byte[] invalidCodeSize = fixture(-1);
        invalidCodeSize[29] = 1;
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(invalidCodeSize)));
        byte[] emptyLzwBlocks = fixture(-1);
        emptyLzwBlocks[30] = 0;
        reject(INVALID_FORMAT, () -> AnimatedGif.inspect(stream(emptyLzwBlocks)));
    }

    @Test
    public void toleratesShortBulkReadWithoutTakingOwnershipOfStream() throws IOException {
        final boolean[] closed = {false};
        InputStream input = new ByteArrayInputStream(fixture(5, 2)) {
            private boolean firstBulkRead = true;

            @Override
            public synchronized int read(byte[] bytes, int offset, int length) {
                if (firstBulkRead) {
                    firstBulkRead = false;
                    return 0;
                }
                return super.read(bytes, offset, Math.min(length, 1));
            }

            @Override
            public void close() {
                closed[0] = true;
            }
        };
        assertEquals(2, AnimatedGif.inspect(input).frameCount);
        assertFalse(closed[0]);
    }

    @Test
    public void propagatesIoErrorsSeparatelyFromRejectedContent() throws IOException {
        IOException brokenSource = new IOException("Broken source");
        try {
            AnimatedGif.inspect(new InputStream() {
                @Override
                public int read() throws IOException {
                    throw brokenSource;
                }
            });
            fail("Expected the source error");
        } catch (IOException exception) {
            assertSame(brokenSource, exception);
        }
    }

    @Test
    public void interruptionIsAnIoFailureAndPreservesInterruptStatus() throws IOException {
        Thread.currentThread().interrupt();
        try {
            AnimatedGif.inspect(stream(fixture(1)));
            fail("Expected interruption");
        } catch (InterruptedIOException expected) {
            assertTrue(Thread.currentThread().isInterrupted());
        } finally {
            Thread.interrupted();
        }
    }

    private static void reject(AnimatedGif.Failure expected, CheckedCall body) throws IOException {
        try {
            body.run();
            fail("Expected " + expected);
        } catch (AnimatedGif.Rejected rejection) {
            assertEquals(expected, rejection.failure);
        }
    }

    private interface CheckedCall {
        void run() throws IOException;
    }

    private static InputStream stream(byte[] bytes) {
        return new ByteArrayInputStream(bytes);
    }

    private static byte[] fixture(int... delaysCentiseconds) {
        ByteArrayOutputStream bytes = header(true);
        for (int i = 0; i < delaysCentiseconds.length; ++i) {
            if (delaysCentiseconds[i] >= 0) {
                control(bytes, delaysCentiseconds[i]);
            }
            image(bytes, false, i & 1);
        }
        write(bytes, 0x3b);
        return bytes.toByteArray();
    }

    private static ByteArrayOutputStream header(boolean globalPalette) {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        write(bytes, 'G', 'I', 'F', '8', '9', 'a', 1, 0, 1, 0, globalPalette ? 0x80 : 0, 0, 0);
        if (globalPalette) {
            palette(bytes);
        }
        return bytes;
    }

    private static void palette(ByteArrayOutputStream bytes) {
        write(bytes, 0, 0, 0, 255, 255, 255);
    }

    private static void control(ByteArrayOutputStream bytes, int delay) {
        write(bytes, 0x21, 0xf9, 4, 0, delay & 0xff, delay >> 8, 0, 0);
    }

    private static void image(ByteArrayOutputStream bytes, boolean localPalette, int pixelIndex) {
        write(bytes, 0x2c, 0, 0, 0, 0, 1, 0, 1, 0, localPalette ? 0x80 : 0);
        if (localPalette) {
            palette(bytes);
        }
        // Minimum code size 2. The stream encodes [clear code, palette index, end code].
        write(bytes, 2, 2, 0x44 | pixelIndex << 3, 0x01, 0);
    }

    private static void write(ByteArrayOutputStream bytes, int... octets) {
        for (int octet : octets) {
            bytes.write(octet);
        }
    }
}
