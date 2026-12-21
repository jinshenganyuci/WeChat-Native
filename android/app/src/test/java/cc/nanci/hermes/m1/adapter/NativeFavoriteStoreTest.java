package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;

import java.io.IOException;
import java.util.List;
import org.junit.Test;

public class NativeFavoriteStoreTest {
    @Test public void verifiesOnlyTheCurrentCloneFavoritesDatabase() {
        String home = "/data/user/999/com.tencent.mm/MicroMsg/0123456789ABCDEF0123456789ABCDEF/";
        String main = home + "EnMicroMsg.db";
        assertTrue(NativeFavoriteStore.owned(main, home + "enFavorite.db"));
        assertTrue(NativeFavoriteStore.owned(main, home + "/enFavorite.db"));
        assertFalse(NativeFavoriteStore.owned(main, home + "EnMicroMsg.db"));
        assertFalse(NativeFavoriteStore.owned(main, home.replace("012345", "999999") + "enFavorite.db"));
        assertFalse(NativeFavoriteStore.owned(main, home.replace("/999/", "/0/") + "enFavorite.db"));
        assertFalse(NativeFavoriteStore.owned(main, home + "../enFavorite.db"));
    }

    @Test public void parsesCanonicalCursorsAndRejectsInvalidOrOutOfOrderRows() throws Exception {
        NativeFavoriteStore.Boundary result = NativeFavoriteStore.boundary("1727030000000:9000");
        assertEquals("1727030000000:9000", result.encode());
        assertTrue(result.precedes(1727030000000L, 8999));
        assertTrue(result.precedes(1727029999999L, 9001));
        assertFalse(result.precedes(1727030000000L, 9000));
        assertFalse(result.precedes(1727030000001L, 1));
        assertEquals("0:1", NativeFavoriteStore.boundary("0:1").encode());
        for (String bad : List.of("", "1:0", "01:2", "1:01", "1:9223372036854775808", "1:2:3", "1:+2", "1:１", "1:2 OR 1=1")) {
            assertThrows(IOException.class, () -> NativeFavoriteStore.boundary(bad));
        }
        for (String bad : List.of("0", "-1", " 1", "01", "+1", "9223372036854775808")) {
            assertThrows(IOException.class, () -> NativeFavoriteStore.idNumber(bad));
        }
    }

    @Test public void onlyKnownTypesProduceSqlFilters() throws Exception {
        assertEquals("note", NativeFavoriteStore.kind(18));
        assertEquals("chat", NativeFavoriteStore.kind(14));
        assertEquals("video", NativeFavoriteStore.kind(16));
        assertEquals("other", NativeFavoriteStore.kind(0));
        assertEquals(" AND type IN (4,16)", NativeFavoriteStore.typeFilter("video"));
        assertThrows(IOException.class, () -> NativeFavoriteStore.typeFilter("other OR 1=1"));
    }

    @Test public void preservesNativeTextAndCapsUnicodeWithoutSplittingEmoji() throws Exception {
        FakeFavorite row = new FakeFavorite();
        row.q = "名字\n副标题";
        row.s = " 第一段\r\n😀\t第二段 ";
        NativeFavoriteStore.Fields result = NativeFavoriteStore.describe(row, "text");
        assertEquals("名字 副标题", result.title());
        assertEquals(row.s, result.text());
        assertEquals("甲😀", NativeFavoriteStore.bounded("甲😀乙", 2, true));
        assertEquals("🦊尾", NativeFavoriteStore.bounded("🦊\u0000尾", 2, true));
        assertTrue(result.matches("第二段"));
        assertFalse(result.matches("不存在"));
    }

    @Test public void handlesNotesAndChatTextWithoutExposingMediaFields() throws Exception {
        FakeFavorite row = new FakeFavorite();
        row.s = "only fallback";
        row.f = List.of(new FakeAttachment(8, "/data/user/999/no-read.html", "/storage/private"),
                new FakeAttachment(1, "", "第一条\n换行"), new FakeAttachment(1, "", "第二条"));
        for (String kind : List.of("note", "chat")) {
            NativeFavoriteStore.Fields result = NativeFavoriteStore.describe(row, kind);
            assertEquals("第一条\n换行\n第二条", result.text());
            assertEquals("", result.url());
            assertFalse(result.matches("private"));
        }
    }

    @Test public void extractsLinkMetadataAndSanitizesTheUrl() throws Exception {
        FakeFavorite row = new FakeFavorite();
        row.m = new FakeWeb();
        row.m.d = "微信文章";
        row.m.f = "简介";
        row.m.h = "https://www.example.com/article?id=8";
        assertEquals(new NativeFavoriteStore.Fields("微信文章", "简介", row.m.h),
                NativeFavoriteStore.describe(row, "link"));
        row.d = new FakeSource();
        row.d.y = "https://example.com/backup";
        row.m.h = "https://secret@example.com/";
        assertEquals(row.d.y, NativeFavoriteStore.describe(row, "link").url());
        for (String bad : List.of("file:///tmp/test.txt", "//example.com/path", "javascript:alert(1)",
                "https://example.com/a b", "https://example.com/\u00a0", "https://example.com/" + "图".repeat(800))) {
            assertEquals("", NativeFavoriteStore.safeUrl(bad));
        }
    }

    @Test public void onlyExposesPublicFileMetadata() throws Exception {
        FakeFavorite row = new FakeFavorite();
        row.f = List.of(new FakeAttachment(8, "测试 文件.txt", "普通文件"));
        NativeFavoriteStore.Fields result = NativeFavoriteStore.describe(row, "file");
        assertEquals("测试 文件.txt", result.title());
        assertEquals("普通文件", result.text());
        assertEquals("", result.url());
    }

    public static final class FakeFavorite {
        public String q = "", s = "";
        public List<FakeAttachment> f = List.of();
        public FakeWeb m;
        public FakeSource d;
    }

    public static final class FakeAttachment {
        public final int I;
        public final String d, f;
        public final String cachedPath = "/data/user/999/private_file.txt";

        FakeAttachment(int type, String title, String text) {
            I = type;
            d = title;
            f = text;
        }
    }

    public static final class FakeWeb {
        public String d, f, h;
    }

    public static final class FakeSource {
        public String y;
    }
}
