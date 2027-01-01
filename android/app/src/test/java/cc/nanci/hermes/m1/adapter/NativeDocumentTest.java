package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import java.util.Set;
import org.junit.Test;

public final class NativeDocumentTest {
    private static final String SELF = "wxid_bot", CHAT = "wxid_contact", MEDIA = "file-42";
    private static final long SIZE = 10240;
    private static final NativeInbox.Header SOURCE = new NativeInbox.Header(10, 400, CHAT, 49, CHAT);

    @Test public void desktopAndMobileSharesRequireANativeDocumentSubtype() {
        for (long type : new long[]{49, 0x41000031, 0x60031}) {
            NativeInbox.Header h = new NativeInbox.Header(11, 500, CHAT, type, CHAT);
            assertTrue(h.candidate(SELF, Set.of(CHAT)));
            assertFalse(h.candidate(SELF, Set.of()));
            assertEquals("file", Media3240.subtype(type, 6));
            assertNull(Media3240.subtype(type, 5)); // A link is not a document.
            assertNull(Media3240.subtype(type, 0));
            assertEquals("", h.body("<appmsg/>"));
        }
        for (long type : new long[]{1, 3, 47, 0x100031, NativeInbox.APP_QUOTE, (1L << 32) + 49, -1})
            assertNull(Media3240.subtype(type, 6));
        assertEquals("native_gif", Media3240.subtype(49, 8));
        assertEquals("quote", Media3240.subtype(49, 57));
        assertNull(Media3240.subtype(0x60031, 57));
        assertNull(Media3240.subtype(0x60031, 8));
    }

    @Test public void onlyUnsettledFilesPauseAndOnlyForOneRescan() {
        NativeInbox.PageRetry retry = new NativeInbox.PageRetry();
        Set<String> allow = Set.of(CHAT);
        assertFalse(SOURCE.waitingForServer(SELF, allow));
        for (long type : new long[]{49, 0x41000031}) {
            NativeInbox.Header h = new NativeInbox.Header(11, 0, CHAT, type, CHAT);
            assertTrue(h.waitingForServer(SELF, allow));
            assertFalse(h.candidate(SELF, allow));
            assertFalse(h.waitingForServer(SELF, Set.of()));
            assertFalse(new NativeInbox.Header(12, 0, "122@chatroom", type, CHAT).waitingForServer(SELF, allow));
        }
        assertFalse(new NativeInbox.Header(11, 0, CHAT, 1, CHAT).waitingForServer(SELF, allow));
        assertTrue(retry.defer(SELF, 11, 15));
        assertFalse(retry.defer(SELF, 11, 17));
        assertFalse(retry.defer(SELF, 15, 17));
        assertTrue(retry.defer(SELF, 16, 17));
        assertTrue(retry.defer("wxid_other", 11, 15));
        // A provisional id never serves as an alias when fetching.
        assertFalse(IncomingMedia.matches(CHAT, 11, 501, CHAT, CHAT, 11, 502, 0));
        assertTrue(IncomingMedia.matches(CHAT, 11, 502, CHAT, CHAT, 11, 502, 0));
    }

    public static final class App {
        public int i = 6;
        public long m = SIZE;
        public String f = "work-notes.md", q = MEDIA, M;
    }

    @Test public void distinguishNativePlaceholdersFromReadyFilesAndOtherShares() {
        for (long type : new long[]{49, 0x41000031, 0x60031}) {
            NativeInbox.Header header = new NativeInbox.Header(11, 500, CHAT, type, CHAT);
            App app = new App();
            assertTrue(IncomingMedia.classifyApp(header, App.class, null).incomplete());
            app.m = 0;
            assertTrue(IncomingMedia.classifyApp(header, App.class, app).incomplete());
            app.m = SIZE;
            app.q = null;
            assertTrue(IncomingMedia.classifyApp(header, App.class, app).incomplete());
            app.M = "native-fallback";
            assertFalse(IncomingMedia.classifyApp(header, App.class, app).incomplete());
            assertEquals("file", IncomingMedia.classifyApp(header, App.class, app).kind());
            app.q = MEDIA;
            assertFalse(IncomingMedia.classifyApp(header, App.class, app).incomplete());
            app.f = "../unsafe";
            assertTrue(IncomingMedia.classifyApp(header, App.class, app).incomplete());
        }
        App link = new App();
        link.i = 5;
        IncomingMedia.Classification ignored = IncomingMedia.classifyApp(SOURCE, App.class, link);
        assertNull(ignored.kind());
        assertFalse(ignored.incomplete());
    }

    public static final class Attachment {
        public String field_msgInfoTalker = CHAT, field_mediaSvrId = MEDIA;
        public long field_msgInfoId = 10, field_type = 6, field_totalLen = SIZE, field_status = 101;
        public long field_offset, field_netTimes;
        public boolean field_isUpload;
    }

    private static boolean start(Attachment a) throws Exception {
        return NativeDownload.freshFor(Attachment.class, SOURCE, a, MEDIA, SIZE);
    }

    @Test public void allocatedIsNotDownloadingButMustMatchEveryNativeIndex() throws Exception {
        Attachment a = new Attachment();
        assertTrue(start(a));
        assertFalse(start(null));
        a.field_msgInfoId++;
        assertFalse(start(a));
        a.field_msgInfoId--;
        a.field_msgInfoTalker = "wxid_other";
        assertFalse(start(a));
        a.field_msgInfoTalker = CHAT;
        a.field_mediaSvrId = "different-id";
        assertFalse(start(a));
        a.field_mediaSvrId = MEDIA;
        a.field_isUpload = true;
        assertFalse(start(a));
        a.field_isUpload = false;
        a.field_type = 8;
        assertFalse(start(a));
        a.field_type = 6;
        a.field_totalLen = SIZE + 1;
        assertFalse(start(a));
        a.field_totalLen = SIZE;
        a.field_offset = 1;
        assertFalse(start(a));
        a.field_offset = 0;
        a.field_netTimes = 1;
        assertFalse(start(a));
        a.field_netTimes = 0;
        a.field_status = 199;
        assertFalse(start(a));
    }

    @Test public void aQuoteCannotSubmitAnAlreadyQueuedOriginalAgain() {
        NativeDownload.Submissions queue = new NativeDownload.Submissions();
        assertTrue(queue.claim(SELF, SOURCE, 0));
        NativeInbox.Header original = new NativeInbox.Header(10, 400, CHAT, 49, CHAT);
        assertFalse(queue.claim(SELF, original, 10));
        assertTrue(queue.claim(SELF, new NativeInbox.Header(11, 401, CHAT, 49, CHAT), 11));
        assertTrue(queue.claim("wxid_other", original, 12));
        assertFalse(queue.claim(SELF, original, 29999));
        assertTrue(queue.claim(SELF, original, 30000));
        queue.refused(SELF, original);
        assertTrue(queue.claim(SELF, original, 30001));
    }
}
