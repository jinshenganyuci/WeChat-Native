package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import org.junit.Test;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;
import java.util.Set;

public final class IncomingMediaTest {
    @Test public void acceptsOnlyDeclaredRepresentationsForEachIncomingKind() {
        Map<String, String> formats = Map.of("image/jpeg", "image", "image/png", "image",
                "image/gif", "native_gif", "image/webp", "native_gif", "application/octet-stream", "file",
                "video/mp4", "video");
        for (String kind : new String[]{"text", "quote", "image", "native_gif", "file", "video", "voice"}) {
            for (String mime : formats.keySet()) {
                boolean stickerImage = kind.equals("native_gif") && formats.get(mime).equals("image");
                assertEquals(stickerImage || kind.equals(formats.get(mime)), IncomingMedia.validFormat(kind, mime));
            }
            for (String audio : new String[]{"audio/opus", "audio/silk", "audio/amr"})
                assertFalse(IncomingMedia.validFormat(kind, audio));
            assertFalse(IncomingMedia.validFormat(kind, "video/mp4; codecs=avc1"));
            assertFalse(IncomingMedia.validFormat(kind, null));
        }
    }

    @Test public void refusesCrossChatStaleAndOutgoingLookups() {
        String friend = "wxid_abc", room = "331@chatroom";
        assertTrue(IncomingMedia.matches(friend, 4, 9, friend, friend, 4, 9, 0));
        assertTrue(IncomingMedia.matches(room, 4, 9, friend, room, 4, 9, 0));
        assertFalse(IncomingMedia.matches(friend, 4, 9, "other", friend, 4, 9, 0));
        assertFalse(IncomingMedia.matches(friend, 4, 9, friend, "other", 4, 9, 0));
        assertFalse(IncomingMedia.matches(room, 4, 9, friend, room, 3, 9, 0));
        assertFalse(IncomingMedia.matches(room, 4, 9, friend, room, 4, 8, 0));
        assertFalse(IncomingMedia.matches(room, 4, 9, friend, room, 4, 9, 1));
        assertFalse(IncomingMedia.matches(room, 4, 9, "filehelper", room, 4, 9, 0));
    }

    @Test public void fetchGrantOnlyReplacesFriendshipForThisExactRoom() throws Exception {
        String room = "331@chatroom", stranger = "wxid_stranger";
        assertTrue(IncomingMedia.fetchRooms(null, room).isEmpty());
        assertTrue(IncomingMedia.fetchRooms(false, room).isEmpty());
        for (Object invalid : new Object[]{1, "true", room, "", Set.of(room)}) {
            assertThrows(IncomingMedia.Missing.class, () -> IncomingMedia.fetchRooms(invalid, room));
        }
        for (String target : new String[]{null, "", stranger, "other@chatroom2", "filehelper"}) {
            assertThrows(IncomingMedia.Missing.class, () -> IncomingMedia.fetchRooms(true, target));
        }
        Set<String> scope = IncomingMedia.fetchRooms(true, room);
        assertEquals(Set.of(room), scope);
        for (int type : new int[]{3, 34, 43, 62, 47, 49, 0x100031, 0x41000031, NativeInbox.APP_QUOTE}) {
            NativeInbox.Header h = new NativeInbox.Header(4, 9, room, type, stranger, 0, null, scope);
            assertTrue(IncomingMedia.senderAllowed(null, "self", h));
            assertFalse(IncomingMedia.senderAllowed(null, stranger, h));
            assertNull(h.recipients("self", null));
            assertFalse(new NativeInbox.Header(4, 9, "332@chatroom", type, stranger, 0, null, scope).roomGrant);
            assertFalse(new NativeInbox.Header(4, 9, stranger, type, stranger, 0, null, scope).roomGrant);
            assertFalse(IncomingMedia.matches(room, 4, 9, stranger, "332@chatroom", 4, 9, 0));
        }
    }

    @Test public void quotedMediaFetchRequiresASeparateNativeIDAndValidConversation() throws Exception {
        String room = "331@chatroom";
        assertEquals(0, IncomingMedia.quotedMessageId(false, null, "friend", 34, "voice"));
        for (String kind : new String[]{"image", "native_gif", "file", "video"}) {
            assertEquals(Long.MAX_VALUE, IncomingMedia.quotedMessageId(true, Long.toString(Long.MAX_VALUE),
                    room, 34, kind));
            assertEquals(33, IncomingMedia.quotedMessageId(true, "33", room, 34, kind));
            assertEquals(33, IncomingMedia.quotedMessageId(true, "33", "wxid_a", 34, kind));
        }
        for (Object id : new Object[]{null, 33, 33L, "", "0", "033", "34", "9223372036854775808"}) {
            assertThrows(IncomingMedia.Missing.class,
                    () -> IncomingMedia.quotedMessageId(true, id, room, 34, "file"));
        }
        for (String chat : new String[]{"filehelper", "bad@chatroom2", "gh_bad", null}) {
            assertThrows(IncomingMedia.Missing.class,
                    () -> IncomingMedia.quotedMessageId(true, "33", chat, 34, "file"));
        }
        assertThrows(IncomingMedia.Missing.class,
                () -> IncomingMedia.quotedMessageId(true, "33", room, 34, "voice"));
    }

    @Test public void quotedMediaRechecksTheExactOriginalHeader() {
        String room = "331@chatroom", author = "wxid_member";
        NativeInbox.Header source = new NativeInbox.Header(9, 3, room, 3, author, 60, null);
        assertTrue(IncomingMedia.sameSource(source,
                new NativeInbox.Header(9, 3, room, 3, author, 60, null)));
        assertFalse(IncomingMedia.sameSource(source, null));
        for (NativeInbox.Header changed : new NativeInbox.Header[]{
                new NativeInbox.Header(10, 3, room, 3, author, 60, null),
                new NativeInbox.Header(9, 4, room, 3, author, 60, null),
                new NativeInbox.Header(9, 3, "332@chatroom", 3, author, 60, null),
                new NativeInbox.Header(9, 3, room, 49, author, 60, null),
                new NativeInbox.Header(9, 3, room, 3, "wxid_other", 60, null),
                new NativeInbox.Header(9, 3, room, 3, author, 61, null)}) {
            assertFalse(IncomingMedia.sameSource(source, changed));
        }
    }

    @Test public void onlyGenericShareRequiresExtraNativeClassification() {
        for (long type : new long[]{47, 49}) {
            NativeInbox.Header h = new NativeInbox.Header(9, 3, "friend", type, "");
            assertEquals(type == 47 ? "native_gif" : null, h.kind());
            assertTrue(h.candidate("me", Set.of("friend")));
            assertFalse(h.candidate("me", Set.of("other")));
            assertFalse(h.candidate("friend", Set.of("friend")));
        }
    }

    @Test public void filenameIsDisplayOnlyAndCannotEncodeTraversal() {
        assertTrue(Media3240.filename("会议 材料（第 2 版） #1% & +.pdf"));
        assertTrue(Media3240.filename("文".repeat(85)));
        for (String candidate : new String[]{null, "", ".", "..", "/foo", "a\\b", "a:b",
                "a\u202eb.pdf", "虚".repeat(86), "test ", "\u00a0test", "\ud800", "\0"}) {
            assertFalse(Media3240.filename(candidate));
        }
    }

    @Test public void pathIsBoundToNativeRootAndNoSymlinks() throws Exception {
        Path dir = Files.createTempDirectory("m4-").toRealPath();
        Path link = dir.resolve("link");
        try {
            String allowed = dir.toString();
            assertTrue(Media3240.under(dir.resolve("测试 #1.bin").toString(), allowed));
            assertFalse(Media3240.under(allowed + "2/evil", allowed));
            assertFalse(Media3240.under(allowed + "/../outside", allowed));
            assertFalse(Media3240.under(allowed + "/a/../file", allowed));
            assertFalse(Media3240.under("https://elsewhere", allowed));
            assertFalse(Media3240.under("/data/user/0/example/file", "/data/user/0/example"));
            assertFalse(Media3240.under("/storage/emulated/0/file", "/storage/emulated/0"));
            assertFalse(Media3240.under(allowed + "/a", null));
            Files.createSymbolicLink(link, dir.getParent());
            assertFalse(Media3240.under(link.resolve("file").toString(), allowed));
        } finally {
            Files.deleteIfExists(link);
            Files.deleteIfExists(dir);
        }
    }

    @Test public void neverRecognizePathsOrStickersAsRasterBytes() {
        assertNull(Media3240.imageMime("/some/image.png".getBytes()));
        assertNull(Media3240.imageMime("GIF89a00".getBytes()));
        assertNull(Media3240.imageMime(new byte[0]));
        assertEquals("image/png", Media3240.imageMime(new byte[]{-119,80,78,71,13,10,26,10}));
        assertEquals("image/jpeg", Media3240.imageMime(new byte[]{-1,-40,-1,0,0,0,0,0}));
    }

    @Test public void wrappedPhotoChecksBitmapRepresentationWithoutProjectDimensions() {
        assertTrue(NativeRaster.wrapped("wxam".getBytes()));
        assertTrue(NativeRaster.wrapped("wxgf".getBytes()));
        assertFalse(NativeRaster.wrapped("wx".getBytes()));
        assertFalse(NativeRaster.wrapped("wxid".getBytes()));
        assertFalse(NativeRaster.wrapped("GIF89a".getBytes()));
        assertTrue(NativeRaster.bitmapRepresentable(4001, 3000));
        assertTrue(NativeRaster.bitmapRepresentable(16385, 2));
        assertTrue(NativeRaster.bitmapRepresentable(Integer.MAX_VALUE / 4, 1));
        assertFalse(NativeRaster.bitmapRepresentable(Integer.MAX_VALUE / 4 + 1, 1));
        assertFalse(NativeRaster.bitmapRepresentable(0, 1));
        assertFalse(NativeRaster.bitmapRepresentable(Integer.MAX_VALUE, Integer.MAX_VALUE));
    }

    @Test public void imageLocatorIsBoundToTheVerifiedMessage() {
        assertTrue(NativeDownload.imageLocator("SERVERID://8127", 8127));
        assertTrue(NativeDownload.imageLocator("regular.jpg", 8127));
        assertFalse(NativeDownload.imageLocator("SERVERID://8127", 8128));
        assertFalse(NativeDownload.imageLocator("SERVERID://8127/other", 8127));
        assertFalse(NativeDownload.imageLocator("SERVERID://0", 0));
        assertFalse(NativeDownload.imageLocator("https://example.org/image", 8127));
        assertFalse(NativeDownload.imageLocator(null, 8127));
    }

    @Test public void imageMetadataMustDescribeTheRequestedRepresentation() throws Exception {
        String im = ".msg.img.$";
        Map<String, String> regular = Map.of(im + "cdnmidimgurl", "native", im + "length", "275");
        assertTrue(NativeDownload.imageSize(regular, 0));
        assertTrue(NativeDownload.imageSize(regular, 275));
        assertFalse(NativeDownload.imageSize(regular, 276));
        assertFalse(NativeDownload.imageSize(regular, -1));
        assertFalse(NativeDownload.imageSize(null, 0));
        assertFalse(NativeDownload.imageSize(Map.of(im + "hdlength", "275", im + "cdnbigimgurl", "hd"), 0));
        assertFalse(NativeDownload.imageSize(Map.of(im + "length", "275"), 275));
        assertFalse(NativeDownload.imageSize(Map.of(im + "length", "275", im + "tpurl", "native"), 0));
        assertTrue(NativeDownload.imageSize(Map.of(im + "tplength", "275", im + "tpurl", "native"), 0));
        for (String value : new String[]{"", "0", "125.4", "99b", "-1", "111111111111111111111"}) {
            assertFalse(NativeDownload.imageSize(Map.of(im + "length", value, im + "cdnmidimgurl", "native"), 0));
        }
        assertTrue(NativeDownload.imageSize(Map.of(im + "length", "33554433", im + "cdnmidimgurl", "native"), 0));
        assertTrue(NativeDownload.imageSize(Map.of(im + "length", "2147483647", im + "cdnmidimgurl", "native"), 0));
        IncomingMedia.Missing large = assertThrows(IncomingMedia.Missing.class, () ->
                NativeDownload.imageSize(Map.of(im + "length", "2147483648", im + "cdnmidimgurl", "native"), 0));
        assertEquals("too_large", large.state);
        assertThrows(IncomingMedia.Missing.class, () -> NativeDownload.imageSize(Map.of(
                im + "length", "275", im + "cdnmidimgurl", "native", im + "hevc_mid_size", "2147483648"), 0));
    }

    @Test public void fileAdmissionRequiresFreshNativeStateAndBoundedLength() {
        assertTrue(NativeDownload.fresh(Integer.MAX_VALUE, Integer.MAX_VALUE, 101, 0, 0));
        assertFalse(NativeDownload.fresh(0, 0, 101, 0, 0));
        assertFalse(NativeDownload.fresh(12, 13, 101, 0, 0));
        assertFalse(NativeDownload.fresh(1L + Integer.MAX_VALUE, 1L + Integer.MAX_VALUE, 101, 0, 0));
        assertFalse(NativeDownload.fresh(12, 12, 101, 1, 0));
        assertFalse(NativeDownload.fresh(12, 12, 101, 0, 1));
        for (long state : new long[]{0, 102, 198, 199}) {
            assertFalse(NativeDownload.fresh(12, 12, state, 0, 0));
        }
    }

    @Test public void unsafeAttachmentIdsAreNeverForwardedToNativeLookup() {
        assertEquals("one_2-a", NativeDownload.attachmentId("one_2-a", "fallback"));
        assertEquals(Integer.toString("id".hashCode()), NativeDownload.attachmentId("", "id"));
        assertNull(NativeDownload.attachmentId(null, null));
        assertNull(NativeDownload.attachmentId("", ""));
        assertNull(NativeDownload.attachmentId("a".repeat(513), "fallback"));
        assertNull(NativeDownload.attachmentId("a/b", "fallback"));
        assertNull(NativeDownload.attachmentId("bad'\n", "fallback"));
    }

    @Test public void vfsSeparatorsAreNormalizedWithoutPermittingTraversal() throws Exception {
        Path dir = Files.createTempDirectory("m4-vfs-").toRealPath();
        Path alias = dir.resolve("alias");
        try {
            String root = dir.toString();
            assertTrue(Media3240.under(root + "//opendata//sample.txt", root + "/opendata"));
            assertFalse(Media3240.under(root + "//opendata/../sample.txt", root + "/opendata"));
            assertFalse(Media3240.under(root + "//opendata-2/sample.txt", root + "/opendata"));
            assertFalse(Media3240.under("/data//user/0/secret", "/data/user/0"));
            assertFalse(Media3240.under("/storage//emulated/0/a", "/storage/emulated/0"));
            Files.createSymbolicLink(alias, dir.getParent());
            assertFalse(Media3240.under(root + "//alias//sample.txt", root));
        } finally {
            Files.deleteIfExists(alias);
            Files.deleteIfExists(dir);
        }
    }
}
