package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;

import java.io.ByteArrayInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.reflect.InvocationTargetException;
import java.net.URL;
import java.net.URLClassLoader;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import org.json.JSONObject;
import org.junit.BeforeClass;
import org.junit.ClassRule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

/**
 * Exercise the actual fetch entry point, including both native parsers, attachment indexes,
 * download submission, later polling, quote revalidation and byte delivery. The Android unit
 * test jar throws on Process/Looper/JSON calls, so install small stand-ins in a private loader.
 * No Android process, network, actual messages, or account files are involved.
 */
public final class DocumentFlowTest {
    @ClassRule public static final TemporaryFolder runtime = new TemporaryFolder();

    @BeforeClass public static void platform() throws Exception {
        // These names are resolved by the JVM itself (including Class.forName in NativeAccount).
        Map<String, String> definitions = Map.of(
            "android.os.Process", "public static int myUid(){return 99910355;}",
            "android.os.Looper", "public static Looper myLooper(){return null;} "
                    + "public static Looper getMainLooper(){return new Looper();}",
            "android.os.SystemClock", "public static long elapsedRealtime(){return 12345L;}",
            "android.app.Application", "public static String getProcessName(){return \"com.tencent.mm\";}",
            "org.json.JSONArray", "public JSONArray(java.util.Collection<?> items){}",
            "org.json.JSONObject", """
                private final java.util.Map<String,Object> map = new java.util.HashMap<>();
                public JSONObject put(String k,Object v){ map.put(k,v); return this; }
                public JSONObject put(String k,long v){ return put(k,Long.valueOf(v)); }
                public JSONObject put(String k,boolean v){ return put(k,Boolean.valueOf(v)); }
                public boolean optBoolean(String k){ return Boolean.TRUE.equals(map.get(k)); }
                public boolean has(String k){ return map.containsKey(k); }
                public Object opt(String k){ return map.get(k); }
                """,
            "jr0.i1", """
                private static final a0 instance = new a0();
                public static a0 x(){return instance;}
                public static boolean i(){return true;}
                public static boolean a(){return true;}
                """,
            "jr0.a0", """
                private final com.tencent.mm.storage.o3 config = new com.tencent.mm.storage.o3();
                public com.tencent.mm.storage.o3 c(){return config;}
                public String g(){return d()+"EnMicroMsg.db";}
                public String d(){return "/data/user/999/com.tencent.mm/MicroMsg/0123456789abcdef0123456789abcdef/";}
                """,
            "com.tencent.mm.storage.o3", "public Object n(int slot,Object fallback){return slot==2?\"wxid_bot\":fallback;}"
        );
        Path root = runtime.getRoot().toPath();
        List<String> args = new ArrayList<>(List.of("-proc:none", "-d", root.toString()));
        for (var entry : definitions.entrySet()) {
            String name = entry.getKey();
            int dot = name.lastIndexOf('.');
            Path file = root.resolve(name.replace('.', '/') + ".java");
            Files.createDirectories(file.getParent());
            String source = "package " + name.substring(0, dot) + "; public final class "
                    + name.substring(dot + 1) + "{" + entry.getValue() + "}";
            Files.write(file, source.getBytes(java.nio.charset.StandardCharsets.UTF_8));
            args.add(file.toString());
        }
        // Android's compile stubs omit javax.tools. The JVM that runs the tests is the build JDK.
        Object compiler = Class.forName("javax.tools.ToolProvider").getMethod("getSystemJavaCompiler").invoke(null);
        assertNotNull(compiler);
        assertEquals(0, Class.forName("javax.tools.Tool").getMethod("run", InputStream.class,
                OutputStream.class, OutputStream.class, String[].class)
                .invoke(compiler, null, null, null, args.toArray(new String[0])));
    }

    private void exercise(String method) throws Exception {
        URL[] paths = {runtime.getRoot().toURI().toURL(), getClass().getProtectionDomain().getCodeSource().getLocation(),
                IncomingMedia.class.getProtectionDomain().getCodeSource().getLocation()};
        try (URLClassLoader loader = new URLClassLoader(paths, getClass().getClassLoader()) {
            @Override protected Class<?> loadClass(String name, boolean resolve) throws ClassNotFoundException {
                if (!name.startsWith("cc.nanci.hermes.m1.adapter.")
                        && !Files.isRegularFile(runtime.getRoot().toPath().resolve(name.replace('.', '/') + ".class")))
                    return super.loadClass(name, resolve);
                Class<?> type = findLoadedClass(name);
                if (type == null) type = findClass(name);
                if (resolve) resolveClass(type);
                return type;
            }
        }) {
            loader.loadClass(Flow.class.getName()).getMethod(method).invoke(null);
        } catch (InvocationTargetException error) {
            throw new AssertionError(method, error.getCause());
        }
    }

    @Test public void desktopAndMobileGoThroughNativeQueueAndKeepAllBytes() throws Exception {
        exercise("plain");
    }

    @Test public void quoteRecoversTheSameDocumentWithoutQueuingTwice() throws Exception {
        exercise("quote");
    }

    @Test public void differentDestinationOrChangedPayloadNeverEnqueues() throws Exception {
        exercise("mismatch");
    }

    @Test public void desktopResendReusesVerifiedInboundIndexBeforeOrAfterSource() throws Exception {
        exercise("resend");
    }

    @Test public void quotedDesktopFileCanResolveACompletedInboundDuplicate() throws Exception {
        exercise("quotedDuplicate");
    }

    @Test public void inboundDuplicateRequiresExactConversationResourceAndBytes() throws Exception {
        exercise("rejectDuplicate");
    }

    public static final class Flow {
        static final String CHAT = "wxid_peer";
        static final String SELF = "wxid_bot";
        static final String ROOT = "/data/user/999/com.tencent.mm/fixture/";
        static final byte[] BYTES = "# Sample\n".concat("v".repeat(10201)).getBytes(java.nio.charset.StandardCharsets.UTF_8);
        static final String RESOURCE = "id" + "0".repeat(232);
        static final String PATH = ROOT + "c2c//opendata/fixture/report(2).md";
        static final Store store = new Store();
        static final ClassLoader api = new ClassLoader(Flow.class.getClassLoader()) {
            @Override public Class<?> loadClass(String name) throws ClassNotFoundException {
                return switch (name) {
                    case "com.tencent.wcdb.database.SQLiteDatabase", "pz0.i0", "pz0.h0", "pz0.t", "pz0.s",
                         "com.tencent.mm.pluginsdk.model.app.u5", "com.tencent.mm.pluginsdk.model.app.k0",
                         "com.tencent.mm.vfs.x7", "com.tencent.mm.vfs.d7", "el5.n0",
                         "o61.i9", "com.tencent.mm.modelbase.t1" -> Store.class;
                    case "com.tencent.mm.storage.i9", "tm.d8" -> Message.class;
                    case "com.tencent.mm.plugin.msgquote.model.MsgQuoteItem" -> Quoted.class;
                    case "oz0.r" -> App.class;
                    case "com.tencent.mm.pluginsdk.model.app.d", "tm.s", "el5.f0" -> Attachment.class;
                    case "q54.l0", "com.tencent.mm.modelbase.o1" -> Download.class;
                    case "com.tencent.mm.modelbase.v0" -> Runnable.class;
                    default -> super.loadClass(name);
                };
            }
        };

        public static final class Quoted { public long e = 810; }

        static String checksum(byte[] data) {
            try {
                return NativeReceipt.hex(MessageDigest.getInstance("MD5").digest(data));
            } catch (java.security.NoSuchAlgorithmException e) {
                throw new AssertionError(e);
            }
        }

        public static final class App {
            public int i = 6;
            public long m = BYTES.length;
            public String f = "example.md", p = "md", q = RESOURCE, M = "a".repeat(194), u = checksum(BYTES);
            public Quoted x2;
            public String n() { return f; }
            public static App v(String body) {
                if ("quote".equals(body)) {
                    App reply = new App();
                    reply.i = 57;
                    reply.f = "Please summarize";
                    reply.x2 = new Quoted();
                    return reply;
                }
                if ("raw".equals(body)) return store.raw;
                assertEquals("app", body);
                return store.app;
            }
        }

        public static final class Message {
            public int F;
            final long local;
            int type;
            Message(long id, int type) { this.local = id; this.type = type; }
            public long getMsgId() { return local; }
            public long G0() { return local + 800; }
            public String N0() { return CHAT; }
            public int C0() { return 0; }
            public int M0() { return 2; }
            public int getType() { return type; }
            public String O1() { return type == NativeInbox.APP_QUOTE ? "quote" : "app"; }
            public String j() { return "raw"; }
        }

        public static final class Attachment {
            public long field_msgInfoId, field_type = 6, field_totalLen = BYTES.length,
                    field_status = 101, field_offset, field_netTimes;
            public String field_msgInfoTalker, field_mediaSvrId, field_fileFullPath = PATH;
            public boolean field_isUpload;
            void copy(Attachment source) throws Exception {
                for (var field : Attachment.class.getFields()) field.set(this, field.get(source));
            }
        }

        public static final class Download {
            final Attachment g;
            final long m;
            final String n;
            public Download(long local, String chat, String id, Runnable callback) {
                assertNull(callback);
                assertEquals(store.row.field_mediaSvrId, id);
                m = local;
                n = chat;
                g = store.selected == null ? store.row : store.selected;
            }
        }

        public static final class Cursor {
            final Object[] columns;
            boolean seen;
            Cursor(Object... values) { columns = values; }
            public boolean moveToNext() { if (seen) return false; seen = true; return true; }
            public String getString(int i) { return (String) columns[i]; }
            public long getLong(int i) { return ((Number) columns[i]).longValue(); }
            public void close() {}
        }

        public static final class Store {
            public static final Store t1 = new Store(), u1 = t1;
            public static final Map<Store, Boolean> sActiveDatabases = Map.of(t1, true);
            final Message message = new Message(10, 49);
            final Message reply = new Message(20, NativeInbox.APP_QUOTE);
            final App app = new App();
            App raw = app;
            Attachment row, selected, indexed;
            boolean scoped = true, staleIndex;
            byte[] bytes = BYTES;
            int initialized, submitted, opened;

            public String getPath() {
                return "/data/user/999/com.tencent.mm/MicroMsg/0123456789abcdef0123456789abcdef/EnMicroMsg.db";
            }
            public boolean isOpen() { return true; }
            public Cursor rawQuery(String sql, Object[] values) {
                if (sql.startsWith("SELECT 1 FROM sqlite_master")) return new Cursor(1);
                if (sql.startsWith("SELECT username FROM rcontact")) {
                    assertEquals(CHAT, values[0]);
                    return new Cursor(CHAT);
                }
                Message src = k(CHAT, Long.parseLong((String) values[0]));
                assertNotNull(src);
                assertEquals(Long.toString(src.getMsgId()), values[0]);
                assertEquals(Long.toString(src.G0()), values[1]);
                assertEquals(CHAT, values[2]);
                assertEquals(Integer.toString(src.getType()), values[3]);
                if (sql.equals(NativeInbox.QUOTED)) return new Cursor(src.local, src.G0(), CHAT, src.type, null, 42L);
                assertEquals(NativeInbox.BODY, sql);
                return new Cursor(null, null, 0L, 42L);
            }
            public Message k(String chat, long id) {
                assertEquals(CHAT, chat);
                return id == store.message.local ? store.message : id == store.reply.local ? store.reply : null;
            }
            public Message l(String chat, long id) { return k(chat, id - 800); }
            public boolean a(String table) { assertEquals("appattach", table); return store.scoped; }
            public static Store Rj() { return store; }
            public boolean get(Attachment into, String[] keys) throws Exception {
                Attachment match = row;
                if (keys[0].equals("mediaSvrId")) {
                    if (indexed != null) match = indexed;
                    if (match == null || (!staleIndex && !into.field_mediaSvrId.equals(match.field_mediaSvrId)))
                        return false;
                } else {
                    assertArrayEquals(scoped ? new String[]{"msgInfoId", "msgInfoTalker"}
                                              : new String[]{"msgInfoId"}, keys);
                    if (indexed != null && into.field_msgInfoId == indexed.field_msgInfoId) match = indexed;
                    if (match == null || match.field_msgInfoId != into.field_msgInfoId
                            || (scoped && !into.field_msgInfoTalker.equals(match.field_msgInfoTalker))) return false;
                }
                into.copy(match);
                return true;
            }
            public boolean get(long id, Attachment into) { return false; }
            public static boolean Y(String id, Message message) {
                assertSame(store.message, message);
                assertNull(store.row);
                store.initialized++;
                store.row = new Attachment();
                store.row.field_msgInfoId = message.local;
                store.row.field_msgInfoTalker = CHAT;
                store.row.field_mediaSvrId = id;
                return true;
            }
            public static Store e() { return store; }
            public boolean g(Download job) {
                assertEquals(message.local, job.m);
                assertEquals(CHAT, job.n);
                assertSame(row, job.g);
                submitted++;
                return true;
            }
            public static String b(String type) { return ROOT + type; }
            public static boolean j(String path) { assertEquals(PATH, path); return false; }
            public static long k(String path) { assertEquals(PATH, path); return store.bytes.length; }
            public static String p(String path) { assertEquals(PATH, path); return checksum(store.bytes); }
            public static InputStream F(String path) {
                assertEquals(PATH, path);
                store.opened++;
                return new ByteArrayInputStream(store.bytes);
            }
        }

        static IncomingMedia open(boolean quote, boolean first) throws Exception {
            Message row = quote ? store.reply : store.message;
            JSONObject request = new JSONObject().put("kind", "file").put("local_id", row.local)
                    .put("message_id", Long.toString(row.G0())).put("sender_id", CHAT)
                    .put("target", CHAT).put("start_download", first);
            if (quote) request.put("quoted_message_id", Long.toString(store.message.G0()));
            return IncomingMedia.open(api, SELF, request, null);
        }

        static void pending(boolean quote, boolean first) {
            IncomingMedia.Missing wait = assertThrows(IncomingMedia.Missing.class, () -> open(quote, first));
            assertEquals("pending", wait.state);
        }

        static void read(boolean quote, boolean first) throws Exception {
            try (IncomingMedia blob = open(quote, first)) {
                assertEquals("example.md", blob.filename);
                assertEquals(BYTES.length, blob.size);
                byte[] received = new byte[BYTES.length];
                assertEquals(received.length, blob.read(received, received.length));
                blob.complete();
                assertArrayEquals(BYTES, received);
            }
        }

        static void complete(Attachment a) {
            a.field_status = 199;
            a.field_offset = BYTES.length;
        }

        public static void plain() throws Exception {
            assertEquals(10210, BYTES.length);
            pending(false, true);
            assertEquals(1, store.initialized);
            assertEquals(1, store.submitted);
            pending(false, false);
            complete(store.row);
            read(false, false);
            store.message.type = 0x41000031;
            read(false, false);
            assertEquals(1, store.submitted);
            assertEquals(2, store.opened);
        }

        public static void quote() throws Exception {
            store.message.type = 0x41000031;
            pending(true, true);
            pending(false, true);
            assertEquals(1, store.initialized);
            assertEquals(1, store.submitted);
            complete(store.row);
            read(true, false);
            assertEquals(1, store.opened);
        }

        public static void mismatch() {
            store.raw = new App();
            store.raw.q = "different";
            assertThrows(IncomingMedia.Missing.class, () -> open(false, true));
            assertEquals(0, store.initialized);
            store.raw = store.app;
            store.selected = new Attachment();
            store.selected.field_msgInfoId = 13;
            store.selected.field_msgInfoTalker = "wxid_other";
            assertThrows(IncomingMedia.Missing.class, () -> open(false, true));
            assertEquals(1, store.initialized);
            assertEquals(0, store.submitted);
            assertEquals(0, store.opened);
        }

        // Desktop resend: no appattach for the requested message. A mediaSvrId lookup instead
        // finds an already downloaded copy on another incoming row of this conversation.
        static void duplicate(long other) {
            store.scoped = false;
            store.message.type = 0x41000031;
            store.indexed = new Attachment();
            store.indexed.field_msgInfoId = other;
            store.indexed.field_msgInfoTalker = CHAT;
            store.indexed.field_mediaSvrId = RESOURCE;
            complete(store.indexed);
        }

        public static void resend() throws Exception {
            duplicate(8);
            read(false, true);
            duplicate(12);
            store.indexed.field_status = 101;
            store.indexed.field_offset = 1024;
            pending(false, true);
            complete(store.indexed);
            read(false, false);
            assertEquals(0, store.submitted);
            assertEquals(0, store.initialized);
        }

        public static void quotedDuplicate() throws Exception {
            duplicate(12);
            read(true, true);
            read(true, false);
            assertEquals(0, store.submitted);
            assertEquals(0, store.initialized);
        }

        static void denied() {
            assertThrows(IncomingMedia.Missing.class, () -> {
                try (IncomingMedia input = open(false, true)) {
                    input.read(new byte[BYTES.length], BYTES.length);
                    input.complete();
                }
            });
            assertEquals(0, store.submitted);
            assertEquals(0, store.initialized);
        }

        public static void rejectDuplicate() {
            duplicate(8);
            store.indexed.field_msgInfoTalker = "wxid_other";
            denied();
            duplicate(8);
            store.staleIndex = true;
            store.indexed.field_mediaSvrId = "different";
            denied();
            duplicate(8);
            store.staleIndex = false;
            store.app.q = "";
            store.indexed.field_mediaSvrId = Integer.toString(store.app.M.hashCode());
            denied();
            duplicate(8);
            store.app.q = RESOURCE;
            store.app.u = null;
            denied();
            store.app.u = checksum(BYTES);
            assertEquals(0, store.opened);
            store.bytes = Arrays.copyOf(BYTES, BYTES.length);
            store.bytes[0] ^= 1;
            denied();
            assertEquals(1, store.opened);
        }
    }
}
