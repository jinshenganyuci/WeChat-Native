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
        public String K1() { return text; }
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
            assertTrue(CHAT.equals(chat) || ROOM.equals(chat));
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

    private static final String ROOM = "212@chatroom", SELF = "wxid_me";

    private static NativeInbox.Header question(boolean owner, long type) {
        return new NativeInbox.Header(28, 500, ROOM, type, CHAT, 1234, owner ? CHAT : null);
    }

    public static final class Cursor {
        int pos;
        int count = 1;
        String sender = "wxid_other", chat = ROOM;
        int type;
        public boolean moveToNext() { return ++pos <= count; }
        public long getLong(int index) {
            assertEquals(1, pos);
            return switch (index) { case 0 -> 8; case 1 -> SERVER; case 3 -> type;
                case 5 -> 123L; default -> throw new AssertionError(); };
        }
        public String getString(int index) {
            assertEquals(1, pos);
            return index == 2 ? chat : sender;
        }
        public void close() {}
    }

    private final Cursor cursor = new Cursor();

    private NativeQuote.Original preview(Row row, NativeInbox.Header outer, boolean mentioned) throws Exception {
        return preview(ROOM, row, outer, mentioned);
    }

    private NativeQuote.Original preview(String conversation, Row row, NativeInbox.Header outer,
                                         boolean mentioned) throws Exception {
        cursor.type = row.type;
        cursor.pos = 0;
        Lookup.original.set(row);
        try {
            return NativeQuote.original(loader, conversation, SERVER, false, SELF, outer, mentioned,
                    (cl, self, chat, local, server, type) -> {
                        try (CurrentStore.Rows rows = new CurrentStore.Rows(cursor)) {
                            return NativeInbox.quotedHeader(rows, self, chat, local, server, type);
                        }
                    });
        } finally {
            Lookup.original.remove();
        }
    }

    @Test public void privateQuoteFetchesOnlyAnOlderIncomingOriginalFromTheSameContact() throws Exception {
        Row row = new Row();
        cursor.chat = CHAT;
        cursor.sender = "forged"; // Private sender is derived solely from the incoming chat row.
        for (int quoteType : new int[]{NativeInbox.APP_QUOTE, 49}) {
            NativeInbox.Header outer = new NativeInbox.Header(9, 500, CHAT, quoteType, CHAT);
            for (int type : new int[]{3, 43, 47, 62, 0x100031, 0x41000031, 49}) {
                row.type = type;
                row.raw = "share";
                NativeQuote.Original original = preview(CHAT, row, outer, false);
                assertTrue(original.hasMedia());
                assertFalse(original.outbound);
                assertEquals(CHAT, original.source.chat);
                assertEquals(CHAT, original.source.sender);
                assertEquals(SERVER, original.source.server);
                assertNull(original.text);
                row.direction = 1;
                assertFalse(preview(CHAT, row, outer, false).hasMedia());
                row.direction = 0;
            }
            cursor.chat = ROOM;
            assertNull(preview(CHAT, row, outer, false));
            cursor.chat = CHAT;
            row.chat = "other";
            assertNull(preview(CHAT, row, outer, false));
            row.chat = CHAT;
            row.F = 4;
            assertNull(preview(CHAT, row, outer, false));
            row.F = 0;
            cursor.count = 2;
            assertNull(preview(CHAT, row, outer, false));
            cursor.count = 1;
            assertNull(preview(CHAT, row, new NativeInbox.Header(8, 500, CHAT, quoteType, CHAT), false));
            assertNull(preview(CHAT, row, new NativeInbox.Header(9, SERVER, CHAT, quoteType, CHAT), false));
            assertNull(preview(CHAT, row, new NativeInbox.Header(9, 500, "other", quoteType, CHAT), false));
        }
    }

    @Test public void onlyOwnerMayQuoteOurOlderSentRowWithoutMention() throws Exception {
        Row row = new Row();
        row.chat = ROOM;
        row.direction = 1;
        row.text = "输出: 完成";
        for (long type : new long[]{NativeInbox.APP_QUOTE, 49}) {
            NativeInbox.Header owner = question(true, type), friend = question(false, type);
            assertEquals(Set.of(), owner.recipients(SELF, null, "quote"));
            assertNull(friend.recipients(SELF, null, "quote"));
            assertNull(owner.recipients(SELF, mentions("another"), "quote"));
            assertNull(owner.recipients(SELF, mentions("all"), "quote"));
            assertNull(owner.recipients(SELF, new byte[]{1}, "quote"));
            assertEquals("输出: 完成", preview(row, owner, false).text);
            assertNull(preview(row, friend, false));
            assertTrue(preview(row, friend, true).outbound);
            row.direction = 0;
            row.text = "\n其他人";
            assertNull(preview(row, owner, false));
            assertEquals("其他人", preview(row, owner, true).text);
            row.direction = 1;
            row.text = "输出: 完成";
        }
        NativeInbox.Header generic = question(true, 49);
        assertNotNull(generic.recipients(SELF, null, "candidate"));
        assertNull(generic.recipients(SELF, null, "file"));
        row.status = 5;
        assertNull(preview(row, generic, false));
        row.status = 2;
        row.F = 4;
        assertNull(preview(row, generic, false));
        row.F = 0;
        row.local = 28;
        assertNull(preview(row, generic, false));
        row.local = 29;
        assertNull(preview(row, generic, false));
        row.local = 8;
        row.chat = "213@chatroom";
        assertNull(preview(row, generic, false));
        assertNull(NativeQuote.original(loader, ROOM, SERVER, false));
    }

    @Test public void nativeMentionAdmitsAnotherAuthorsOriginalWithoutAnEarlierMention() throws Exception {
        Row row = new Row();
        row.chat = ROOM;
        row.text = "\n真实原文";
        for (boolean owner : new boolean[]{true, false}) {
            NativeInbox.Header outer = question(owner, NativeInbox.APP_QUOTE);
            assertEquals(Set.of(SELF), outer.recipients(SELF, mentions(SELF)));
            NativeQuote.Original result = preview(row, outer, true);
            assertEquals("真实原文", result.text);
            assertEquals("wxid_other", result.source.sender);
            assertEquals(123, result.source.created);
            assertNull(result.source.recipients(SELF, null));
            assertFalse(result.hasMedia());
            for (int type : new int[]{3, 43, 47, 62, 0x100031, 0x41000031, 49}) {
                row.type = type;
                row.raw = "share";
                result = preview(row, outer, true);
                assertTrue(result.hasMedia());
                assertNull(result.text);
                assertEquals(SERVER, result.source.server);
                assertNull(preview(row, outer, false));
                row.direction = 1;
                assertFalse(preview(row, outer, true).hasMedia());
                row.direction = 0;
            }
            row.type = 1;
        }
    }

    @Test public void publicRoomGrantDoesNotGrantTheOwnerExceptionOrAccessToOtherRooms() throws Exception {
        Set<String> rooms = Set.of(ROOM);
        Row source = new Row();
        source.chat = ROOM;
        NativeInbox.Header member = new NativeInbox.Header(28, 500, ROOM, 49, "wxid_guest", 1234, CHAT, rooms);
        NativeInbox.Header owner = new NativeInbox.Header(29, 501, ROOM, 49, CHAT, 1235, CHAT, rooms);
        assertTrue(member.candidate(SELF, Set.of()));
        assertTrue(owner.roomGrant);
        assertTrue(member.roomGrant);
        assertNull(member.recipients(SELF, null, "quote"));
        assertEquals(Set.of(), owner.recipients(SELF, null, "quote"));
        source.direction = 1;
        assertNull(preview(source, member, false));
        assertTrue(preview(source, owner, false).outbound);
        source.direction = 0;
        source.text = "\n群友原文";
        for (NativeInbox.Header question : new NativeInbox.Header[]{owner, member}) {
            assertNull(preview(source, question, false));
            assertEquals(Set.of(SELF), question.recipients(SELF, mentions(SELF), "quote"));
            assertEquals("群友原文", preview(source, question, true).text);
            for (int type : new int[]{3, 43, 47, 62, 0x100031, 0x41000031, 49}) {
                source.type = type;
                source.raw = "share";
                NativeQuote.Original result = preview(source, question, true);
                assertTrue(result.hasMedia());
                assertEquals(ROOM, result.source.chat);
                assertEquals("wxid_other", result.source.sender);
                assertFalse(result.source.roomGrant);
                assertNull(preview(source, question, false));
                source.chat = "other@chatroom";
                assertNull(preview(source, question, true));
                source.chat = ROOM;
            }
            source.type = 1;
        }
    }

    @Test public void missingAmbiguousOrUnauthenticatedSourceCannotSupplyContext() throws Exception {
        Row row = new Row();
        row.chat = ROOM;
        row.text = "\n不能信任卡片预览";
        NativeInbox.Header outer = question(true, 49);
        cursor.count = 0;
        assertNull(preview(row, outer, true));
        cursor.count = 2;
        assertNull(preview(row, outer, true));
        cursor.count = 1;
        for (String sender : new String[]{null, "", SELF, "filehelper", "gh_robot", "wxid_a\n"}) {
            cursor.sender = sender;
            assertNull(preview(row, outer, true));
        }
        cursor.sender = "wxid_other";
        row.local++;
        assertNull(preview(row, outer, true));
        row.local--;
        assertNull(preview(row, new NativeInbox.Header(28, SERVER, ROOM, 49, CHAT), true));
        assertNull(preview(row, new NativeInbox.Header(28, 500, "213@chatroom", 49, CHAT), true));
    }
}
