package cc.nanci.hermes.m1.adapter;

import java.io.IOException;
import org.junit.Test;

import static org.junit.Assert.*;

public class CurrentStoreTest {
    private static final String BASE = "/data/user/999/com.tencent.mm/MicroMsg/0123456789abcdef0123456789abcdef/";
    private static final String MAIN = BASE + "EnMicroMsg.db";

    @Test public void onlyThePinnedCloneAndExactAccountDirectoryCanBeSelected() {
        assertTrue(CurrentStore.owned(MAIN, MAIN));
        assertTrue(CurrentStore.owned(MAIN, BASE + "contacts.db"));
        for (String bad : new String[]{null, "", MAIN.replace("/999/", "/0/"),
                MAIN.replace("/999/", "/998/"), MAIN.replace("/user/999/", "/data/"),
                MAIN.replace("0123", "zzzz"), BASE + "../old/EnMicroMsg.db",
                BASE + "nested/rcontact.db", BASE + ".db", MAIN + "-wal",
                MAIN + "\0", MAIN.replace("com.tencent.mm", "com.tencent.mm.fake")}) {
            assertFalse(CurrentStore.owned(MAIN, bad));
            assertFalse(CurrentStore.owned(bad, bad));
        }
        assertFalse(CurrentStore.owned(MAIN, MAIN.replace("0123", "bbbb")));
        assertFalse(CurrentStore.owned(BASE + "contacts.db", MAIN));
    }

    @Test public void selectGuardRejectsMutationsAndUnknownTables() throws Exception {
        assertEquals("message", CurrentStore.table("SELECT MAX(msgId) FROM message"));
        assertEquals("rcontact", CurrentStore.table("SELECT username FROM rcontact WHERE username=?"));
        assertEquals("chatroom", CurrentStore.table("SELECT memberlist FROM chatroom WHERE chatroomname=?"));
        assertEquals("message", CurrentStore.table(NativeInbox.HIGH_WATER));
        assertEquals("message", CurrentStore.table(NativeInbox.HEADERS));
        assertEquals("message", CurrentStore.table(NativeInbox.ROOM_SOURCE));
        assertFalse(NativeInbox.ROOM_SOURCE.contains("content"));
        assertEquals("message", CurrentStore.table(NativeInbox.BODY));
        assertEquals("message", CurrentStore.table(NativeInbox.QUOTED));
        for (String bad : new String[]{null, "", "DELETE FROM message", "SELECT x FROM secrets",
                "SELECT 1 FROM message;DELETE FROM message", "SELECT * FROM message --no",
                "SELECT * FROM message/*test*/", "SELECT * FROM message JOIN rcontact",
                "SELECT * FROM message UNION SELECT 1", "SELECT * FROM message WHERE id IN (SELECT id FROM rcontact)"}) {
            assertThrows(IOException.class, () -> CurrentStore.table(bad));
        }
    }

    public static final class Database {
        final String path;
        final String table;
        boolean open = true;
        int requests, closes;

        Database(String path, String table) {
            this.path = path;
            this.table = table;
        }
        public String getPath() { return path; }
        public boolean isOpen() { return open; }
        public Cursor rawQuery(String sql, Object[] args) {
            requests++;
            assertEquals(1, args.length);
            assertTrue(sql.startsWith("SELECT 1 FROM sqlite_master "));
            return new Cursor(this, table.equals(args[0]));
        }
    }

    public static final class Cursor {
        final Database db;
        final boolean present;
        Cursor(Database db, boolean present) {
            this.db = db;
            this.present = present;
        }
        public boolean moveToNext() { return present; }
        public void close() { db.closes++; }
    }

    @Test public void neverProbeTablesInAnOldAccountOrInactiveStore() throws Exception {
        Database old = new Database(MAIN.replace("0123", "bbbb"), "rcontact");
        Database owner = new Database(MAIN.replace("/999/", "/0/"), "rcontact");
        Database closed = new Database(MAIN, "rcontact");
        closed.open = false;
        Database main = new Database(MAIN, "message");
        Database child = new Database(BASE + "contacts.db", "rcontact");
        Object[] handles = {null, old, owner, closed, main, child};
        assertSame(child, CurrentStore.select(handles, MAIN, "rcontact"));
        assertSame(main, CurrentStore.select(handles, MAIN, "message"));
        assertThrows(IOException.class, () -> CurrentStore.select(handles, MAIN, "chatroom"));
        assertEquals(0, old.requests + owner.requests + closed.requests);
        assertEquals(3, main.closes);
        assertEquals(3, child.closes);
    }

    @Test public void ambiguousTablesAreRejectedAndProbesClosed() {
        Database one = new Database(MAIN, "rcontact");
        Database two = new Database(BASE + "contacts.db", "rcontact");
        IOException ambiguous = assertThrows(IOException.class,
                () -> CurrentStore.select(new Object[]{one, two}, MAIN, "rcontact"));
        assertEquals("store_ambiguous", ambiguous.getMessage());
        assertEquals(1, one.closes);
        assertEquals(1, two.closes);
    }
}
