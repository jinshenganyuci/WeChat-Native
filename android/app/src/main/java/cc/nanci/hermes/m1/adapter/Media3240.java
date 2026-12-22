package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.adapter.IncomingMedia.Missing;
import cc.nanci.hermes.m1.adapter.IncomingMedia.Source;
import cc.nanci.hermes.m1.media.AnimatedGif;
import java.io.BufferedInputStream;
import java.io.ByteArrayInputStream;
import java.io.DataInputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.InvocationTargetException;
import java.nio.charset.StandardCharsets;
import java.security.DigestInputStream;
import java.security.MessageDigest;
import java.util.Arrays;

/** 8.0.81/3240. No file searches, guessed filenames, URL downloads or raw XML exports. */
final class Media3240 {
    private static final String VFS = "com.tencent.mm.vfs.d7";
    private static final String MESSAGE = "com.tencent.mm.storage.i9";
    private static final String EMOJI = "com.tencent.mm.storage.emotion.EmojiInfo";

    private Media3240() {}

    static String subtype(ClassLoader loader, Object row, long type) throws Exception {
        if (type == 49) {
            Object app = NativeReceipt.appMessage(loader, row);
            if (app == null) return null;
            return switch (loader.loadClass("oz0.r").getField("i").getInt(app)) {
                case 6 -> "file";
                case 8 -> "native_gif";
                case 57 -> "quote";
                default -> null;
            };
        }
        if (type == 47) {
            Object emoji = sticker(loader, row, type, manager(loader));
            // w0() is the build's predicate for types 2 and 10. Check the format on fetch.
            if (emoji != null && (boolean) loader.loadClass(EMOJI).getMethod("w0").invoke(emoji)) {
                return "native_gif";
            }
        }
        return null;
    }

    static Source image(IncomingMedia.Verified media, boolean first, File cache) throws Exception {
        CurrentStore.Login login = media.login;
        NativeInbox.Header h = media.header;
        Object row = media.row;
        ClassLoader loader = login.loader;
        Object store = loader.loadClass("y71.a1").getMethod("Yj").invoke(null);
        Class<?> db = loader.loadClass("y71.k0");
        // Incoming pictures are indexed by server ID. H3 is the outgoing/local lookup.
        Object image = db.getMethod("R3", String.class, long.class).invoke(store, h.chat, h.server);
        Class<?> fields = loader.loadClass("y71.a0");
        if (image == null || fields.getField("a").getLong(image) <= 0) throw new Missing("pending");
        String chat = (String) fields.getField("m").get(image);
        long local = fields.getField("o").getLong(image);
        if (fields.getField("b").getLong(image) != h.server || (local > 0 && local != h.local)
                || (chat != null && !chat.isEmpty() && !h.chat.equals(chat))) {
            throw new Missing("unavailable");
        }
        // d3 resolves only the completed image, preferring the HD sibling if downloaded.
        if (!(boolean) fields.getMethod("l").invoke(image)) {
            if (NativeDownload.image(media, image, first)) throw new Missing("pending");
            String thumb = (String) fields.getField("g").get(image);
            throw new Missing(thumb == null || thumb.isEmpty() ? "pending" : "thumbnail");
        }
        String path = (String) db.getMethod("d3", loader.loadClass(MESSAGE)).invoke(store, row);
        if (path == null || path.isEmpty()) throw new Missing("pending");
        if (!under(path, root(loader, "c2c") + "/image") && !under(path, root(loader, "image2"))
                && !under(path, root(loader, "image")) && !under(path, legacy(login, "image2")))
            throw new Missing("unavailable");
        long size = length(loader, path);
        if (size < 8) throw new Missing("pending");
        if (size > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
        DataInputStream stream = new DataInputStream(new BufferedInputStream(open(loader, path)));
        try {
            stream.mark(8);
            byte[] head = new byte[8];
            stream.readFully(head);
            stream.reset();
            String mime = imageMime(head);
            if (mime == null && NativeRaster.wrapped(head)) {
                stream.close();
                media.recheck();
                return NativeRaster.convert(media, path, cache);
            }
            if (mime == null) throw new Missing("unavailable");
            return new Source("wechat-image" + (mime.equals("image/jpeg") ? ".jpg" : ".png"), mime, size, stream);
        } catch (Exception failure) {
            stream.close();
            throw failure;
        }
    }

    static String imageMime(byte[] head) {
        if (head.length < 8) return null;
        if (head[0] == -1 && head[1] == (byte) 0xd8 && head[2] == -1) return "image/jpeg";
        return Arrays.equals(head, new byte[]{(byte) 0x89, 'P', 'N', 'G', 13, 10, 26, 10}) ? "image/png" : null;
    }

    static Object manager(ClassLoader loader) throws Exception {
        Object service = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("pa2.t"));
        return loader.loadClass("m70.h").getMethod("Rj").invoke(service);
    }

    private static Object sticker(ClassLoader loader, Object row, long type, Object manager) throws Exception {
        String md5;
        if (type == 47) {
            md5 = (String) loader.loadClass(MESSAGE).getMethod("B0").invoke(row);
        } else {
            Object app = NativeReceipt.appMessage(loader, row);
            Class<?> payload = loader.loadClass("oz0.r");
            if (app == null || payload.getField("i").getInt(app) != 8) throw new Missing("unavailable");
            md5 = (String) payload.getField("r").get(app);
        }
        if (md5 == null || !md5.matches("[a-fA-F0-9]{32}")) throw new Missing("unavailable");
        Object emoji = loader.loadClass("db2.h").getMethod("N", String.class).invoke(manager, md5);
        if (emoji != null && !md5.equalsIgnoreCase((String) loader.loadClass(EMOJI).getMethod("getMd5").invoke(emoji)))
            throw new Missing("unavailable");
        return emoji;
    }

    static Source gif(ClassLoader loader, Object row, long type) throws Exception {
        Object manager = manager(loader);
        return gifSource(loader, manager, sticker(loader, row, type, manager));
    }

    static Source gifSource(ClassLoader loader, Object manager, Object emoji) throws Exception {
        if (emoji == null) throw new Missing("pending");
        Class<?> info = loader.loadClass(EMOJI);
        String group = (String) info.getMethod("getGroupId").invoke(emoji);
        if (group != null && !group.isEmpty() && !filename(group)) throw new Missing("unavailable");
        String path = (String) info.getMethod("c1").invoke(emoji);
        if (!under(path, root(loader, "emoji"))) throw new Missing("unavailable");
        long size = length(loader, path);
        if (size <= 0) throw new Missing("pending");
        if (size > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
        // Plain GIFs can be verified and streamed without the renderer's byte array.
        if (size >= 6 && ((int) info.getMethod("a2").invoke(emoji) & 1) == 0) {
            try (BufferedInputStream in = new BufferedInputStream(open(loader, path), 32 * 1024)) {
                in.mark(6);
                byte[] head = new byte[6];
                new DataInputStream(in).readFully(head);
                in.reset();
                if (gifSignature(head)) {
                    MessageDigest md5 = MessageDigest.getInstance("MD5");
                    AnimatedGif.Result gif = AnimatedGif.inspect(new DigestInputStream(in, md5));
                    String expected = (String) info.getMethod("S0").invoke(emoji);
                    if (gif.byteCount != size || !NativeReceipt.hex(md5.digest()).equalsIgnoreCase(expected))
                        throw new Missing("unavailable");
                    InputStream verified = new GifStream(open(loader, path), md5, expected);
                    return new Source("wechat-animation.gif", "image/gif", size, verified);
                }
            }
        }
        // Only WeChat handles its own wrapped emoji representation. This API
        // allocates an array for the local data and may allocate a separate GIF.
        Runtime heap = Runtime.getRuntime();
        if (size > heap.maxMemory() - (heap.totalMemory() - heap.freeMemory()))
            throw new Missing("unavailable");
        byte[] data;
        try {
            data = (byte[]) loader.loadClass("db2.h").getMethod("E", info).invoke(manager, emoji);
        } catch (OutOfMemoryError exhausted) {
            throw new Missing("unavailable");
        } catch (InvocationTargetException failure) {
            if (failure.getCause() instanceof OutOfMemoryError) throw new Missing("unavailable");
            throw failure;
        }
        if (data == null || data.length == 0) throw new Missing("pending");
        AnimatedGif.inspect(new ByteArrayInputStream(data));
        return new Source("wechat-animation.gif", "image/gif", data.length, new ByteArrayInputStream(data));
    }

    private static boolean gifSignature(byte[] head) {
        return head.length == 6 && head[0] == 'G' && head[1] == 'I' && head[2] == 'F'
                && head[3] == '8' && (head[4] == '7' || head[4] == '9') && head[5] == 'a';
    }

    // IncomingMedia.complete reads EOF before it commits the attachment. Confirm
    // the VFS data still matches this emoji even if the cache changed after the scan.
    private static final class GifStream extends DigestInputStream {
        private final String expected;
        private boolean verified;

        GifStream(InputStream in, MessageDigest digest, String expected) {
            super(in, digest);
            this.expected = expected;
        }

        private int verifyAtEnd(int count) throws Missing {
            if (count < 0 && !verified) {
                if (!NativeReceipt.hex(getMessageDigest().digest()).equalsIgnoreCase(expected))
                    throw new Missing("unavailable");
                verified = true;
            }
            return count;
        }

        @Override public int read() throws IOException { return verifyAtEnd(super.read()); }

        @Override public int read(byte[] bytes, int offset, int count) throws IOException {
            return verifyAtEnd(super.read(bytes, offset, count));
        }
    }

    // Never call e.N1: its convenience lookup can rename the attachment.
    static Object attachment(ClassLoader loader, String target, long id, boolean upload) throws Exception {
        Object migration = loader.loadClass("pz0.t").getField("t1").get(null);
        boolean scoped = (boolean) loader.loadClass("pz0.s").getMethod("a", String.class)
                .invoke(migration, "appattach");
        String[] keys = scoped ? new String[]{"msgInfoId", "msgInfoTalker"} : new String[]{"msgInfoId"};
        Object record = loader.loadClass("com.tencent.mm.pluginsdk.model.app.d").getConstructor().newInstance();
        Class<?> fields = loader.loadClass("tm.s");
        fields.getField("field_msgInfoId").setLong(record, id);
        if (scoped) fields.getField("field_msgInfoTalker").set(record, target);
        Object store = loader.loadClass("com.tencent.mm.pluginsdk.model.app.u5").getMethod("Rj").invoke(null);
        boolean found = (boolean) loader.loadClass("el5.n0")
                .getMethod("get", loader.loadClass("el5.f0"), String[].class).invoke(store, record, keys);
        if (!found) return null;
        String talker = (String) fields.getField("field_msgInfoTalker").get(record);
        if (fields.getField("field_msgInfoId").getLong(record) != id
                || fields.getField("field_type").getLong(record) != 6
                || fields.getField("field_isUpload").getBoolean(record) != upload
                || !NativeTarget.media(target, talker, scoped)) throw new Missing("unavailable");
        return record;
    }

    static Source document(IncomingMedia.Verified media, boolean first) throws Exception {
        CurrentStore.Login login = media.login;
        NativeInbox.Header h = media.header;
        Object row = media.row;
        ClassLoader loader = login.loader;
        Object app = NativeReceipt.appMessage(loader, row);
        Class<?> payload = loader.loadClass("oz0.r");
        if (app == null || payload.getField("i").getInt(app) != 6) throw new Missing("unavailable");
        String name = (String) payload.getField("f").get(app);
        long size = payload.getField("m").getLong(app);
        if (size > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
        if (size <= 0 || !filename(name)) throw new Missing("unavailable");
        Object record = attachment(loader, h.chat, h.local, false);
        if (record == null) {
            String id = NativeDownload.mediaId(payload, app);
            if (id != null) {
                Object existing = NativeDownload.byMediaId(loader, id);
                if (existing != null) return returnedFile(login, h, app, existing, id, name, size);
            }
            if (first) NativeDownload.document(media, app, name, size);
            throw new Missing("pending");
        }
        Class<?> fields = loader.loadClass("tm.s");
        if (fields.getField("field_totalLen").getLong(record) != size
                || fields.getField("field_offset").getLong(record) != size) throw new Missing("pending");
        // The UI title is the original name. The path may be disambiguated or opaque.
        String path = (String) fields.getField("field_fileFullPath").get(record);
        if (!documentPath(login, path)) throw new Missing("unavailable");
        if (length(loader, path) != size) throw new Missing("pending");
        return new Source(name, "application/octet-stream", size, open(loader, path));
    }

    // A recipient can forward our own file back. In that case 3240 can keep just
    // the successful upload row and no new appattach row. Never reuse a filename,
    // another chat's file, or the 32-bit fallback identifier as proof of identity.
    private static Source returnedFile(CurrentStore.Login login, NativeInbox.Header h, Object app,
                                       Object upload, String id, String name, long size) throws Exception {
        ClassLoader loader = login.loader;
        Class<?> f = loader.loadClass("tm.s"), payload = loader.loadClass("oz0.r");
        long original = f.getField("field_msgInfoId").getLong(upload);
        if (h.room || !h.chat.equals(h.sender) || original <= 0 || original >= h.local
                || !id.equals(payload.getField("q").get(app))
                || !id.equals(f.getField("field_mediaSvrId").get(upload))
                || !h.chat.equals(f.getField("field_msgInfoTalker").get(upload))
                || !f.getField("field_isUpload").getBoolean(upload)
                || f.getField("field_type").getLong(upload) != 6
                || f.getField("field_status").getLong(upload) != 199
                || f.getField("field_totalLen").getLong(upload) != size
                || f.getField("field_offset").getLong(upload) != size || !login.valid())
            throw new Missing("unavailable");

        Object index = loader.loadClass("pz0.i0").getField("u1").get(null);
        Object row = loader.loadClass("pz0.h0").getMethod("k", String.class, long.class)
                .invoke(index, h.chat, original);
        Class<?> message = loader.loadClass(MESSAGE);
        if (!message.isInstance(row) || !NativeTarget.outgoing(h.chat, original, message.getMethod("N0").invoke(row),
                (long) message.getMethod("getMsgId").invoke(row), (int) message.getMethod("C0").invoke(row))
                || (int) message.getMethod("M0").invoke(row) != 2) throw new Missing("unavailable");
        long server = (long) message.getMethod("G0").invoke(row);
        int type = (int) message.getMethod("getType").invoke(row);
        if (server <= 0 || server == h.server || (type != 0x41000031 && type != 49))
            throw new Missing("unavailable");
        Object sent = NativeReceipt.appMessage(loader, row);
        if (sent == null || payload.getField("i").getInt(sent) != 6
                || !name.equals(payload.getField("f").get(sent))
                || size != payload.getField("m").getLong(sent)) throw new Missing("unavailable");

        // q54.l0.N checks the file's native appmsg.md5, not just a title and size.
        // Require that evidence as well as the scoped upload and its original message.
        String md5 = (String) payload.getField("u").get(app);
        String prior = (String) payload.getField("u").get(sent);
        if (md5 == null || !md5.matches("[a-fA-F0-9]{32}")
                || (prior != null && !prior.isEmpty() && !md5.equalsIgnoreCase(prior)))
            throw new Missing("unavailable");
        String path = (String) f.getField("field_fileFullPath").get(upload);
        IncomingMedia.recheck(login, h, "file");
        if (!documentPath(login, path) || !login.valid() || length(loader, path) != size
                || !md5.equalsIgnoreCase((String) loader.loadClass(VFS).getMethod("p", String.class)
                        .invoke(null, path))) throw new Missing("unavailable");
        IncomingMedia.recheck(login, h, "file");
        return new Source(name, "application/octet-stream", size, open(loader, path));
    }

    static boolean documentPath(CurrentStore.Login login, String path) throws Exception {
        return under(path, root(login.loader, "c2c") + "/opendata")
                || under(path, root(login.loader, "attachment")) || under(path, legacy(login, "attachment"));
    }

    static boolean filename(String name) {
        if (name == null || name.isEmpty() || name.equals(".") || name.equals("..")
                || name.getBytes(StandardCharsets.UTF_8).length > 255
                || Character.isSpaceChar(name.codePointAt(0))
                || Character.isSpaceChar(name.codePointBefore(name.length()))) return false;
        for (int i = 0; i < name.length();) {
            int c = name.codePointAt(i);
            if (c == '/' || c == '\\' || c == ':' || Character.isISOControl(c)
                    || Character.getType(c) == Character.FORMAT || Character.getType(c) == Character.SURROGATE)
                return false;
            i += Character.charCount(c);
        }
        return true;
    }

    static String root(ClassLoader loader, String type) throws Exception {
        return (String) loader.loadClass("com.tencent.mm.vfs.x7").getMethod("b", String.class).invoke(null, type);
    }

    static String legacy(CurrentStore.Login login, String type) throws Exception {
        return (String) login.storage.getClass().getMethod("d").invoke(login.storage) + type;
    }

    static boolean under(String path, String directory) throws IOException {
        if (directory == null || path == null || !directory.startsWith("/") || directory.length() < 4
                || path.indexOf('\0') >= 0 || path.indexOf('\\') >= 0 || path.contains("/../")
                || path.contains("/./") || path.startsWith("//") || path.endsWith("/") || path.indexOf(':') >= 0
                || (path.startsWith("/data/user/") && !path.startsWith("/data/user/999/"))
                || (path.startsWith("/storage/emulated/") && !path.startsWith("/storage/emulated/999/")))
            return false;
        // 3240 appattach stores redundant separators in its logical opendata
        // paths. Fold only separators; never collapse traversal or follow a link.
        String normalized = new File(path).getAbsolutePath();
        String prefix = new File(directory).getAbsolutePath() + "/";
        if (!normalized.startsWith(prefix)) return false;
        if (normalized.startsWith("/data/user/") && !normalized.startsWith("/data/user/999/")) return false;
        if (normalized.startsWith("/storage/emulated/") && !normalized.startsWith("/storage/emulated/999/")) return false;
        return new File(normalized).getCanonicalPath().equals(normalized);
    }

    static long length(ClassLoader loader, String path) throws Exception {
        return (long) loader.loadClass(VFS).getMethod("k", String.class).invoke(null, path);
    }

    static InputStream open(ClassLoader loader, String path) throws Exception {
        InputStream in = (InputStream) loader.loadClass(VFS).getMethod("F", String.class).invoke(null, path);
        if (in == null) throw new Missing("unavailable");
        return in;
    }
}
