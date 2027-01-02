package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.mention.InboundGroupMention;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.IntFunction;
import org.json.JSONArray;
import org.json.JSONObject;

/** Read-only 3240 inbox. The daemon commits the checkpoint only after it commits the events. */
public final class NativeInbox {
    private static final int MAX_ITEMS = 16;
    private static final int MAX_BYTES = 128 * 1024;
    static final int APP_QUOTE = 0x31000031;
    static final String HIGH_WATER = "SELECT COALESCE(MAX(msgId),0) FROM message";
    // Read at most the native sender prefix for room rows. Never treat a sender
    // in private message text, or a second line in a room message, as identity.
    private static final String HEADER_COLUMNS = "SELECT msgId,COALESCE(msgSvrId,0),talker,"
            + "CASE WHEN isSend=0 THEN COALESCE(type,0) ELSE 0 END,"
            + "CASE WHEN isSend=0 AND type IN (34,43,62) AND substr(talker,-9)='@chatroom' "
            + "AND instr(substr(content,1,129),':') BETWEEN 2 AND 129 "
            + "THEN substr(content,1,instr(substr(content,1,129),':')-1) "
            + "WHEN isSend=0 AND substr(talker,-9)='@chatroom' "
            + "AND instr(substr(content,1,130),':'||char(10)) BETWEEN 2 AND 129 "
            + "THEN substr(content,1,instr(substr(content,1,130),':'||char(10))-1) END,createTime ";
    static final String HEADERS = HEADER_COLUMNS + "FROM message WHERE msgId>? ORDER BY msgId ASC LIMIT 32";
    private static final String INCOMING = "FROM message WHERE msgId=? AND msgSvrId=? "
            + "AND talker COLLATE BINARY=? AND type=? AND isSend=0";
    // Do not select the text of a group chat until the current message's own
    // native metadata confirms the bot is addressed. BODY rechecks the same row.
    static final String ROOM_SOURCE = "SELECT lvbuffer " + INCOMING + " AND length(lvbuffer)<=1048576";
    // Recheck the exact row before taking any payload. Polling never returns
    // file paths, raw media XML or attachment bytes. Bound even a malformed cell.
    static final String BODY = "SELECT CASE WHEN type=1 AND length(CAST(content AS BLOB))<=32520 "
            + "THEN content WHEN type IN (34,43,62) AND substr(talker,-9)='@chatroom' "
            + "THEN substr(content,1,140) END,CASE WHEN substr(talker,-9)='@chatroom' "
            + "AND length(lvbuffer)<=1048576 THEN lvbuffer END,COALESCE(length(lvbuffer),0),createTime "
            + INCOMING + " AND (?='' OR substr(content,1,length(?))=? COLLATE BINARY)";
    // Exact lookup for the row referenced by a native quote. The sender prefix
    // is derived from SQLite content, never from the untrusted quote card.
    static final String QUOTED = HEADER_COLUMNS + INCOMING;

    private NativeInbox() {}

    static boolean appType(long type) {
        return type > 0 && type <= Integer.MAX_VALUE && (type & 0xffff) == 49;
    }

    // The message table can lead the indexed native message or its file metadata.
    // Re-read an unsettled page on the next poll, without blocking the worker or
    // advancing the cursor past the row. One retry per page, even if many shared
    // links are malformed. No payloads or approvals survive between scans.
    static final class PageRetry {
        private long through;
        private String account;

        synchronized boolean defer(String self, long local, long last) {
            if (self.equals(account) && local <= through) return false;
            account = self;
            through = last;
            return true;
        }
    }

    private static final PageRetry FILE_RETRY = new PageRetry();

    // The two namespaces stay disjoint. In particular, never turn a room
    // membership into a private sender grant or coerce JSON numbers to IDs.
    public static Set<String> grants(int count, IntFunction<Object> value, boolean room) throws IOException {
        if (count < 0 || count > 500) throw new IOException("inbox_grants");
        Set<String> ids = new HashSet<>();
        for (int i = 0; i < count; ++i) {
            if (!(value.apply(i) instanceof String id)
                    || !(room ? NativeTarget.room(id) : NativeTarget.person(id)) || !ids.add(id))
                throw new IOException("inbox_grants");
        }
        return Collections.unmodifiableSet(ids);
    }

    /** -1 means establish a baseline. 0 is a valid checkpoint for an initially empty inbox. */
    public static JSONObject poll(ClassLoader loader, String self, Set<String> people, long after)
            throws Exception {
        return poll(loader, self, people, after, false, false);
    }

    public static JSONObject poll(ClassLoader loader, String self, Set<String> people, long after,
                                  boolean phase2, boolean voiceText) throws Exception {
        return poll(loader, self, people, after, phase2, voiceText, null);
    }

    public static JSONObject poll(ClassLoader loader, String self, Set<String> people, long after,
                                  boolean phase2, boolean voiceText, String ownerId) throws Exception {
        return poll(loader, self, people, Collections.emptySet(), after, phase2, voiceText, ownerId);
    }

    public static JSONObject poll(ClassLoader loader, String self, Set<String> people, Set<String> rooms,
                                  long after, boolean phase2, boolean voiceText, String ownerId) throws Exception {
        if (after < -1 || !NativeTarget.person(self) || people == null || people.size() > 500
                || rooms == null || rooms.size() > 500)
            throw new IOException("inbox_arguments");
        JSONArray items = new JSONArray();
        long checkpoint = after;
        if (baselineOnly(after, people, rooms)) {
            long high = CurrentStore.read(loader, self, HIGH_WATER, new String[0], rows -> {
                if (!rows.next()) throw new IOException("inbox_watermark");
                return rows.number(0);
            });
            checkpoint = baseline(after, high);
        } else {
            String owner = verifiedOwner(self, people, ownerId);
            List<Header> headers = CurrentStore.read(loader, self, HEADERS,
                    new String[]{Long.toString(after)}, rows -> {
                        List<Header> batch = new ArrayList<>();
                        while (rows.next()) {
                            batch.add(new Header(rows.number(0), rows.number(1), rows.text(2),
                                    rows.number(3), rows.text(4), rows.number(5), owner, rooms));
                        }
                        return batch;
                    });
            Map<String, Boolean> friends = new HashMap<>();
            int used = 0;
            Header only = null;
            for (Header h : headers) {
                if (h.local <= checkpoint) throw new IOException("inbox_order");
                // A private incoming file may not have a server id yet. Never
                // synthesize one or request a body from an unaddressed room.
                boolean retry = h.waitingForServer(self, people);
                JSONObject event = null;
                if (h.admitted(loader, self, people, friends)) {
                    String kind = h.kind();
                    if (kind == null || "file".equals(kind)) {
                        IncomingMedia.Classification candidate = IncomingMedia.classify(loader, self, h);
                        retry = candidate.incomplete();
                        kind = candidate.kind();
                    }
                    event = supported(kind, phase2, voiceText) ? read(loader, self, h, kind) : null;
                    if (event != null && "quote".equals(kind)) event = quote(loader, self, h, event);
                }
                if (retry && FILE_RETRY.defer(self, h.local, headers.get(headers.size() - 1).local)) {
                    // A PC upload may be preceded in local-id order by its
                    // caption. Keep just this single-sender text batch together.
                    if (only != null && only.chat.equals(h.chat) && only.sender.equals(h.sender)) {
                        items = new JSONArray();
                        checkpoint = after;
                    }
                    break;
                }
                if (event != null) {
                    int length = event.toString().getBytes(StandardCharsets.UTF_8).length + 1;
                    if (length > MAX_BYTES) throw new IOException("inbox_size");
                    if (used + length > MAX_BYTES) break; // Retry this row in the next batch.
                    used += length;
                    only = h.type == 1 && (items.length() == 0 || (only != null && only.chat.equals(h.chat)
                            && only.sender.equals(h.sender))) ? h : null;
                    items.put(event);
                }
                checkpoint = h.local;
                if (items.length() == MAX_ITEMS) break;
            }
        }
        if (!self.equals(NativeAccount.current(loader))) throw new IOException("store_changed");
        return new JSONObject().put("after", checkpoint).put("items", items);
    }

    static boolean supported(String kind, boolean phase2, boolean voiceText) {
        return "voice".equals(kind) ? phase2 && voiceText : NativeJob.supported(kind, phase2);
    }

    static boolean baselineOnly(long after, Set<String> people) {
        return baselineOnly(after, people, Collections.emptySet());
    }

    static boolean baselineOnly(long after, Set<String> people, Set<String> rooms) {
        return after == -1 || (people.isEmpty() && rooms.isEmpty());
    }

    static long baseline(long after, long high) {
        // Deleting a previous high row must not reopen earlier history.
        return Math.max(Math.max(0L, after), high);
    }

    // The authenticated daemon supplies a pinned identity for this scan.
    // It can qualify an owner quote, never the next unaddressed message.
    static String verifiedOwner(String self, Set<String> people, String ownerId) {
        return NativeDirectory.personal(ownerId, self) && people.contains(ownerId) ? ownerId : null;
    }

    // A quote candidate has passed the sender check. Only the referenced
    // native row can establish the owner exception to the mention rule.
    private static JSONObject quote(ClassLoader loader, String self, Header h, JSONObject event) throws Exception {
        CurrentStore.Login login = new CurrentStore.Login(loader, self);
        if (!login.valid()) throw new IOException("store_changed");
        JSONObject result;
        try {
            result = NativeQuote.inbound(loader, self, h, IncomingMedia.verifiedRow(loader, h), event);
        } catch (ReflectiveOperationException | RuntimeException | IncomingMedia.Missing | LinkageError missing) {
            return null;
        }
        if (!login.valid()) throw new IOException("store_changed");
        return result;
    }

    static String checkedText(String text) {
        if (text == null || text.codePointCount(0, text.length()) > 8000) return null;
        boolean visible = false;
        for (int i = 0; i < text.length();) {
            int c = text.codePointAt(i);
            if (c == 0 || (c >= 0xd800 && c <= 0xdfff)) return null;
            if (!Character.isWhitespace(c) && !Character.isSpaceChar(c) && c != 0x85) visible = true;
            i += Character.charCount(c);
        }
        return visible ? text : null;
    }

    static JSONObject read(ClassLoader loader, String self, Header h, String kind) throws Exception {
        if (h.room && (h.type == 1 || h.mediaPrefix())) {
            boolean addressed = CurrentStore.read(loader, self, ROOM_SOURCE,
                    new String[]{Long.toString(h.local), Long.toString(h.server), h.chat, Long.toString(h.type)},
                    rows -> rows.next() && h.recipients(self, rows.blob(0)) != null && !rows.next());
            if (!addressed) return null;
        }
        String prefix = h.prefix();
        return CurrentStore.read(loader, self, BODY,
                new String[]{Long.toString(h.local), Long.toString(h.server), h.chat,
                        Long.toString(h.type), prefix, prefix, prefix}, rows -> {
                    if (!rows.next() || (h.created > 0 && rows.number(3) != h.created)
                            || (h.room && rows.number(2) > 1048576)) return null;
                    Set<String> recipients = h.recipients(self, h.room ? rows.blob(1) : null, kind);
                    if (recipients == null) return null;
                    String text = h.body(rows.text(0));
                    if (text == null || rows.next()) return null;
                    JSONObject conversation = new JSONObject().put("type", h.room ? "room" : "contact")
                            .put("id", h.chat);
                    boolean mentioned = h.room && !recipients.isEmpty();
                    return new JSONObject().put("local_id", h.local)
                            .put("message_id", Long.toString(h.server))
                            .put("conversation", conversation).put("direction", "incoming")
                            .put("sender_id", h.sender).put("kind", kind).put("text", text)
                            .put("native_mentions", new JSONArray(recipients))
                            .put("mentions_verified", mentioned).put("mentions_self", mentioned)
                            .put("mentions_all", false);
                });
    }

    /** The exact incoming row, never the quote card, supplies the room prefix
     * or (for a DM) the sole other participant. */
    static Header quotedSource(ClassLoader loader, String self, String chat, long local, long server,
                               long type) throws Exception {
        if (!(NativeTarget.room(chat) || NativeDirectory.personal(chat, self))
                || local <= 0 || server <= 0 || type <= 0) return null;
        return CurrentStore.read(loader, self, QUOTED,
                new String[]{Long.toString(local), Long.toString(server), chat, Long.toString(type)},
                rows -> quotedHeader(rows, self, chat, local, server, type));
    }

    static Header quotedHeader(CurrentStore.Rows rows, String self, String chat, long local, long server,
                               long type) throws Exception {
        if (!rows.next() || rows.number(0) != local || rows.number(1) != server
                || !chat.equals(rows.text(2)) || rows.number(3) != type) return null;
        String sender = NativeTarget.room(chat) ? rows.text(4) : chat;
        if (!NativeDirectory.personal(sender, self)) return null;
        Header source = new Header(local, server, chat, type, sender, rows.number(5), null);
        return rows.next() ? null : source;
    }

    static final class Header {
        final long local, server, type;
        final String chat, sender;
        final boolean room;
        final long created;
        final boolean owner, roomGrant;

        Header(long local, long server, String chat, long incomingType, String prefix) {
            this(local, server, chat, incomingType, prefix, 0, null);
        }

        Header(long local, long server, String chat, long incomingType, String prefix, long created,
               String ownerId) {
            this(local, server, chat, incomingType, prefix, created, ownerId, Collections.emptySet());
        }

        Header(long local, long server, String chat, long incomingType, String prefix, long created,
               String ownerId, Set<String> rooms) {
            this.local = local;
            this.server = server;
            this.chat = chat;
            this.type = incomingType;
            room = NativeTarget.room(chat);
            sender = room ? prefix : chat;
            this.created = created;
            owner = room && ownerId != null && ownerId.equals(sender);
            roomGrant = room && rooms.contains(chat);
        }

        boolean allowed(String self, Set<String> people) {
            return kind() != null && candidate(self, people);
        }

        boolean candidate(String self, Set<String> people) {
            return local > 0 && server > 0 && (kind() != null || appType(type))
                    && NativeDirectory.personal(sender, self) && (roomGrant || people.contains(sender));
        }

        boolean waitingForServer(String self, Set<String> people) {
            return local > 0 && server == 0 && !room
                    && (type == 49 || "file".equals(kind()) || "native_gif".equals(kind()))
                    && NativeDirectory.personal(sender, self) && people.contains(sender);
        }

        // The native incoming row identifies this sender in this room. Do not
        // look up or cache friendship for a room grant, even for the owner.
        // read() still verifies the exact row, prefix and current native @.
        boolean admitted(ClassLoader loader, String self, Set<String> people, Map<String, Boolean> friends)
                throws Exception {
            if (!candidate(self, people)) return false;
            if (roomGrant) return true;
            if (!friends.containsKey(sender)) friends.put(sender, NativeDirectory.friend(loader, self, sender));
            return Boolean.TRUE.equals(friends.get(sender));
        }

        String kind() {
            if (type == 1) return "text";
            if (type == 3) return "image";
            if (type == 34) return "voice";
            if (type == 43 || type == 62) return "video";
            if (type == APP_QUOTE) return "quote";
            // native_gif is the sticker wire kind. A 47 row is already a sticker
            // even when its emoji cache entry has not been populated yet. Its
            // real MIME is determined only by an authorized attachment fetch.
            if (type == 47 || type == 0x100031) return "native_gif";
            if (type == 0x41000031) return "file";
            return null;
        }

        private boolean mediaPrefix() { return type == 34 || type == 43 || type == 62; }

        String prefix() { return room ? sender + (mediaPrefix() ? ":" : ":\n") : ""; }

        Set<String> recipients(String self, byte[] buffer) {
            return recipients(self, buffer, kind());
        }

        Set<String> recipients(String self, byte[] buffer, String kind) {
            if (!room) return Collections.emptySet();
            Set<String> ids = InboundGroupMention.readNativeRecipients(buffer);
            // Generic type 49 needs classification before it can qualify. The
            // second read uses the resolved kind, so a file cannot slip through.
            boolean candidate = (type == APP_QUOTE && "quote".equals(kind))
                    || (type == 49 && ("quote".equals(kind) || "candidate".equals(kind)));
            if (owner && candidate && ids.isEmpty() && InboundGroupMention.isUnaddressed(buffer)) {
                return Collections.emptySet();
            }
            if (!ids.contains(self)) return null;
            for (String id : ids) if (!NativeTarget.person(id)) return null;
            return ids;
        }

        String body(String value) {
            // Native media can carry an inline sender separator. The prefix is
            // only an identity check, never text to send to the daemon.
            if (room && mediaPrefix()) {
                if (value == null) return null;
                return value.startsWith(sender + ":\n")
                        || (type == 34 && value.startsWith(sender + ": <"))
                        || (type != 34 && value.startsWith(sender + ":0:0\n")) ? "" : null;
            }
            if (type != 1) return "";
            String prefix = prefix();
            if (value == null || !value.startsWith(prefix)) return null;
            return checkedText(value.substring(prefix.length()));
        }
    }
}
