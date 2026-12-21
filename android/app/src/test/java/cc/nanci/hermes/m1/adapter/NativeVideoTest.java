package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import java.io.ByteArrayInputStream;
import java.io.DataInputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import org.junit.Test;

public final class NativeVideoTest {
    private static DataInputStream input(byte[] header) {
        return new DataInputStream(new ByteArrayInputStream(header));
    }

    @Test public void secondsAreRoundedFromVideoTrackTime() throws Exception {
        assertThrows(NativeJob.UnsupportedMedia.class, () -> NativeVideo.durationSeconds(-1));
        assertThrows(NativeJob.UnsupportedMedia.class, () -> NativeVideo.durationSeconds(0));
        assertEquals(1, NativeVideo.durationSeconds(1));
        assertEquals(1, NativeVideo.durationSeconds(499999));
        assertEquals(1, NativeVideo.durationSeconds(500000));
        assertEquals(1, NativeVideo.durationSeconds(1499999));
        assertEquals(2, NativeVideo.durationSeconds(1500000));
        assertEquals(61, NativeVideo.durationSeconds(61000000));
        assertEquals(3_000_000, NativeVideo.durationSeconds(3_000_000_000_000L));
        long maxSecond = Integer.MAX_VALUE * 1_000_000L;
        assertEquals(Integer.MAX_VALUE, NativeVideo.durationSeconds(maxSecond + 499_999));
        assertThrows(NativeJob.UnsupportedMedia.class, () -> NativeVideo.durationSeconds(maxSecond + 500_000));
        assertThrows(NativeJob.UnsupportedMedia.class, () -> NativeVideo.durationSeconds(Long.MAX_VALUE));
    }

    @Test public void supportsNormalAndExtendedBrandBoxes() throws Exception {
        for (boolean extended : new boolean[]{false, true}) {
            ByteBuffer header = ByteBuffer.allocate(extended ? 29 : 21);
            header.putInt(extended ? 1 : 20).putInt(0x66747970);
            if (extended) header.putLong(28);
            header.putInt(0x30303030).putInt(0).putInt(0x6d703432).put((byte) 0x5f);
            DataInputStream in = input(header.array());
            NativeVideo.checkHeader(in, Integer.MAX_VALUE);
            assertEquals(0x5f, in.read());
        }
    }

    @Test public void readsTheNativeGalleryLimitAsAnInclusiveBoundary() throws Exception {
        NativeVideo.checkGalleryDuration(300, 300);
        NativeVideo.checkGalleryDuration(400, 900);
        NativeVideo.checkGalleryDuration(Integer.MAX_VALUE, 0);
        assertThrows(NativeJob.UnsupportedMedia.class, () -> NativeVideo.checkGalleryDuration(301, 300));
        assertThrows(NativeJob.UnsupportedMedia.class, () -> NativeVideo.checkGalleryDuration(901, 900));
    }

    @Test public void checksEveryBrandBeyondOneBuffer() throws Exception {
        int size = 64 * 1024 + 8;
        byte[] bytes = new byte[size + 1];
        ByteBuffer header = ByteBuffer.wrap(bytes);
        header.putInt(size).putInt(0x66747970).putInt(0x30303030).putInt(0x71742020);
        header.position(size - 4);
        header.putInt(0x6d703432).put((byte) 0x7f);
        DataInputStream in = input(bytes);
        NativeVideo.checkHeader(in, bytes.length);
        assertEquals(0x7f, in.read());

        header.putInt(8, 0x69736f6d);
        header.putInt(size - 4, 0x71742020);
        assertThrows(IOException.class, () -> NativeVideo.checkHeader(input(bytes), bytes.length));
    }

    @Test public void rejectsWrongBrandTruncationSizeOverflowAndMinorVersionSpoofing() {
        byte[] valid = ByteBuffer.allocate(16).putInt(16).putInt(0x66747970).putInt(0x69736f6d).putInt(0).array();
        assertThrows(IOException.class, () -> NativeVideo.checkHeader(input(valid), 15));
        assertEquals("too_large", assertThrows(IncomingMedia.Missing.class,
                () -> NativeVideo.checkHeader(input(valid), Integer.MAX_VALUE + 1L)).state);
        for (byte[] invalid : new byte[][] {
                new byte[0], "some-name.mp4".getBytes(),
                ByteBuffer.allocate(16).putInt(16).putInt(0x66747970).putInt(0).putInt(0x69736f6d).array(),
                ByteBuffer.allocate(16).putInt(1).putInt(0x66747970).putLong(Long.MAX_VALUE).array(),
                ByteBuffer.allocate(16).putInt(16).putInt(0x6d646174).putInt(0x69736f6d).putInt(0).array(),
                ByteBuffer.allocate(16).putInt(20).putInt(0x66747970).putInt(0x69736f6d).putInt(0).array(),
                ByteBuffer.allocate(16).putInt(999999).putInt(0x66747970).putInt(0x69736f6d).putInt(0).array()
        }) assertThrows(IOException.class, () -> NativeVideo.checkHeader(input(invalid), 1024000));
    }

    @Test public void storageKeysCannotBePathsOrQueryFragments() {
        for (String good : new String[]{"NS1234567890", "1234567890chatroom", "123456789"})
            assertTrue(NativeVideo.validKey(good));
        for (String bad : new String[]{null, "", "../../a", "name.mp4", "foo'", "a\nb", "a/b", "a".repeat(129)})
            assertFalse(NativeVideo.validKey(bad));
    }

    @Test public void rejectsAnotherMediaRowEvenIfFileNameMatches() {
        assertTrue(NativeVideo.bound("friend", 5, 7, "friend", "friend", 5, 7));
        assertTrue(NativeVideo.bound("filehelper", 5, 0, "filehelper", "filehelper", 5, 0));
        assertFalse(NativeVideo.bound("friend", 5, 7, "other", "friend", 5, 7));
        assertFalse(NativeVideo.bound("friend", 5, 7, "friend", "other", 5, 7));
        assertFalse(NativeVideo.bound("friend", 5, 7, "friend", "friend", 4, 7));
        assertFalse(NativeVideo.bound("friend", 5, 7, "friend", "friend", 5, 8));
        assertFalse(NativeVideo.bound("friend", 0, 7, "friend", "friend", 0, 7));
        assertFalse(NativeVideo.bound("friend", 5, -1, "friend", "friend", 5, -1));
    }

    @Test public void onlyFreshIncomingRowsQualifyForNativeDownload() {
        assertTrue(NativeVideo.fresh(111, 0, 0, 0, 0));
        for (int state : new int[]{0, 106, 112, 113, 120, 121, 122, 123, 143, 198, 199})
            assertFalse(NativeVideo.fresh(state, 0, 0, 0, 0));
        assertFalse(NativeVideo.fresh(111, 1, 0, 0, 0));
        assertFalse(NativeVideo.fresh(111, 0, 1, 0, 0));
        assertFalse(NativeVideo.fresh(111, 0, 0, 1, 0));
        assertFalse(NativeVideo.fresh(111, 0, 0, 0, 1));
    }
}
