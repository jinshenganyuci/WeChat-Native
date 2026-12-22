package cc.nanci.hermes.m1.adapter;

import android.os.Looper;
import android.os.Process;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.Collections;
import org.json.JSONObject;

/** Per-event read lease. The only input to a native lookup is a verified message identity. */
public final class IncomingMedia implements AutoCloseable {
    public static final class Missing extends IOException {
        public final String state;
        Missing(String state) { super(state); this.state = state; }
    }

    private static final String MESSAGE = "com.tencent.mm.storage.i9";
    private final CurrentStore.Login login;
    private final NativeInbox.Header header;
    private final DataInputStream stream;
    private final String kind;
    public final String filename, mime;
    public final long size;

    private IncomingMedia(CurrentStore.Login login, NativeInbox.Header header, String kind, Source source) {
        this.login = login;
        this.header = header;
        this.kind = kind;
        stream = new DataInputStream(source.stream);
        filename = source.filename;
        mime = source.mime;
        size = source.size;
    }

    static final class Source {
        final String filename, mime;
        final long size;
        final InputStream stream;
        Source(String filename, String mime, long size, InputStream stream) {
            this.filename = filename;
            this.mime = mime;
            this.size = size;
            this.stream = stream;
        }
    }

    // 47 can be a static sticker. 49 can be any structured share. Verify the native
    // subtype only after the user, direction, room prefix and mention checks succeeded.
    static String classify(ClassLoader loader, String self, NativeInbox.Header h) throws Exception {
        if (NativeInbox.read(loader, self, h, "candidate") == null) return null;
        try {
            Object row = verifiedRow(loader, h);
            return Media3240.subtype(loader, row, h.type);
        } catch (Exception | LinkageError unavailable) {
            // An unsupported sticker or share must not wedge the inbox watermark.
            return null;
        }
    }

    static Object verifiedRow(ClassLoader loader, NativeInbox.Header h) throws Exception {
        Object row = lookup(loader, h.local, h.server, h.chat, h.sender);
        if ((int) loader.loadClass(MESSAGE).getMethod("getType").invoke(row) != h.type)
            throw new Missing("unavailable");
        return row;
    }

    static boolean matches(String chat, long local, long server, String sender, Object rowChat,
                           long rowLocal, long rowServer, int direction) {
        return local > 0 && server > 0 && local == rowLocal && server == rowServer && direction == 0
                && NativeTarget.person(sender) && (sender.equals(chat) || NativeTarget.room(chat))
                && chat.equals(rowChat);
    }

    private static Object lookup(ClassLoader loader, long local, long server, String chat, String sender)
            throws Exception {
        Object messages = loader.loadClass("pz0.i0").getField("u1").get(null);
        Object row = loader.loadClass("pz0.h0").getMethod("k", String.class, long.class)
                .invoke(messages, chat, local);
        Class<?> m = loader.loadClass(MESSAGE);
        if (!m.isInstance(row) || !matches(chat, local, server, sender, m.getMethod("N0").invoke(row),
                (long) m.getMethod("getMsgId").invoke(row), (long) m.getMethod("G0").invoke(row),
                (int) m.getMethod("C0").invoke(row))) throw new Missing("unavailable");
        return row;
    }

    private static final class Verified {
        final CurrentStore.Login login;
        final NativeInbox.Header header;
        final Object row;

        Verified(CurrentStore.Login login, NativeInbox.Header header, Object row) {
            this.login = login;
            this.header = header;
            this.row = row;
        }
    }

    static long localId(Object value) throws Missing {
        if (!(value instanceof Integer) && !(value instanceof Long)) throw new Missing("unavailable");
        long id = ((Number) value).longValue();
        if (id <= 0) throw new Missing("unavailable");
        return id;
    }

    static long messageId(Object value) throws Missing {
        if (!(value instanceof String id) || !id.matches("[1-9][0-9]{0,18}")) throw new Missing("unavailable");
        try {
            return Long.parseLong(id);
        } catch (NumberFormatException invalid) {
            throw new Missing("unavailable");
        }
    }

    private static Verified verify(ClassLoader loader, String self, JSONObject task, String kind) throws Exception {
        if (Process.myUid() != 99910355 || Looper.myLooper() == Looper.getMainLooper()
                || Thread.currentThread().isInterrupted() || !(task.opt("target") instanceof String chat)
                || !(task.opt("sender_id") instanceof String sender)
                || !(sender.equals(chat) || NativeTarget.room(chat)) || !NativeDirectory.personal(sender, self)) {
            throw new Missing("unavailable");
        }
        long local = localId(task.opt("local_id")), server = messageId(task.opt("message_id"));
        CurrentStore.Login login = new CurrentStore.Login(loader, self);
        if (!login.valid() || !NativeDirectory.friend(loader, self, sender)) throw new Missing("unavailable");
        Object row = lookup(loader, local, server, chat, sender);
        long type = (int) loader.loadClass(MESSAGE).getMethod("getType").invoke(row);
        NativeInbox.Header h = new NativeInbox.Header(local, server, chat, type, sender,
                task.optString("owner_followup", ""));
        if (!h.candidate(self, Collections.singleton(sender)) || NativeInbox.read(loader, self, h, kind) == null
                || !kind.equals(h.kind() == null ? Media3240.subtype(loader, row, type) : h.kind())
                || !login.valid()) throw new Missing("unavailable");
        return new Verified(login, h, row);
    }

    private static boolean first(JSONObject task) {
        // The daemon commits a one-shot claim before delivering the first fetch.
        // Later polls and reconnects only read native state.
        return Boolean.TRUE.equals(task.opt("start_download"));
    }

    public static String transcript(ClassLoader loader, String self, JSONObject task) throws Exception {
        if (!"voice".equals(task.opt("kind"))) throw new Missing("unavailable");
        Verified verified = verify(loader, self, task, "voice");
        String text = NativeTranscription.read(verified.login, verified.header, verified.row, first(task));
        if (text != null) {
            recheck(verified.login, verified.header, "voice");
            verifiedRow(loader, verified.header);
            if (!verified.login.valid()) throw new Missing("unavailable");
        }
        return validateTranscript(text);
    }

    static String validateTranscript(String text) throws Missing {
        if (text == null) return null;
        if (NativeInbox.checkedText(text) == null || text.codePoints().anyMatch(Character::isISOControl))
            throw new Missing("unavailable");
        return text;
    }

    public static IncomingMedia open(ClassLoader loader, String self, JSONObject task, java.io.File cache) throws Exception {
        if (!(task.opt("kind") instanceof String kind) || NativeJob.mediaLimit(kind) == 0)
            throw new Missing("unavailable");
        Verified verified = verify(loader, self, task, kind);
        CurrentStore.Login login = verified.login;
        NativeInbox.Header h = verified.header;
        Object row = verified.row;
        boolean first = first(task);
        Source source = switch (kind) {
            case "image" -> Media3240.image(login, h, row, first, cache);
            case "native_gif" -> Media3240.gif(loader, row, h.type);
            case "file" -> Media3240.document(login, h, row, first);
            case "video" -> NativeVideo.video(login, h, row, first);
            default -> throw new Missing("unavailable");
        };
        try {
            if (source.size > NativeJob.mediaLimit(kind)) throw new Missing("too_large");
            if (source.size <= 0 || !validFormat(kind, source.mime) || !login.valid())
                throw new Missing("unavailable");
        } catch (Exception | LinkageError changed) {
            source.stream.close();
            throw changed;
        }
        return new IncomingMedia(login, h, kind, source);
    }

    static boolean validFormat(String kind, String mime) {
        return switch (kind) {
            case "image" -> "image/png".equals(mime) || "image/jpeg".equals(mime);
            case "native_gif" -> "image/gif".equals(mime);
            case "file" -> "application/octet-stream".equals(mime);
            case "video" -> "video/mp4".equals(mime);
            default -> false;
        };
    }

    static void recheck(CurrentStore.Login login, NativeInbox.Header h, String kind) throws Exception {
        if (Thread.currentThread().isInterrupted() || !login.valid()
                || !NativeDirectory.friend(login.loader, login.user, h.sender)
                || NativeInbox.read(login.loader, login.user, h, kind) == null
                || !login.valid()) throw new Missing("unavailable");
    }

    public void check() throws Exception {
        if (Thread.currentThread().isInterrupted() || !login.valid()) throw new Missing("unavailable");
    }

    public int read(byte[] block, int length) throws Exception {
        stream.readFully(block, 0, length);
        check(); // Reconfirm the same login after potentially blocking native I/O.
        return length;
    }

    public void complete() throws Exception {
        if (stream.read() != -1 || !NativeDirectory.friend(login.loader, login.user, header.sender)
                || NativeInbox.read(login.loader, login.user, header, kind) == null) {
            throw new Missing("unavailable");
        }
        check();
    }

    @Override public void close() {
        try { stream.close(); } catch (IOException ignored) { }
    }
}
