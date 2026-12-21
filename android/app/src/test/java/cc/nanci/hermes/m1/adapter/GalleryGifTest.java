package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.Arrays;
import org.junit.Test;

public final class GalleryGifTest {
    private static final String SHA = "f9fc8b394e90b3e966537efbdedd4ddc093ea67c48046e6e392237066b3dcfd9";
    private static final String FIXTURE_MD5 = "437da306776721e79b4a6f54a8acf74f";
    private static byte[] orbit() throws IOException {
        return Files.readAllBytes(Paths.get("src/debug/res/raw/orbit_m1.gif"));
    }

    @Test public void keepsTheOriginalAnimatedBytesAtTheGalleryBoundary() throws Exception {
        byte[] bytes = orbit();
        assertEquals(FIXTURE_MD5, GalleryGif.inspect(new ByteArrayInputStream(bytes), bytes.length, SHA, bytes.length, 128));
        assertTrue(GalleryGif.validKey(FIXTURE_MD5));
        assertFalse(GalleryGif.validKey(null));
        assertFalse(GalleryGif.validKey(FIXTURE_MD5 + "x"));
        assertFalse(GalleryGif.validKey("x" + FIXTURE_MD5.substring(1)));
    }

    @Test public void evictedTemporaryResourcesDoNotAuthorizeChangingPacksOrCollections() {
        assertTrue(GalleryGif.replaceable(65, 1, ""));
        assertTrue(GalleryGif.replaceable(65, 1, null));
        assertFalse(GalleryGif.replaceable(65, 0, ""));
        assertFalse(GalleryGif.replaceable(81, 1, ""));
        assertFalse(GalleryGif.replaceable(65, 1, "pack"));
    }

    @Test public void onlyUnsupportedFormatOrNativeSizeLimitsPermitFileFallback() throws Exception {
        byte[] bytes = orbit();
        assertThrows(NativeJob.UnsupportedMedia.class, () -> GalleryGif.inspect(
                new ByteArrayInputStream(bytes), bytes.length, SHA, bytes.length - 1, 128));
        assertThrows(NativeJob.UnsupportedMedia.class, () -> GalleryGif.inspect(
                new ByteArrayInputStream(bytes), bytes.length, SHA, bytes.length, 127));
        assertThrows(NativeJob.UnsupportedMedia.class, () -> GalleryGif.inspect(
                new ByteArrayInputStream(Arrays.copyOf(bytes, bytes.length - 1)), bytes.length - 1, SHA, bytes.length, 128));
        for (int limit : new int[]{0, bytes.length}) {
            IOException error = assertThrows(IOException.class, () -> GalleryGif.inspect(
                    new ByteArrayInputStream(bytes), bytes.length, "invalid", limit, 128));
            assertFalse(error instanceof NativeJob.UnsupportedMedia);
        }
    }
}
