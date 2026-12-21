package cc.nanci.hermes.m1.adapter;

import android.os.Looper;

import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Field;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;

/** 3240 only. Recheck the exact local row bound by this action's native callback. */
final class NativeReceipt {
    private static final String UNKNOWN = "unknown";
    private static final int APP_FILE = 0x41000031;
    private static final int APP_EMOJI = 0x100031;

    private NativeReceipt() {}

    static String query(NativeJob job, long localId) throws Exception {
        if (localId <= 0 || Looper.myLooper() == Looper.getMainLooper()) return UNKNOWN;
        job.check();
        String result;
        try {
            result = inspect(job, localId);
        } catch (ReflectiveOperationException | IOException | GeneralSecurityException
                 | RuntimeException | LinkageError unavailable) {
            // Unavailable stores, type drift and partial reads never authorize another send.
            return UNKNOWN;
        }
        job.check(); // The account or permit can change during the read.
        return result;
    }

    private static String inspect(NativeJob job, long id) throws Exception {
        ClassLoader loader = job.loader;
        Class<?> message = loader.loadClass("com.tencent.mm.storage.i9");
        Object row = outgoingRow(job, id, message);
        if (row == null) return UNKNOWN;
        int status = (int) message.getMethod("M0").invoke(row);
        long serverId = (long) message.getMethod("G0").invoke(row);
        boolean sent = status == 2 && serverId > 0;
        if (!sent && !(status == 5 && serverId == 0)) return UNKNOWN;
        int type = (int) message.getMethod("getType").invoke(row);
        // For a read-only probe, the exact recorded local ID can outlive the
        // in-memory route. A document still needs its own attachment proof.
        String rowKind = type == APP_FILE ? "file" : job.kind;
        if (!job.acceptsReceiptKind(rowKind)) return UNKNOWN;
        boolean matches = switch (rowKind) {
            case "text" -> textMatches(job.text, type, message, row);
            case "mention" -> textMatches(job.text, type, message, row) && mentionMatches(job, row);
            case "image" -> type == 3 && imageMatches(job, id, serverId, sent);
            case "native_gif" -> gifMatches(job, type, row);
            case "file" -> type == APP_FILE && fileMatches(job, id, appMessage(loader, row), sent);
            case "video" -> type == 43 && NativeVideo.matches(job, id, serverId, sent);
            case "quote" -> (type == NativeInbox.APP_QUOTE || type == 49) && NativeQuote.matches(job, row);
            default -> false;
        };
        if (!matches) return UNKNOWN;
        return sent ? "sent" : "failed";
    }

    private static Object outgoingRow(NativeJob job, long id, Class<?> message) throws Exception {
        ClassLoader loader = job.loader;
        Object lookup = loader.loadClass("pz0.i0").getField("u1").get(null);
        Object row = loader.loadClass("pz0.h0").getMethod("k", String.class, long.class)
                .invoke(lookup, job.target, id);
        if (row == null || !NativeTarget.outgoing(job.target, id, message.getMethod("N0").invoke(row),
                (long) message.getMethod("getMsgId").invoke(row),
                (int) message.getMethod("C0").invoke(row))) return null;
        return row;
    }

    static boolean preparedMentionMatches(NativeJob job, long id) throws Exception {
        job.check();
        Class<?> message = job.loader.loadClass("com.tencent.mm.storage.i9");
        Object row = outgoingRow(job, id, message);
        return row != null && textMatches(job.text, (int) message.getMethod("getType").invoke(row), message, row)
                && mentionMatches(job, row);
    }

    private static boolean textMatches(String text, int type, Class<?> message, Object row) throws Exception {
        return type == 1 && text != null && !text.isEmpty() && text.equals(message.getMethod("K1").invoke(row));
    }

    private static boolean mentionMatches(NativeJob job, Object row) throws Exception {
        Field source = job.loader.loadClass("tm.d8").getDeclaredField("G");
        source.setAccessible(true);
        return NativeMention.matchesSource(source.get(row), job.memberId);
    }

    private static boolean imageMatches(NativeJob job, long id, long serverId, boolean sent)
            throws Exception {
        ClassLoader loader = job.loader;
        // H3 uses the local ID directly. G3 can fall back to a server-ID query.
        Object store = loader.loadClass("y71.a1").getMethod("Yj").invoke(null);
        Object image = loader.loadClass("y71.k0").getMethod("H3", String.class, long.class)
                .invoke(store, job.target, id);
        Class<?> info = loader.loadClass("y71.a0");
        if (image == null || info.getField("o").getLong(image) != id) return false;
        String talker = (String) info.getField("m").get(image);
        if (!NativeTarget.media(job.target, talker, false)) return false;
        int state = info.getField("p").getInt(image);
        if (!sent) return state == -1;
        // WeChat may recompress an image. Check its own upload length and server identity.
        return state >= 0 && info.getField("b").getLong(image) == serverId
                && info.getField("d").getInt(image) > 0 && (boolean) info.getMethod("l").invoke(image);
    }

    static Object appMessage(ClassLoader loader, Object row) throws ReflectiveOperationException {
        String xml = (String) loader.loadClass("com.tencent.mm.storage.i9").getMethod("O1").invoke(row);
        if (xml == null || xml.isEmpty() || xml.length() > 512 * 1024) return null;
        return loader.loadClass("oz0.r").getMethod("v", String.class).invoke(null, xml);
    }

    private static boolean gifMatches(NativeJob job, int type, Object row) throws Exception {
        if (job.file == null) return false;
        String emojiId;
        if (type == GalleryGif.TYPE) {
            emojiId = GalleryGif.resourceKey(job.loader, row);
        } else if (type == APP_EMOJI && job.receiptOnly()) {
            // Read-only reconciliation of rows bound by 0.8.2 before the upgrade.
            Object app = appMessage(job.loader, row);
            Class<?> payload = job.loader.loadClass("oz0.r");
            if (app == null || payload.getField("i").getInt(app) != 8) return false;
            emojiId = (String) payload.getField("r").get(app);
        } else return false;
        long size = job.file.length();
        if (emojiId == null || emojiId.length() != 32 || size <= 0 || size > NativeJob.MAX_MEDIA_BYTES)
            return false;
        try (InputStream in = new FileInputStream(job.file)) {
            return digestMatches(job, in, size, emojiId);
        }
    }

    private static boolean fileMatches(NativeJob job, long id, Object app, boolean sent) throws Exception {
        if (app == null) return false;
        ClassLoader loader = job.loader;
        Class<?> payload = loader.loadClass("oz0.r");
        String filename = (String) payload.getField("f").get(app);
        if (payload.getField("i").getInt(app) != 6 || !Media3240.filename(filename)
                || (!job.filename.isEmpty() && !job.filename.equals(filename))) return false;

        Object attachment = Media3240.attachment(loader, job.target, id, true);
        if (attachment == null) return false;
        Class<?> fields = loader.loadClass("tm.s");
        long state = fields.getField("field_status").getLong(attachment);
        if (!sent) return state == 198;
        long size = fields.getField("field_totalLen").getLong(attachment);
        if (state != 199 || size <= 0 || size > NativeJob.MAX_MEDIA_BYTES
                || (job.file != null && job.file.length() != size)
                || fields.getField("field_offset").getLong(attachment) != size
                || payload.getField("m").getLong(app) != size) return false;
        String path = (String) fields.getField("field_fileFullPath").get(attachment);
        if (path == null || path.isEmpty()) return false;
        job.check();
        try (InputStream in = (InputStream) loader.loadClass("com.tencent.mm.vfs.d7")
                .getMethod("F", String.class).invoke(null, path)) {
            return in != null && digestMatches(job, in, size, null);
        }
    }

    static boolean digestMatches(NativeJob job, InputStream in, long size, String emojiId)
            throws IOException, GeneralSecurityException {
        MessageDigest sha = MessageDigest.getInstance("SHA-256");
        MessageDigest md5 = emojiId == null ? null : MessageDigest.getInstance("MD5");
        byte[] buffer = new byte[32 * 1024];
        long read = 0;
        for (int n; (n = in.read(buffer)) != -1;) {
            read += n;
            if (n == 0 || read > size || Thread.currentThread().isInterrupted()) return false;
            sha.update(buffer, 0, n);
            if (md5 != null) md5.update(buffer, 0, n);
        }
        return read == size && hex(sha.digest()).equals(job.sha256)
                && (md5 == null || hex(md5.digest()).equalsIgnoreCase(emojiId));
    }

    static String hex(byte[] bytes) {
        StringBuilder result = new StringBuilder(2 * bytes.length);
        for (byte b : bytes) result.append(Character.forDigit((b >>> 4) & 15, 16))
                .append(Character.forDigit(b & 15, 16));
        return result.toString();
    }
}
