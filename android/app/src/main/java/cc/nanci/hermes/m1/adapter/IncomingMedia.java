package cc.nanci.hermes.m1.adapter;

import android.os.Looper;
import android.os.Process;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.util.Collections;
import java.util.Set;
import org.json.JSONObject;

/** Per-event read lease. The only input to a native lookup is a verified message identity. */
public final class IncomingMedia implements AutoCloseable {
    public static final class Missing extends IOException {
        public final String state;
        Missing(String state) { super(state); this.state = state; }
    }

    private static final String MESSAGE = "com.tencent.mm.storage.i9";
    private final Verified verified;
    private final DataInputStream stream;
    public final String filename, mime;
    public final long size;

    private IncomingMedia(Verified verified, Source source) {
        this.verified = verified;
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

    record Classification(String kind, boolean incomplete) {}

    // 49 can be any structured share. Verify the native subtype only after
    // the user, direction, room prefix and mention checks succeeded.
    static Classification classify(ClassLoader loader, String self, NativeInbox.Header h) throws Exception {
        if (NativeInbox.read(loader, self, h, "candidate") == null)
            return new Classification(null, !h.room);
        String fallback = h.kind();
        try {
            Object row = verifiedRow(loader, h);
            return classifyApp(h, loader.loadClass("oz0.r"), NativeReceipt.appMessage(loader, row));
        } catch (Exception | LinkageError unavailable) {
            return new Classification(fallback, true);
        }
    }

    static Classification classifyApp(NativeInbox.Header h, Class<?> payload, Object app) {
        String fallback = h.kind();
        try {
            if (app == null) return new Classification(fallback, true);
            int nativeType = payload.getField("i").getInt(app);
            String kind = Media3240.subtype(h.type, nativeType);
            if (!"file".equals(kind))
                return new Classification(kind, nativeType == 0 || "file".equals(fallback));
            fallback = kind;
            boolean pending = payload.getField("m").getLong(app) <= 0
                    || !Media3240.filename((String) payload.getField("f").get(app))
                    || NativeDownload.mediaId(payload, app) == null;
            return new Classification(kind, pending);
        } catch (Exception | LinkageError unavailable) {
            return new Classification(fallback, true);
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

    static final class Verified {
        final CurrentStore.Login login;
        final NativeInbox.Header header;
        final Object row;
        private final NativeInbox.Header quote;
        private final String kind;

        private Verified(CurrentStore.Login login, NativeInbox.Header header, Object row,
                         NativeInbox.Header quote, String kind) {
            this.login = login;
            this.header = header;
            this.row = row;
            this.quote = quote;
            this.kind = kind;
        }

        void recheck() throws Exception {
            if (quote == null) {
                IncomingMedia.recheck(login, header, kind);
                return;
            }
            if (Thread.currentThread().isInterrupted() || !login.valid()
                    || !senderAllowed(login.loader, login.user, quote)) {
                throw new Missing("unavailable");
            }
            NativeInbox.Header current = NativeQuote.quotedMedia(login.loader, login.user, quote,
                    header.server, kind);
            if (!sameSource(header, current) || !login.valid()) throw new Missing("unavailable");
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

    static long quotedMessageId(boolean present, Object value, String chat, long server,
                                String kind) throws Missing {
        if (!present) return 0;
        long expected = messageId(value);
        if (!(NativeTarget.room(chat) || NativeTarget.person(chat))
                || expected == server || NativeJob.mediaLimit(kind) == 0)
            throw new Missing("unavailable");
        return expected;
    }

    static boolean sameSource(NativeInbox.Header previous, NativeInbox.Header current) {
        return current != null && previous.local == current.local && previous.server == current.server
                && previous.type == current.type && previous.created == current.created
                && previous.chat.equals(current.chat) && previous.sender.equals(current.sender);
    }

    // A fetch is bound to one event in the daemon. The negotiated grant only
    // applies to that exact outer row, never to a source named by a quote card.
    static Set<String> fetchRooms(Object grant, String chat) throws Missing {
        if (grant == null || Boolean.FALSE.equals(grant)) return Collections.emptySet();
        if (!Boolean.TRUE.equals(grant) || !NativeTarget.room(chat)) throw new Missing("unavailable");
        return Collections.singleton(chat);
    }

    static boolean senderAllowed(ClassLoader loader, String self, NativeInbox.Header h) throws Exception {
        return h.roomGrant ? NativeDirectory.personal(h.sender, self)
                : NativeDirectory.friend(loader, self, h.sender);
    }

    private static Verified verify(ClassLoader loader, String self, JSONObject task, String kind) throws Exception {
        if (Process.myUid() != 99910355 || Looper.myLooper() == Looper.getMainLooper()
                || Thread.currentThread().isInterrupted() || !(task.opt("target") instanceof String chat)
                || !(task.opt("sender_id") instanceof String sender)
                || !(sender.equals(chat) || NativeTarget.room(chat)) || !NativeDirectory.personal(sender, self)) {
            throw new Missing("unavailable");
        }
        long local = localId(task.opt("local_id")), server = messageId(task.opt("message_id"));
        long quotedServer = quotedMessageId(task.has("quoted_message_id"), task.opt("quoted_message_id"),
                chat, server, kind);
        Set<String> rooms = fetchRooms(task.opt("room_grant"), chat);
        CurrentStore.Login login = new CurrentStore.Login(loader, self);
        if (!login.valid() || (rooms.isEmpty() && !NativeDirectory.friend(loader, self, sender)))
            throw new Missing("unavailable");
        Object row = lookup(loader, local, server, chat, sender);
        long type = (int) loader.loadClass(MESSAGE).getMethod("getType").invoke(row);
        NativeInbox.Header h = new NativeInbox.Header(local, server, chat, type, sender, 0, null, rooms);
        if (quotedServer != 0) {
            if (type != NativeInbox.APP_QUOTE && type != 49) throw new Missing("unavailable");
            NativeInbox.Header source = NativeQuote.quotedMedia(loader, self, h, quotedServer, kind);
            if (source == null || !login.valid()) throw new Missing("unavailable");
            Object original = verifiedRow(loader, source);
            if (!login.valid()) throw new Missing("unavailable");
            return new Verified(login, source, original, h, kind);
        }
        if (!h.candidate(self, Collections.singleton(sender)) || NativeInbox.read(loader, self, h, kind) == null
                || !kind.equals(h.kind() == null ? Media3240.subtype(loader, row, type) : h.kind())
                || !login.valid()) throw new Missing("unavailable");
        return new Verified(login, h, row, null, kind);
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
            verified.recheck();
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
        boolean first = first(task);
        Source source = switch (kind) {
            case "image" -> Media3240.image(verified, first, cache);
            case "native_gif" -> Media3240.stickerSource(loader, verified.row, verified.header.type, first);
            case "file" -> Media3240.document(verified, first);
            case "video" -> NativeVideo.video(verified, first);
            default -> throw new Missing("unavailable");
        };
        try {
            if (source.size > NativeJob.mediaLimit(kind)) throw new Missing("too_large");
            if (source.size <= 0 || !validFormat(kind, source.mime) || !login.valid())
                throw new Missing("unavailable");
            if (verified.quote != null) verified.recheck();
        } catch (Exception | LinkageError changed) {
            source.stream.close();
            throw changed;
        }
        return new IncomingMedia(verified, source);
    }

    static boolean validFormat(String kind, String mime) {
        return switch (kind) {
            case "image" -> "image/png".equals(mime) || "image/jpeg".equals(mime);
            case "native_gif" -> StickerFormat.supports(mime);
            case "file" -> "application/octet-stream".equals(mime);
            case "video" -> "video/mp4".equals(mime);
            default -> false;
        };
    }

    static void recheck(CurrentStore.Login login, NativeInbox.Header h, String kind) throws Exception {
        if (Thread.currentThread().isInterrupted() || !login.valid()
                || !senderAllowed(login.loader, login.user, h)
                || NativeInbox.read(login.loader, login.user, h, kind) == null
                || !login.valid()) throw new Missing("unavailable");
    }

    public void check() throws Exception {
        if (Thread.currentThread().isInterrupted() || !verified.login.valid()) throw new Missing("unavailable");
    }

    public int read(byte[] block, int length) throws Exception {
        stream.readFully(block, 0, length);
        check(); // Reconfirm the same login after potentially blocking native I/O.
        return length;
    }

    public void complete() throws Exception {
        if (stream.read() != -1) throw new Missing("unavailable");
        verified.recheck();
        check();
    }

    @Override public void close() {
        try { stream.close(); } catch (IOException ignored) { }
    }
}
