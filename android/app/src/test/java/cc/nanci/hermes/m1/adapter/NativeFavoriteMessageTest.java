package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import java.util.List;
import org.junit.Test;

/** Shape tests for the fixed 3240 fields and the message admission policy. */
public final class NativeFavoriteMessageTest {
    private static final String SELF = "wxid_bot";
    private static final String ADMIN = "wxid_admin";
    private static final long SERVER = 9223372036854775806L;
    private static final String TEXT = "收藏回归 🪴\n保留原文";

    public static final class Data {
        public int c = 1, l, m = 40;
        public boolean n, q;
        public Record a = new Record();
        public String e = TEXT;
    }

    public static final class Record {
        public Source d = new Source();
        public List<Object> f = List.of();
    }

    public static final class Source {
        public int d = 1;
        public String f = ADMIN, h = SELF, m = Long.toString(SERVER), s = Long.toString(SERVER);
    }

    public static final class Media {
        public int I, j2;
        public long E2 = SERVER;

        Media(int nativeType) { I = nativeType; }
    }

    private static boolean matches(Data data, int kind) throws Exception {
        return NativeFavoriteMessage.matchesPayload(Data.class, data, Record.class, Source.class, Media.class,
                kind, TEXT, ADMIN, ADMIN, SELF, SERVER);
    }

    @Test public void onlyOwnerSourceAndSupportedNativeKindsAreAdmitted() {
        assertTrue(NativeFavoriteMessage.validSource(SELF, ADMIN, ADMIN));
        assertFalse(NativeFavoriteMessage.validSource(SELF, ADMIN, "wxid_other"));
        assertFalse(NativeFavoriteMessage.validSource(SELF, SELF, SELF));
        assertTrue(NativeFavoriteMessage.validSource(SELF, "456@chatroom", ADMIN));
        assertFalse(NativeFavoriteMessage.validSource(SELF, "456@chatroom", "456@chatroom"));
        assertFalse(NativeFavoriteMessage.validSource(SELF, "456@chatroom", SELF));
        assertFalse(NativeFavoriteMessage.validSource(SELF, "filehelper", "filehelper"));
        assertFalse(NativeFavoriteMessage.validSource(SELF, ADMIN, null));
        assertEquals(1, NativeFavoriteMessage.favoriteType(1, "text"));
        assertEquals(2, NativeFavoriteMessage.favoriteType(3, "image"));
        assertEquals(3, NativeFavoriteMessage.favoriteType(34, "voice"));
        assertEquals(4, NativeFavoriteMessage.favoriteType(43, "video"));
        assertEquals(16, NativeFavoriteMessage.favoriteType(62, "video"));
        assertEquals(8, NativeFavoriteMessage.favoriteType(49, "file"));
        assertEquals(8, NativeFavoriteMessage.favoriteType(0x41000031, "file"));
        assertEquals(0, NativeFavoriteMessage.favoriteType(49, "quote"));
        assertEquals(0, NativeFavoriteMessage.favoriteType(0x41000031, "quote"));
        assertEquals(0, NativeFavoriteMessage.favoriteType(47, "native_gif"));
        assertEquals(0, NativeFavoriteMessage.favoriteType(0x31000031, "quote"));
        assertEquals(0, NativeFavoriteMessage.favoriteType(10000, "text"));
    }

    private static boolean room(Data data) throws Exception {
        return NativeFavoriteMessage.matchesPayload(Data.class, data, Record.class, Source.class, Media.class,
                1, TEXT, "456@chatroom", ADMIN, SELF, SERVER);
    }

    @Test public void roomPayloadMustMatchOwnerAndOriginalMessage() throws Exception {
        Data data = new Data();
        data.a.d.d = 2;
        data.a.d.h = "456@chatroom";
        assertTrue(room(data));
        data.a.d.f = "wxid_other";
        assertFalse(room(data));
        data.a.d.f = ADMIN;
        data.a.d.h = "other@chatroom";
        assertFalse(room(data));
        data.a.d.h = SELF;
        data.a.d.f = "456@chatroom";
        assertTrue(room(data));
        data.a.d.m = Long.toString(SERVER - 1);
        assertFalse(room(data));
    }

    @Test public void textAndNativeSourcesMustMatchTheVerifiedRow() throws Exception {
        Data data = new Data();
        assertTrue(matches(data, 1));
        data.e = TEXT + " altered";
        assertFalse(matches(data, 1));
        data.e = TEXT;
        data.a.d.f = "wxid_other";
        assertFalse(matches(data, 1));
        data.a.d.f = ADMIN;
        data.a.d.h = "wxid_previous_bot";
        assertFalse(matches(data, 1));
        data.a.d.h = SELF;
        data.a.d.d = 2;
        assertFalse(matches(data, 1));
        data.a.d.d = 1;
        data.a.d.m = Long.toString(SERVER - 1);
        assertFalse(matches(data, 1));
        data.a.d.m = Long.toString(SERVER);
        data.a.d.s = Long.toString(SERVER + 1);
        assertFalse(matches(data, 1));
    }

    @Test public void rejectsNativeErrorsUiAndUnexpectedAttachmentData() throws Exception {
        Data data = new Data();
        data.l = 42;
        assertFalse(matches(data, 1));
        data.l = 0;
        data.n = true;
        assertFalse(matches(data, 1));
        data.n = false;
        data.q = true;
        assertFalse(matches(data, 1));
        data.q = false;
        data.c = 16;
        Media video = new Media(15);
        data.a.f = List.of(video);
        assertTrue(matches(data, 16));
        assertFalse(matches(data, 4));
        assertFalse(matches(data, 2));
        video.I = 4;
        assertFalse(matches(data, 16));
        video.I = 15;
        video.E2 = 5L;
        assertFalse(matches(data, 16));
        video.E2 = SERVER;
        video.j2 = 1;
        assertFalse(matches(data, 16));
        video.j2 = 0;
        data.a.f = List.of(video, new Object());
        assertFalse(matches(data, 16));
        data.c = 8;
        data.a.f = List.of(new Media(8));
        assertTrue(matches(data, 8));
        data.a = null;
        assertFalse(matches(data, 8));
    }
}
