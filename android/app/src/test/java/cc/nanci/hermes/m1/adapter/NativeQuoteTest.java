package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.Set;
import org.junit.Test;

/** Test doubles for the 3240 reflection boundary. No host package or database is required. */
public final class NativeQuoteTest {
    private static final String CHAT = "wxid_a";
    private static final long SERVER = 9223372036854775806L;

    public static final class Request {
        public String a = CHAT;
        public Object b;
        public byte[] c;
        Request(Object payload) { b = payload; }
    }

    @Test public void nativeFactoryRewrapsTheSamePayloadWithoutChangingDestinationOrExtras() throws Exception {
        Object payload = new Object();
        Request wrapper = new Request(payload);
        Class<?> p = Request.class;
        assertTrue(NativeQuote.sameRequest(p, p, wrapper, CHAT, payload));
        assertFalse(NativeQuote.sameRequest(p, p, wrapper, CHAT, new Object()));
        assertFalse(NativeQuote.sameRequest(p, p, wrapper, "other", payload));
        assertFalse(NativeQuote.sameRequest(p, p, null, CHAT, payload));
        wrapper.c = new byte[]{1};
        assertFalse(NativeQuote.sameRequest(p, p, wrapper, CHAT, payload));
    }

    public static final class Row {
        public int F;
        String chat = CHAT, raw = "original", text = "真实原文";
        long local = 8, server = SERVER;
        int direction, type = 1, status = 2;
        public String O1() { return raw; }
        public String N0() { return chat; }
        public long G0() { return server; }
        public long getMsgId() { return local; }
        public int getType() { return type; }
        public int C0() { return direction; }
        public int M0() { return status; }
        public static String c(Row row) { return row.text; }
    }

    public static final class Lookup {
        public static final Lookup u1 = new Lookup();
        static final ThreadLocal<Row> original = new ThreadLocal<>();
        public Row l(String chat, long id) {
            assertEquals(CHAT, chat);
            assertEquals(SERVER, id);
            return original.get(); // Deliberately return mismatches to exercise adapter checks.
        }
    }

    public static final class App {
        public int i = 57;
        public String f = "原生回复 🪴";
        public Quote x2 = new Quote();
        public static App v(String xml) {
            App app = new App();
            switch (xml) {
                case "share" -> app.i = 6;
                case "missing" -> app.x2 = null;
                case "local" -> app.x2.e = 0;
                case "blank" -> app.f = "  ";
                case "oversize" -> app.f = "x".repeat(8001);
                case "empty" -> { return null; }
            }
            return app;
        }
    }

    public static final class Quote {
        public long e = SERVER;
        public String m = "伪造的内嵌文字";
        public String f = "other-conversation";
    }

    public static final class Builder {
        public Payload K0(String chat, Row row, String body) {
            return new Payload(row, body);
        }
    }

    public static final class Payload {
        public int d = 5, e = 17;
        final Row row;
        final String text;
        Payload(Row row, String text) { this.row = row; this.text = text; }
        public Payload k() { return this; }
        public Object getOrDefault(int index) { return index == e + 0x4d ? this : null; }
        public int getInteger(int index) { return index == d + 6 ? 57 : 0; }
        public String getString(int index) { return index == d + 2 ? text : null; }
        public long q() { return row.server; }
        public String l() { return row.chat; }
    }

    private final ClassLoader loader = new ClassLoader(getClass().getClassLoader()) {
        @Override public Class<?> loadClass(String name) throws ClassNotFoundException {
            return switch (name) {
                case "com.tencent.mm.storage.i9", "tm.d8", "i06.d1" -> Row.class;
                case "pz0.i0", "pz0.h0" -> Lookup.class;
                case "oz0.r" -> App.class;
                case "com.tencent.mm.plugin.msgquote.model.MsgQuoteItem" -> Quote.class;
                case "com.tencent.mm.ui.chatting.component.ChattingVoice2TxtComponent" -> Builder.class;
                case "ue5.c", "yd5.k", "ce5.b", "com.tencent.mm.protobuf.e", "af5.a" -> Payload.class;
                default -> super.loadClass(name);
            };
        }
    };

    private NativeQuote.Original find(Row row, boolean sending) throws Exception {
        Lookup.original.set(row);
        try {
            return NativeQuote.original(loader, CHAT, SERVER, sending);
        } finally {
            Lookup.original.remove();
        }
    }

    @Test public void receiptsMatchOnlyExactServerAndVisibleReplyBody() throws Exception {
        Row row = new Row();
        NativeQuote.Reply reply = NativeQuote.decode(loader, row);
        assertTrue(reply.matches("原生回复 🪴", SERVER));
        assertFalse(reply.matches("原生回复 🪴", SERVER - 1));
        assertFalse(reply.matches("原生回复 🪴 ", SERVER));
        assertFalse(reply.matches("伪造的内嵌文字", SERVER));
        for (String xml : new String[]{"share", "missing", "local", "blank", "oversize", "empty", "", null}) {
            row.raw = xml;
            assertNull(NativeQuote.decode(loader, row));
        }
    }

    @Test public void sentRowsCanBeReadAsContextButCannotAuthorizeAnOutboundReply() throws Exception {
        Row row = new Row();
        assertEquals("真实原文", find(row, true).text);
        row.direction = 1;
        NativeQuote.Original sent = find(row, false);
        assertEquals("真实原文", sent.text);
        assertTrue(sent.outbound);
        assertNull(find(row, true));
        row.status = 5;
        assertNull(find(row, false));
        row.direction = 2;
        assertNull(find(row, false));
    }

    @Test public void deletedRevokedCrossChatAndMisboundReferencesAreUnavailable() throws Exception {
        assertNull(find(null, true));
        Row row = new Row();
        row.chat = "other-conversation";
        assertNull(find(row, false));
        row.chat = CHAT;
        row.server--;
        assertNull(find(row, true));
        row.server = SERVER;
        row.F = 4;
        assertNull(find(row, true));
        row.F = 0;
        row.type = 10000;
        assertNull(find(row, false));
        row.type = 1;
        row.local = 0;
        assertNull(find(row, true));
        assertNull(NativeQuote.original(loader, "filehelper", SERVER, true));
        assertNull(NativeQuote.original(loader, CHAT, 0, true));
    }

    @Test public void attachmentsNeverExposeTheirXmlAndNestedQuotesStopAtOneLevel() throws Exception {
        Row row = new Row();
        for (int type : new int[]{3, 34, 43, 0x100031, 0x41000031}) {
            row.type = type;
            assertNull(find(row, false).text);
        }
        row.type = 49;
        row.raw = "share";
        assertEquals("file", find(row, false).kind);
        row.raw = "quoted";
        assertEquals("quote", find(row, true).kind);
        assertEquals("原生回复 🪴", find(row, false).text);
        row.type = NativeInbox.APP_QUOTE;
        row.raw = "missing";
        assertNull(find(row, false));
    }

    @Test public void nativeBuilderMustRetainTheExactSourceAndTarget() throws Exception {
        Row row = new Row();
        Payload payload = (Payload) NativeQuote.build(loader, CHAT, "正文", SERVER, row);
        assertSame(row, payload.row);
        assertEquals("正文", payload.text);
        assertThrows(IllegalStateException.class, () -> NativeQuote.build(loader, CHAT, "正文", SERVER - 1, row));
        row.chat = "other";
        assertThrows(IllegalStateException.class, () -> NativeQuote.build(loader, CHAT, "正文", SERVER, row));
    }

    @Test public void roomSeparatorsDoNotChangeUserWhitespaceOrPrivateText() {
        String room = "212@chatroom";
        assertEquals("\n hi ", NativeQuote.checkedOriginalText(room, 0, "\n\n hi "));
        assertEquals("\n hi ", NativeQuote.checkedOriginalText(room, 1, "\n hi "));
        assertEquals("\n hi ", NativeQuote.checkedOriginalText(CHAT, 0, "\n hi "));
        assertNull(NativeQuote.checkedOriginalText(room, 0, "bad-prefix"));
        assertNull(NativeQuote.checkedOriginalText(room, 0, "\n\t"));
    }

    private static byte[] mentions(String ids) {
        byte[] xml = ("<msgsource><atuserlist>" + ids + "</atuserlist></msgsource>")
                .getBytes(StandardCharsets.UTF_8);
        return ByteBuffer.allocate(xml.length + 10).put((byte) '{').putShort((short) 0)
                .putInt(0).putShort((short) xml.length).put(xml).put((byte) '}').array();
    }

    @Test public void roomPreviewRequiresTheSameAuthorAndAnIndependentNativeMention() {
        String room = "212@chatroom", self = "wxid_me";
        NativeInbox.Header reply = new NativeInbox.Header(28, 500, room, NativeInbox.APP_QUOTE, CHAT);
        NativeInbox.Header original = NativeQuote.previewHeader(self, reply, room, 24, 498, 1, 0);
        assertNotNull(original);
        assertEquals(24, original.local);
        assertEquals(498, original.server);
        assertEquals(CHAT, original.sender);
        assertEquals("原文", original.body(CHAT + ":\n原文"));
        assertNull(original.body("wxid_other:\n" + CHAT + ":\n原文"));
        assertEquals(Set.of(self), reply.recipients(self, mentions(self)));
        assertNull(original.recipients(self, null));
        assertNull(original.recipients(self, mentions("other")));
        assertNull(original.recipients(self, mentions("all," + self)));
        assertEquals(Set.of(self), original.recipients(self, mentions(self)));
        NativeInbox.Header nested = NativeQuote.previewHeader(self, reply, room, 24, 498, 49, 0);
        assertEquals(CHAT + ":\n", nested.prefix());
        assertNull(nested.recipients(self, null));
    }

    @Test public void ownerMayQuoteOwnSentRoomMessageWithoutMentionButOthersNeedMention() {
        assertTrue(NativeQuote.roomQuoteAllowed(true, false, 1));
        assertFalse(NativeQuote.roomQuoteAllowed(false, false, 1));
        assertTrue(NativeQuote.roomQuoteAllowed(true, true, 1));
        assertTrue(NativeQuote.roomQuoteAllowed(true, true, 0));
        assertTrue(NativeQuote.roomQuoteAllowed(false, true, 0));
        assertFalse(NativeQuote.roomQuoteAllowed(true, false, 0));
        assertFalse(NativeQuote.roomQuoteAllowed(true, true, 2));
    }

    @Test public void quotedMediaHintIsLimitedToOlderIncomingMediaInTheVerifiedOwnersRoom() {
        String room = "212@chatroom";
        NativeInbox.Header admin = new NativeInbox.Header(28, 500, room, NativeInbox.APP_QUOTE, CHAT, 1234, "", true);
        NativeInbox.Header friend = new NativeInbox.Header(28, 500, room, NativeInbox.APP_QUOTE, CHAT);
        for (String kind : new String[]{"image", "native_gif", "file", "video"}) {
            assertTrue(NativeQuote.ownerMediaPreview(admin, room, 24, 498, 0, kind));
            assertFalse(NativeQuote.ownerMediaPreview(friend, room, 24, 498, 0, kind));
            assertFalse(NativeQuote.ownerMediaPreview(admin, room, 24, 498, 1, kind));
            assertFalse(NativeQuote.ownerMediaPreview(admin, room, 29, 498, 0, kind));
            assertFalse(NativeQuote.ownerMediaPreview(admin, room, 24, 500, 0, kind));
            assertFalse(NativeQuote.ownerMediaPreview(admin, "213@chatroom", 24, 498, 0, kind));
        }
        for (String kind : new String[]{"text", "quote", "voice", "unknown", null}) {
            assertFalse(NativeQuote.ownerMediaPreview(admin, room, 24, 498, 0, kind));
        }
    }

    @Test public void roomPreviewNeverFallsBackToAnUnscopedConversationLookup() throws Exception {
        String room = "212@chatroom", self = "wxid_me";
        NativeInbox.Header reply = new NativeInbox.Header(28, 500, room, NativeInbox.APP_QUOTE, CHAT);
        assertNull(NativeQuote.original(loader, room, 498, false));
        assertNull(NativeQuote.previewHeader(self, null, room, 24, 498, 1, 0));
        assertNull(NativeQuote.previewHeader(self, reply, "213@chatroom", 24, 498, 1, 0));
        assertNull(NativeQuote.previewHeader(self, reply, room, 24, 498, 1, 1));
        assertNull(NativeQuote.previewHeader(self, reply, room, 28, 498, 1, 0));
        assertNull(NativeQuote.previewHeader(self, reply, room, 24, 500, 1, 0));
        for (String sender : new String[]{null, "", self, "filehelper", "gh_robot", "wxid_a\n"}) {
            NativeInbox.Header untrusted = new NativeInbox.Header(28, 500, room, NativeInbox.APP_QUOTE, sender);
            assertNull(NativeQuote.previewHeader(self, untrusted, room, 24, 498, 1, 0));
        }
    }
}
