package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.mention.InboundGroupMention;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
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
    static final String HEADERS = "SELECT msgId,COALESCE(msgSvrId,0),talker,"
            + "CASE WHEN isSend=0 THEN COALESCE(type,0) ELSE 0 END,"
            + "CASE WHEN isSend=0 AND type IN (34,43,62) AND substr(talker,-9)='@chatroom' "
            + "AND instr(substr(content,1,129),':') BETWEEN 2 AND 129 "
            + "THEN substr(content,1,instr(substr(content,1,129),':')-1) "
            + "WHEN isSend=0 AND substr(talker,-9)='@chatroom' "
            + "AND instr(substr(content,1,130),':'||char(10)) BETWEEN 2 AND 129 "
            + "THEN substr(content,1,instr(substr(content,1,130),':'||char(10))-1) END,createTime "
            + "FROM message WHERE msgId>? ORDER BY msgId ASC LIMIT 32";
    // Recheck the exact row before taking any payload. Polling never returns
    // file paths, raw media XML or attachment bytes. Bound even a malformed cell.
    static final String BODY = "SELECT CASE WHEN type=1 AND length(CAST(content AS BLOB))<=32520 "
            + "THEN content WHEN type IN (34,43,62) AND substr(talker,-9)='@chatroom' "
            + "THEN substr(content,1,140) END,CASE WHEN substr(talker,-9)='@chatroom' "
            + "AND length(lvbuffer)<=1048576 THEN lvbuffer END,COALESCE(length(lvbuffer),0),createTime "
            + "FROM message WHERE msgId=? AND msgSvrId=? AND talker COLLATE BINARY=? "
            + "AND type=? AND isSend=0 AND (?='' OR substr(content,1,length(?))=? COLLATE BINARY)";
    // Exact lookup for the row referenced by a native quote. The sender prefix
    // is derived from SQLite content, never from the untrusted quote card.
    static final String QUOTED = "SELECT msgId,COALESCE(msgSvrId,0),talker,"
            + "CASE WHEN isSend=0 THEN COALESCE(type,0) ELSE 0 END,"
            + "CASE WHEN isSend=0 AND type IN (34,43,62) AND substr(talker,-9)='@chatroom' "
            + "AND instr(substr(content,1,129),':') BETWEEN 2 AND 129 "
            + "THEN substr(content,1,instr(substr(content,1,129),':')-1) "
            + "WHEN isSend=0 AND substr(talker,-9)='@chatroom' "
            + "AND instr(substr(content,1,130),':'||char(10)) BETWEEN 2 AND 129 "
            + "THEN substr(content,1,instr(substr(content,1,130),':'||char(10))-1) END,"
            + "createTime,isSend FROM message WHERE msgId=? AND msgSvrId=? "
            + "AND talker COLLATE BINARY=? AND type=?";

    private NativeInbox() {}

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
                                  boolean phase2, boolean voiceText, JSONObject ownerWindow) throws Exception {
        if (after < -1 || !NativeTarget.person(self) || people == null || people.size() > 500)
            throw new IOException("inbox_arguments");
        JSONArray items = new JSONArray();
        long checkpoint = after;
        if (baselineOnly(after, people)) {
            long high = CurrentStore.read(loader, self, HIGH_WATER, new String[0], rows -> {
                if (!rows.next()) throw new IOException("inbox_watermark");
                return rows.number(0);
            });
            checkpoint = baseline(after, high);
        } else {
            List<Header> headers = CurrentStore.read(loader, self, HEADERS,
                    new String[]{Long.toString(after)}, rows -> {
                        List<Header> batch = new ArrayList<>();
                        while (rows.next()) {
                            batch.add(new Header(rows.number(0), rows.number(1), rows.text(2),
                                    rows.number(3), rows.text(4), rows.number(5), "", false));
                        }
                        return batch;
                    });
            Map<String, Boolean> friends = new HashMap<>();
            Followup window = Followup.from(ownerWindow, people);
            int used = 0;
            for (Header h : headers) {
                if (h.local <= checkpoint) throw new IOException("inbox_order");
                if (h.candidate(self, people)) {
                    if (!friends.containsKey(h.sender)) {
                        friends.put(h.sender, NativeDirectory.friend(loader, self, h.sender));
                    }
                    if (Boolean.TRUE.equals(friends.get(h.sender))) {
                        h = window.candidate(h, System.currentTimeMillis());
                        String kind = h.kind();
                        if (kind == null) kind = IncomingMedia.classify(loader, self, h);
                        JSONObject event = supported(kind, phase2, voiceText) ? read(loader, self, h, kind) : null;
                        if (event != null && "quote".equals(kind)) event = quote(loader, self, h, event);
                        if (event != null) {
                            int length = event.toString().getBytes(StandardCharsets.UTF_8).length + 1;
                            if (length > MAX_BYTES) throw new IOException("inbox_size");
                            if (used + length > MAX_BYTES) break; // Retry this row in the next batch.
                            used += length;
                            items.put(event);
                            window.advance(h, event.optBoolean("mentions_self"), event.optString("text"),
                                    System.currentTimeMillis());
                        }
                    }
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
        return after == -1 || people.isEmpty();
    }

    static long baseline(long after, long high) {
        // Deleting a previous high row must not reopen earlier history.
        return Math.max(Math.max(0L, after), high);
    }

    // The daemon supplies the last committed anchor and independently checks
    // the complete page. A fresh @ can also start a window within this page.
    // A failed IPC exchange cannot carry any tentative state to another poll.
    static final class Followup {
        final String owner;
        final long duration;
        String room, anchor;
        long started;

        Followup(String owner, long duration, String room, String anchor, long started) {
            this.owner = owner;
            this.duration = duration;
            this.room = room;
            this.anchor = anchor;
            this.started = started;
        }

        static Followup from(JSONObject input, Set<String> people) {
            if (input != null && people.contains(input.optString("owner")) && input.optLong("window_ms") > 0) {
                return new Followup(input.optString("owner"), input.optLong("window_ms"), input.optString("room"),
                        input.optString("anchor"), input.optLong("started_ms"));
            }
            return new Followup("", 0, "", "", 0);
        }

        Header candidate(Header h, long now) {
            if (!h.room || !owner.equals(h.sender)) return h;
            boolean live = started > 0 && started <= now + 1000 && now - started < duration
                    && h.created >= started && h.created - started < duration && h.created <= now + 1000
                    && room.equals(h.chat) && !anchor.equals(Long.toString(h.server));
            return new Header(h.local, h.server, h.chat, h.type, h.sender, h.created, live ? anchor : "", true);
        }

        void advance(Header h, boolean mentioned, String text, long now) {
            if (!h.room || !owner.equals(h.sender)) return;
            if (mentioned) {
                room = h.chat;
                anchor = Long.toString(h.server);
                started = h.created > 0 && h.created <= now + 1000 && now - h.created < duration ? h.created : 0;
            } else if (h.type == 1 && "/结束跟进".equals(text.trim())) {
                started = 0;
            }
        }
    }

    // The current message passed the exact-row, sender and native mention gates.
    // Keep the referenced message separate from the sender's actual words.
    private static JSONObject quote(ClassLoader loader, String self, Header h, JSONObject event) throws Exception {
        CurrentStore.Login login = new CurrentStore.Login(loader, self);
        if (!login.valid()) throw new IOException("store_changed");
        JSONObject parsed;
        try {
            parsed = NativeQuote.inbound(loader, self, h, IncomingMedia.verifiedRow(loader, h),
                    event.optBoolean("mentions_self"));
        } catch (ReflectiveOperationException | RuntimeException | IncomingMedia.Missing | LinkageError missing) {
            return null;
        }
        if (!login.valid()) throw new IOException("store_changed");
        if (parsed == null || !(parsed.opt("text") instanceof String text) || checkedText(text) == null
                || !(parsed.opt("quoted") instanceof JSONObject reference)) return null;
        boolean mentioned = event.optBoolean("mentions_self");
        boolean outbound = reference.optBoolean("outbound");
        // NativeQuote has already authenticated the referenced row, including
        // its direction. An owner-only, no-@ quote is privileged only when the
        // referenced message is an existing message sent by this bot. Bind the
        // attestation to that exact server ID so it cannot be copied to another
        // quote or used by a different owner/grant downstream.
        if (h.owner && !mentioned) {
            if (!reference.optBoolean("available")
                    || !outbound
                    || !(reference.opt("message_id") instanceof String quotedID)
                    || quotedID.isEmpty()) return null;
            event.put("owner_bot_quote", quotedID);
        }
        // Keep the outbound proof inside the phone adapter only. The public
        // quoted preview is intentionally display-only and has no authority
        // fields.
        reference.remove("outbound");
        return event.put("text", text).put("quoted", reference);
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
        String prefix = h.prefix();
        return CurrentStore.read(loader, self, BODY,
                new String[]{Long.toString(h.local), Long.toString(h.server), h.chat,
                        Long.toString(h.type), prefix, prefix, prefix}, rows -> {
                    if (!rows.next() || (h.created > 0 && rows.number(3) != h.created)
                            || (h.room && rows.number(2) > 1048576)) return null;
                    Set<String> recipients = h.recipients(self, h.room ? rows.blob(1) : null);
                    // The only no-mention room entry is an administrator
                    // quoting a message previously sent by this bot. All
                    // other room quotes still require a verified native @.
                    if (recipients == null && h.owner && "quote".equals(kind)) {
                        recipients = Collections.emptySet();
                    }
                    if (recipients == null) return null;
                    String text = h.body(rows.text(0));
                    if (text == null || rows.next()) return null;
                    JSONObject conversation = new JSONObject().put("type", h.room ? "room" : "contact")
                            .put("id", h.chat);
                    boolean mentioned = h.room && !recipients.isEmpty();
                    JSONObject event = new JSONObject().put("local_id", h.local)
                            .put("message_id", Long.toString(h.server))
                            .put("conversation", conversation).put("direction", "incoming")
                            .put("sender_id", h.sender).put("kind", kind).put("text", text)
                            .put("native_mentions", new JSONArray(recipients))
                            .put("mentions_verified", mentioned).put("mentions_self", mentioned)
                            .put("mentions_all", false);
                    if (h.room && !mentioned && !h.followup.isEmpty()) event.put("owner_followup", h.followup);
                    if (h.owner && h.created > 0) event.put("created_ms", h.created);
                    return event;
                });
    }

    /**
     * Resolve the quoted incoming row's real room sender from the exact native
     * row. Display names and sender fields embedded in the quote payload are
     * deliberately ignored.
     */
    static Header quotedSource(ClassLoader loader, String self, String chat, long local, long server,
                               long type) throws Exception {
        if (!NativeTarget.room(chat) || local <= 0 || server <= 0 || type <= 0) return null;
        return CurrentStore.read(loader, self, QUOTED,
                new String[]{Long.toString(local), Long.toString(server), chat, Long.toString(type)}, rows -> {
                    if (!rows.next() || rows.next() || rows.number(6) != 0
                            || rows.number(0) != local || rows.number(1) != server
                            || !chat.equals(rows.text(2)) || rows.number(3) != type) return null;
                    String sender = rows.text(4);
                    if (!NativeTarget.person(sender)) return null;
                    return new Header(local, server, chat, type, sender, rows.number(5), "", false);
                });
    }

    static final class Header {
        final long local, server, type;
        final String chat, sender;
        final boolean room;
        final long created;
        final String followup;
        final boolean owner;

        Header(long local, long server, String chat, long incomingType, String prefix) {
            this(local, server, chat, incomingType, prefix, 0, "", false);
        }

        Header(long local, long server, String chat, long incomingType, String prefix, String followup) {
            this(local, server, chat, incomingType, prefix, 0, followup, !followup.isEmpty());
        }

        Header(long local, long server, String chat, long incomingType, String prefix, long created,
               String followup, boolean owner) {
            this.local = local;
            this.server = server;
            this.chat = chat;
            this.type = incomingType;
            room = NativeTarget.room(chat);
            sender = room ? prefix : chat;
            this.created = created;
            this.followup = followup;
            this.owner = room && owner;
        }

        boolean allowed(String self, Set<String> people) {
            return kind() != null && candidate(self, people);
        }

        boolean candidate(String self, Set<String> people) {
            return local > 0 && server > 0 && (kind() != null || type == 47 || type == 49)
                    && NativeDirectory.personal(sender, self) && people.contains(sender);
        }

        String kind() {
            if (type == 1) return "text";
            if (type == 3) return "image";
            if (type == 34) return "voice";
            if (type == 43 || type == 62) return "video";
            if (type == APP_QUOTE) return "quote";
            // Generic sticker (47) and link/share (49) are ambiguous. Do not
            // claim they carry an animation or a downloadable attachment.
            if (type == 0x100031) return "native_gif";
            if (type == 0x41000031) return "file";
            return null;
        }

        private boolean mediaPrefix() { return type == 34 || type == 43 || type == 62; }

        String prefix() { return room ? sender + (mediaPrefix() ? ":" : ":\n") : ""; }

        /** An unmentioned continuation keeps both mention flags false and carries a distinct anchor. */
        Set<String> recipients(String self, byte[] buffer) {
            if (!room) return Collections.emptySet();
            Set<String> ids = InboundGroupMention.readNativeRecipients(buffer);
            if (owner && ids.isEmpty() && followup.matches("[1-9][0-9]{0,18}")
                    && !followup.equals(Long.toString(server)) && InboundGroupMention.isUnaddressed(buffer)) {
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
