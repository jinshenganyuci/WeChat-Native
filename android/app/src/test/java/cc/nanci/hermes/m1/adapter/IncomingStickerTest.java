package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;

import java.io.ByteArrayInputStream;
import java.io.DataInputStream;
import java.io.FileNotFoundException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.Base64;
import java.util.Set;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;

/** Synthetic 3240 sticker records. Neither the scanner nor the fixtures use a phone or a network. */
public final class IncomingStickerTest {
    // Small generated 2x2 images. The WebP animation has two different frames.
    private static final byte[] PNG = bytes("iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAAAAABX3VL4AAAADklEQVR42mNg"
            + "YGBgYAAAAAYAAW/q15wAAAAASUVORK5CYII=");
    private static final byte[] JPG = bytes("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsL"
            + "DBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAACAAIBAREA/8QAFAAB"
            + "AAAAAAAAAAAAAAAAAAAACP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AP7//2Q==");
    private static final byte[] WEBP = bytes("UklGRhoAAABXRUJQVlA4TA4AAAAvAUAAAAcQEf0PRET/Aw==");
    private static final byte[] ANIM = bytes("UklGRoQAAABXRUJQVlA4WAoAAAACAAAAAQAAAQAAQU5JTQYAAAAAAAAAAABB"
            + "Tk1GJgAAAAAAAAAAAAEAAAEAAMgAAAJWUDhMDgAAAC8BQAAABxAR/Q9ERP8DQU5NRioAAAAAAAAAAAABAAAB"
            + "AADIAAAAVlA4TBEAAAAvAUAAAAdQwAIWsP+BiOh/AAA=");
    private static final byte[] GIF = bytes("R0lGODdhAgACAIEAAAAAAAAAAAAAAAAAACwAAAAAAgACAAAIBgABCAQQEAA7");

    private static byte[] bytes(String data) { return Base64.getDecoder().decode(data); }

    public static final class Parsed {
        public String d;
        public Parsed(String body) { d = body; }
    }

    public static final class Store {
        static final ThreadLocal<Store> active = new ThreadLocal<>();
        static final String ROOT = "/data/user/999/com.tencent.mm/fixture/emoji";
        boolean emptyColumn, missing, wrapped, evicted;
        String key, resource, group = "", path = ROOT + "/item";
        int reads, opens;
        byte[] cache, rendered, changed;
        public int i = 8;
        public String r;

        public String B0() { return emptyColumn ? "" : key; }
        public String j() { return key; }
        public String O1() { return "app"; }
        public static Store v(String body) { return active.get(); }
        public static Store c(Class<?> service) { return active.get(); }
        public Store Rj() { return this; }
        public Store N(String id) { assertEquals(key, id); return missing ? null : this; }
        public String getMd5() { return resource; }
        public String S0() { return key; }
        public String getGroupId() { return group; }
        public String c1() { return path; }
        public int a2() { return wrapped ? 1 : 0; }
        public static String b(String type) { assertEquals("emoji", type); return ROOT; }
        public static long k(String path) { assertEquals(active.get().path, path); return active.get().cache.length; }
        public static InputStream F(String path) {
            Store store = active.get();
            assertEquals(store.path, path);
            store.opens++;
            return new ByteArrayInputStream(store.opens == 2 && store.changed != null ? store.changed : store.cache);
        }
        public byte[] E(Store item) throws FileNotFoundException {
            assertSame(this, item);
            reads++;
            if (evicted) throw new FileNotFoundException();
            return rendered;
        }
    }

    private final ClassLoader loader = new ClassLoader(getClass().getClassLoader()) {
        @Override public Class<?> loadClass(String name) throws ClassNotFoundException {
            return switch (name) {
                case "com.tencent.mm.storage.i9", "oz0.r", "dn5.n0", "m70.h", "pa2.t", "db2.h",
                     "com.tencent.mm.storage.emotion.EmojiInfo", "com.tencent.mm.vfs.d7",
                     "com.tencent.mm.vfs.x7" -> Store.class;
                case "com.tencent.mm.storage.z4" -> Parsed.class;
                default -> super.loadClass(name);
            };
        }
    };

    private final Store store = new Store();

    @Before public void setup() throws Exception {
        Store.active.set(store);
        load(PNG);
    }

    @After public void close() { Store.active.remove(); }

    private void load(byte[] data) throws Exception {
        store.cache = store.rendered = data;
        store.resource = store.r = store.key = NativeReceipt.hex(MessageDigest.getInstance("MD5").digest(data));
    }

    private void check(long type, boolean first, StickerFormat expected, byte[] original) throws Exception {
        IncomingMedia.Source source = Media3240.stickerSource(loader, store, type, first);
        try (DataInputStream stream = new DataInputStream(source.stream)) {
            assertEquals(expected.mime, source.mime);
            assertEquals(expected.filename, source.filename);
            assertEquals(original.length, source.size);
            byte[] received = new byte[original.length];
            stream.readFully(received);
            assertEquals(-1, stream.read());
            assertArrayEquals(original, received);
        }
    }

    private void missing(String state, long type, boolean first) {
        IncomingMedia.Missing error = assertThrows(IncomingMedia.Missing.class,
                () -> Media3240.stickerSource(loader, store, type, first));
        assertEquals(state, error.state);
    }

    @Test public void admitBeforeCacheAndNeverReturnPlaceholderBytes() throws Exception {
        NativeInbox.Header message = new NativeInbox.Header(7, 42, "friend", 47, null);
        assertTrue(message.allowed("me", Set.of("friend")));
        assertEquals("native_gif", message.kind());
        assertEquals("", message.body("untrusted"));
        store.missing = true;
        missing("pending", 47, true);
        assertEquals(0, store.reads);
        store.missing = false;
        store.cache = new byte[0];
        store.rendered = GIF; // A different resource or placeholder is not the requested PNG.
        missing("pending", 47, false);
        assertEquals(1, store.reads);
        store.cache = PNG;
        check(47, false, StickerFormat.PNG, PNG);
        assertEquals(1, store.reads);
    }

    @Test public void lateMetadataCanBeReadAfterTheOnlyDownloadClaimWasConsumed() throws Exception {
        for (long type : new long[]{47, 49, 0x100031}) {
            load(ANIM);
            store.group = "fixture.store.pack";
            store.wrapped = true;
            store.missing = true;
            missing("pending", type, true);
            store.missing = false;
            store.cache = new byte[0];
            store.rendered = null;
            missing("pending", type, false);
            store.rendered = PNG;
            missing("pending", type, false);
            store.rendered = ANIM;
            check(type, false, StickerFormat.WEBP, ANIM);
        }
        assertEquals(9, store.reads);
        assertEquals(0, store.opens);
        load(GIF);
        store.cache = new byte[0];
        IncomingMedia.Missing pending = assertThrows(IncomingMedia.Missing.class,
                () -> Media3240.gifSource(loader, store, store));
        assertEquals("pending", pending.state);
        assertEquals(9, store.reads);
    }

    @Test public void exactResourceAvailableThroughNativeReaderBeforeCacheAppears() throws Exception {
        store.cache = new byte[0];
        check(47, true, StickerFormat.PNG, PNG);
        assertEquals(1, store.reads);
        assertEquals(0, store.opens);
    }

    @Test public void plainStickersPreserveOriginalCodecAndAnimationWithOrWithoutImagePathColumn() throws Exception {
        byte[] orbit = Files.readAllBytes(Paths.get("src/debug/res/raw/orbit_m1.gif"));
        for (boolean empty : new boolean[]{true, false}) {
            store.emptyColumn = empty;
            load(PNG);
            check(47, true, StickerFormat.PNG, PNG);
            load(JPG);
            check(47, true, StickerFormat.JPEG, JPG);
            load(WEBP);
            check(47, true, StickerFormat.WEBP, WEBP);
            load(ANIM);
            check(47, true, StickerFormat.WEBP, ANIM);
            load(GIF);
            check(47, true, StickerFormat.GIF, GIF);
            load(orbit);
            check(47, true, StickerFormat.GIF, orbit);
        }
        assertEquals(0, store.reads);
    }

    @Test public void wrappedStoreStickersUseOnlyTheNativeRepresentationAndOutgoingStillRequiresGif() throws Exception {
        store.group = "fixture.store.pack";
        store.wrapped = true;
        assertEquals("native_gif", Media3240.subtype(loader, store, 49));
        for (long type : new long[]{47, 49, 0x100031}) {
            load(PNG);
            check(type, true, StickerFormat.PNG, PNG);
            load(ANIM);
            check(type, true, StickerFormat.WEBP, ANIM);
            load(GIF);
            check(type, false, StickerFormat.GIF, GIF);
            load(JPG);
            check(type, true, StickerFormat.JPEG, JPG);
        }
        assertEquals(0, store.opens);
        assertEquals(12, store.reads);
        assertThrows(IncomingMedia.Missing.class, () -> Media3240.gifSource(loader, store, store));
        store.rendered = new byte[80];
        missing("unavailable", 47, true);
        store.rendered = null;
        missing("pending", 47, true);
        store.evicted = true;
        missing("pending", 47, true);
    }

    @Test public void neverSubstituteAChangedCacheEntryOrAnotherShare() throws Exception {
        store.i = 6;
        missing("unavailable", 49, true);
        missing("unavailable", 0x100031, true);
        missing("unavailable", 3, true);
        store.resource = "0".repeat(32);
        missing("unavailable", 47, true);
        store.resource = store.key;
        store.group = "../other";
        missing("unavailable", 47, true);
        store.group = "";
        store.path = "/data/user/0/com.tencent.mm/other/emoji/a";
        missing("unavailable", 47, true);
        assertEquals(0, store.opens);
        store.path = Store.ROOT + "/original";
        store.changed = PNG.clone();
        store.changed[25] ^= 1;
        try (InputStream source = Media3240.stickerSource(loader, store, 47, false).stream) {
            new DataInputStream(source).readFully(new byte[PNG.length]);
            assertThrows(IncomingMedia.Missing.class, source::read);
        }
    }

    @Test public void incompleteBytesRemainPendingAndUnrelatedRiffIsRejected() throws Exception {
        store.cache = Arrays.copyOf(PNG, 24);
        missing("pending", 47, false);
        store.cache = Arrays.copyOf(GIF, GIF.length - 1);
        missing("pending", 47, false);
        store.cache = Arrays.copyOf(ANIM, ANIM.length - 1);
        missing("pending", 47, false);
        byte[] wave = WEBP.clone();
        wave[10] = 'V';
        assertNull(StickerFormat.identify(wave, wave.length));
        byte[] unknown = WEBP.clone();
        unknown[15] = '?';
        assertNull(StickerFormat.identify(unknown, unknown.length));
        byte[] lossy = WEBP.clone();
        lossy[15] = ' ';
        assertEquals(StickerFormat.WEBP, StickerFormat.identify(lossy, lossy.length));
    }
}
