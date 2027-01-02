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
        if (!NativeInbox.appType(type)) return null;
        Object app = NativeReceipt.appMessage(loader, row);
        return app == null ? null : subtype(type, loader.loadClass("oz0.r").getField("i").getInt(app));
    }

    static String subtype(long type, int nativeType) {
        if (!NativeInbox.appType(type)) return null;
        // Desktop and mobile senders can use different app-message flags.
        // Only a native document payload is admissible under unfamiliar flags.
        if (nativeType == 6 && type != NativeInbox.APP_QUOTE && type != 0x100031) return "file";
        if (type != 49) return null;
        return switch (nativeType) {
            case 8 -> "native_gif";
            case 57 -> "quote";
            default -> null;
        };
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

    // Called only by IncomingMedia after checking the sender and the exact
    // message, or a quoted source in the same conversation. Do not read the
    // emoji store at inbox-scan time: the message often precedes the bytes.
    static Source stickerSource(ClassLoader loader, Object row, long type, boolean ignoredDownloadClaim) throws Exception {
        String key;
        if (type == 47) {
            // The image-path column can be empty. Reuse the native parser for
            // this exact row, never the text embedded in a quote.
            key = GalleryGif.resourceKey(loader, row);
        } else if (type == 49 || type == 0x100031) {
            Object app = NativeReceipt.appMessage(loader, row);
            Class<?> payload = loader.loadClass("oz0.r");
            if (app == null || payload.getField("i").getInt(app) != 8) throw new Missing("unavailable");
            key = (String) payload.getField("r").get(app);
        } else {
            throw new Missing("unavailable");
        }
        if (key == null || key.isEmpty()) throw new Missing("pending");
        if (!GalleryGif.validKey(key)) throw new Missing("unavailable");
        Object manager = manager(loader);
        Object emoji = loader.loadClass("db2.h").getMethod("N", String.class).invoke(manager, key);
        if (emoji == null) throw new Missing("pending");
        if (!key.equalsIgnoreCase((String) loader.loadClass(EMOJI).getMethod("getMd5").invoke(emoji)))
            throw new Missing("unavailable");
        return emojiSource(loader, manager, emoji, true);
    }

    // Outgoing gallery verification must continue to require a real GIF.
    static Source gifSource(ClassLoader loader, Object manager, Object emoji) throws Exception {
        return emojiSource(loader, manager, emoji, false);
    }

    private static Source emojiSource(ClassLoader loader, Object manager, Object emoji,
                                      boolean incoming) throws Exception {
        if (emoji == null) throw new Missing("pending");
        Class<?> info = loader.loadClass(EMOJI);
        String group = (String) info.getMethod("getGroupId").invoke(emoji);
        if (group != null && !group.isEmpty() && !filename(group)) throw new Missing("unavailable");
        String path = (String) info.getMethod("c1").invoke(emoji);
        if (path == null || path.isEmpty()) throw new Missing("pending");
        if (!under(path, root(loader, "emoji"))) throw new Missing("unavailable");
        long size = length(loader, path);
        // The one-shot download claim may have been consumed before N(key)
        // returned metadata. E(item) is a native read, not a download request.
        // Allow each authorized poll to read it. On an empty VFS cache the
        // bytes must match this exact sticker key before they leave the phone.
        if (size <= 0 && !incoming) throw new Missing("pending");
        if (size > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
        if (size > 0 && size < 16) throw new Missing("pending");
        if (size >= 16 && ((int) info.getMethod("a2").invoke(emoji) & 1) == 0) {
            try (BufferedInputStream in = new BufferedInputStream(open(loader, path), 32 * 1024)) {
                in.mark(16);
                byte[] head = new byte[16];
                new DataInputStream(in).readFully(head);
                in.reset();
                StickerFormat format = StickerFormat.identify(head, size);
                if (format != null && (incoming || format == StickerFormat.GIF)) {
                    MessageDigest md5 = MessageDigest.getInstance("MD5");
                    DigestInputStream scan = new DigestInputStream(in, md5);
                    long count;
                    if (format == StickerFormat.GIF) {
                        count = inspectGif(scan, incoming);
                    } else {
                        byte[] block = new byte[32 * 1024];
                        count = 0;
                        for (int n; (n = scan.read(block)) != -1; ) {
                            count += n;
                            if (count > size || Thread.currentThread().isInterrupted()) throw new Missing("unavailable");
                        }
                    }
                    String expected = (String) info.getMethod("S0").invoke(emoji);
                    if (incoming && (expected == null || expected.isEmpty()))
                        expected = (String) info.getMethod("getMd5").invoke(emoji);
                    if (count != size || !NativeReceipt.hex(md5.digest()).equalsIgnoreCase(expected))
                        throw new Missing(incoming ? "pending" : "unavailable");
                    InputStream verified = new VerifiedStream(open(loader, path), md5, expected);
                    return new Source(format.filename, format.mime, size, verified);
                }
            } catch (java.io.EOFException incomplete) {
                throw new Missing("pending");
            }
        }
        // WeChat alone renders wrapped resources. Keep the returned original
        // representation, including single-frame stickers and animated WebP.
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
            if (incoming && (size <= 0 || failure.getCause() instanceof java.io.FileNotFoundException))
                throw new Missing("pending");
            throw failure;
        }
        if (data == null || data.length == 0) throw new Missing("pending");
        if (size <= 0) {
            // The renderer may show a placeholder before a pack is ready.
            // Without local resource bytes, require the exact message key.
            String expected = (String) info.getMethod("getMd5").invoke(emoji);
            if (!NativeReceipt.hex(MessageDigest.getInstance("MD5").digest(data)).equalsIgnoreCase(expected))
                throw new Missing("pending");
        }
        StickerFormat format = StickerFormat.identify(data, data.length);
        if (format == null || (!incoming && format != StickerFormat.GIF)) throw new Missing("unavailable");
        if (format == StickerFormat.GIF) inspectGif(new ByteArrayInputStream(data), incoming);
        return new Source(format.filename, format.mime, data.length, new ByteArrayInputStream(data));
    }

    private static long inspectGif(InputStream in, boolean incoming) throws IOException {
        try {
            return AnimatedGif.inspect(in).byteCount;
        } catch (AnimatedGif.Rejected invalid) {
            if (incoming && invalid.failure == AnimatedGif.Failure.TRUNCATED) throw new Missing("pending");
            throw invalid;
        }
    }

    // IncomingMedia.complete reads EOF before it commits the attachment. Confirm
    // the VFS bytes still match this resource if the cache changes during the read.
    private static final class VerifiedStream extends DigestInputStream {
        private final String expected;
        private boolean verified;

        VerifiedStream(InputStream in, MessageDigest digest, String expected) {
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
                if (existing != null) {
                    Class<?> fields = loader.loadClass("tm.s");
                    if (!fields.getField("field_isUpload").getBoolean(existing))
                        return reusedDownload(media, app, existing, id, name, size);
                    return returnedFile(login, h, app, existing, id, name, size);
                }
            }
            if (first) NativeDownload.document(media, app, name, size);
            throw new Missing("pending");
        }
        Class<?> fields = loader.loadClass("tm.s");
        if (fields.getField("field_totalLen").getLong(record) != size
                || fields.getField("field_offset").getLong(record) != size) {
            // Allocation is not evidence that the native download has started.
            // Leave active, failed or paused transfers entirely to WeChat.
            if (first && NativeDownload.freshFor(fields, h, record, NativeDownload.mediaId(payload, app), size))
                NativeDownload.document(media, app, name, size);
            throw new Missing("pending");
        }
        // The UI title is the original name. The path may be disambiguated or opaque.
        String path = (String) fields.getField("field_fileFullPath").get(record);
        if (!documentPath(login, path)) throw new Missing("unavailable");
        if (length(loader, path) != size) throw new Missing("pending");
        return new Source(name, "application/octet-stream", size, open(loader, path));
    }

    // 3240 may retain ONE completed download for several occurrences of
    // a native resource. Its msgInfoId can precede a resend or follow the
    // original being quoted. The active grant still belongs to THIS receipt.
    // Only the real native id, bound chat and a verified payload can bridge
    // that gap. Neither a title nor the 32-bit fallback establishes identity.
    private static Source reusedDownload(IncomingMedia.Verified media, Object app, Object record,
                                         String id, String name, long size) throws Exception {
        ClassLoader loader = media.login.loader;
        NativeInbox.Header h = media.header;
        Class<?> f = loader.loadClass("tm.s"), payload = loader.loadClass("oz0.r");
        String expected = (String) payload.getField("u").get(app);
        if (!id.equals(payload.getField("q").get(app))
                || !id.equals(f.getField("field_mediaSvrId").get(record))
                || !h.chat.equals(f.getField("field_msgInfoTalker").get(record))
                || f.getField("field_msgInfoId").getLong(record) <= 0
                || f.getField("field_type").getLong(record) != 6
                || f.getField("field_isUpload").getBoolean(record)
                || f.getField("field_totalLen").getLong(record) != size
                || !GalleryGif.validKey(expected)) throw new Missing("unavailable");
        long status = f.getField("field_status").getLong(record);
        long offset = f.getField("field_offset").getLong(record);
        if (status == 101 && offset >= 0 && offset <= size) throw new Missing("pending");
        if (status != 199 || offset != size) throw new Missing("unavailable");
        String path = (String) f.getField("field_fileFullPath").get(record);
        media.recheck();
        if (!documentPath(media.login, path) || length(loader, path) != size || !media.login.valid())
            throw new Missing("unavailable");
        // The daemon only publishes after complete() has checked the exact
        // stream at EOF and revalidated the original (and outer quote).
        MessageDigest digest = MessageDigest.getInstance("MD5");
        return new Source(name, "application/octet-stream", size,
                new VerifiedStream(open(loader, path), digest, expected));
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
