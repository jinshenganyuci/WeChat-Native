package cc.nanci.hermes.m1.adapter;

import java.io.IOException;
import org.junit.Test;
import static org.junit.Assert.*;

public class NativeFavoritesTest {
    public static class Item {
        public int field_type, field_sourceType;
        public String field_sourceId, field_fromUser, field_toUser;
        public long field_sourceCreateTime;
        public Proto field_favProto = new Proto();
    }
    public static class Proto {
        String title, text;
        Source source;
        public void e(String value) { text = value; }
        public void p(String value) { title = value; }
        public void o(Source value) { source = value; }
    }
    public static class Source {
        String sender, receiver, id, url;
        int type;
        long time;
        public void i(int value) { type = value; }
        public void f(String value) { sender = value; }
        public void k(String value) { receiver = value; }
        public void j(String value) { id = value; }
        public void g(String value) { url = value; }
        public void d(long value) { time = value; }
    }
    static Item build(String kind, String text, String url, String title) throws Exception {
        return (Item) NativeFavorites.draft(Item.class, Source.class, "self", "source", kind, text, url, title, 27L);
    }

    @Test public void stableDistinctSources() throws Exception {
        String key = "f".repeat(64);
        assertEquals("wn_" + key, NativeFavorites.sourceId("text", key, ""));
        assertEquals("123", NativeFavorites.sourceId("message", key, "123"));
        assertThrows(IOException.class, () -> NativeFavorites.sourceId("message", key, "0123"));
        assertThrows(IOException.class, () -> NativeFavorites.sourceId("text", key, "123"));
        assertThrows(IOException.class, () -> NativeFavorites.sourceId("text", "", ""));
    }

    @Test public void nativeDraft() throws Exception {
        Item a = build("text", "笔记\n2 🍵", "", "");
        assertEquals(1, a.field_type);
        assertEquals(4, a.field_sourceType);
        assertEquals("笔记\n2 🍵", a.field_favProto.text);
        Source s = a.field_favProto.source;
        assertEquals(4, s.type);
        assertEquals("source", s.id);
        assertEquals("self", s.sender);
        assertEquals("self", s.receiver);
        assertEquals(27, s.time);
        Item b = build("link", "", "https://example.com/a", "");
        assertEquals(5, b.field_type);
        assertEquals("example.com", b.field_favProto.title);
        assertEquals("https://example.com/a", b.field_favProto.source.url);
        assertThrows(IOException.class, () -> build("link", "", "file:///etc/hosts", ""));
        assertThrows(IOException.class, () -> build("link", "", "https://user:pass@example.com", ""));
        assertThrows(IOException.class, () -> build("note", "abc", "", ""));
    }

    @Test public void exactReadback() {
        assertTrue(NativeFavorites.matches("", "text", "a", "", "7", "text", "a", ""));
        assertFalse(NativeFavorites.matches("6", "text", "a", "", "7", "text", "a", ""));
        assertFalse(NativeFavorites.matches("", "note", "a", "", "7", "text", "a", ""));
        assertFalse(NativeFavorites.matches("", "text", "a", "", "7", "text", "b", ""));
        assertFalse(NativeFavorites.matches("", "link", "", "x", "7", "link", "", "y"));
    }
}
