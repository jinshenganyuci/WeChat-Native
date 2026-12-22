package cc.nanci.hermes.m1.adapter;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.SortedSet;
import java.util.TreeMap;
import java.util.TreeSet;
import org.json.JSONArray;
import org.json.JSONObject;

/** On-demand 3240 contacts. No full contact cache, history reads or writes. */
public final class NativeDirectory {
    private static final int MAX_RESPONSE = 128 * 1024;
    private static final int MAX_MEMBERS = 1024;
    private static final int BATCH = 128;
    private static final String CARDS = "SELECT username,substr(nickname,1,128),"
            + "substr(conRemark,1,128),substr(alias,1,128),type,coalesce(verifyFlag,-1) FROM rcontact WHERE ";
    private static final String CONTACT_FILTER = "(type & 1)=1 AND (type & 8)=0 AND verifyFlag=0";
    private static final String MEMBER_LIST = "SELECT substr(memberlist,1,132097) FROM chatroom "
            + "WHERE chatroomname COLLATE BINARY=? LIMIT 2";
    private static final String ROOM_DATA = "SELECT substr(memberlist,1,132097),"
            + "CASE WHEN length(roomdata) BETWEEN 1 AND " + RoomDisplayNames.MAX_BYTES
            + " THEN roomdata END FROM chatroom WHERE chatroomname COLLATE BINARY=? LIMIT 2";
    private NativeDirectory() {}

    static boolean personal(String id, String self) {
        if (self == null || self.isEmpty() || !NativeTarget.person(id) || id.equals(self)) return false;
        return switch (id.toLowerCase(Locale.ROOT)) {
            case "qmessage", "tmessage", "qqsync", "lbsapp", "shakeapp", "feedsapp",
                    "masssendapp", "blogapp", "officialaccounts", "helper_entry", "voiceinputapp",
                    "voicevoipapp", "notifymessage" -> false;
            default -> true;
        };
    }

    public static boolean friend(ClassLoader loader, String self, String id) throws Exception {
        if (!personal(id, self)) return false;
        return CurrentStore.read(loader, self, "SELECT username FROM rcontact WHERE "
                        + "username COLLATE BINARY=? AND " + CONTACT_FILTER + " LIMIT 2",
                new String[]{id}, rows -> rows.next() && id.equals(rows.text(0)) && !rows.next());
    }

    /** The caller supplies only the verified, decoded page boundary, never SQL or a path. */
    public static JSONObject query(ClassLoader loader, String self, String room, String q, String after,
                                   int limit) throws Exception {
        if (self == null || self.isEmpty() || room == null || q == null || after == null
                || limit < 1 || limit > 200 || q.codePointCount(0, q.length()) > 256
                || q.indexOf('\0') >= 0 || (!room.isEmpty() && !NativeTarget.room(room))
                || (!after.isEmpty() && !NativeTarget.person(after)
                && !(room.isEmpty() && NativeTarget.room(after)))) throw new IOException("bad_directory_page");
        Page page = new Page(limit);
        if (room.isEmpty()) {
            contacts(loader, self, q, after, page);
        } else {
            members(loader, self, room, q, after, page);
        }
        if (!self.equals(NativeAccount.current(loader))) throw new IOException("store_changed");
        return new JSONObject().put("items", page.items)
                .put("next_cursor", page.more ? page.last : "");
    }

    private static void contacts(ClassLoader loader, String self, String q, String after, Page page)
            throws Exception {
        String search = q.isEmpty() ? "" : " AND (instr(lower(username),lower(?))>0"
                + " OR instr(lower(nickname),lower(?))>0 OR instr(lower(conRemark),lower(?))>0"
                + " OR instr(lower(alias),lower(?))>0)";
        String sql = CARDS + "username COLLATE BINARY>? AND username<>? AND length(username)<=137"
                + " AND ((" + CONTACT_FILTER + ") OR substr(username,-9)='@chatroom')" + search
                + " ORDER BY username COLLATE BINARY LIMIT " + BATCH;
        String boundary = after;
        while (true) {
            String[] args = q.isEmpty() ? new String[]{boundary, self}
                    : new String[]{boundary, self, q, q, q, q};
            List<Card> batch = CurrentStore.read(loader, self, sql, args, rows -> {
                List<Card> result = new ArrayList<>();
                while (rows.next()) result.add(card(rows, self));
                return result;
            });
            for (Card entry : batch) {
                if (entry.id.compareTo(boundary) <= 0) throw new IOException("store_order");
                boundary = entry.id;
                if (!entry.friend && !NativeTarget.room(entry.id)) continue;
                if (!page.offer(entry)) return;
            }
            if (batch.size() < BATCH) return;
        }
    }

    static SortedSet<String> memberIds(String raw, String self) throws IOException {
        if (raw == null || raw.isEmpty() || raw.length() > MAX_MEMBERS * 129)
            throw new IOException("room_unavailable");
        String[] parts = raw.split(";", MAX_MEMBERS + 2);
        SortedSet<String> ids = new TreeSet<>();
        for (int i = 0; i < parts.length; ++i) {
            String id = parts[i];
            if (id.isEmpty() && i == parts.length - 1) break;
            if (i >= MAX_MEMBERS || !NativeTarget.person(id) || !ids.add(id))
                throw new IOException("room_unverified");
        }
        if (self == null || !ids.remove(self)) throw new IOException("room_unverified");
        return ids;
    }

    private static final class Roster {
        final SortedSet<String> ids;
        final Map<String, String> names;

        Roster(String members, String self, byte[] data) throws IOException {
            ids = memberIds(members, self);
            names = RoomDisplayNames.decode(data, ids, self);
        }
    }

    private static Roster roster(ClassLoader loader, String self, String room)
            throws Exception {
        try {
            return CurrentStore.read(loader, self, ROOM_DATA, new String[]{room}, rows -> {
                if (!rows.next()) throw new IOException("room_unavailable");
                Roster result = new Roster(rows.text(0), self, rows.blob(1));
                if (rows.next()) throw new IOException("room_unverified");
                return result;
            });
        } catch (IOException unsupported) {
            if (!"store_query".equals(unsupported.getMessage())) throw unsupported;
        }
        // Older stores can supply an authenticated roster without roomdata.
        return CurrentStore.read(loader, self, MEMBER_LIST, new String[]{room}, rows -> {
            if (!rows.next()) throw new IOException("room_unavailable");
            Roster result = new Roster(rows.text(0), self, null);
            if (rows.next()) throw new IOException("room_unverified");
            return result;
        });
    }

    static boolean mentionMembers(ClassLoader loader, String self, String room, List<String> ids,
                                  List<String> labels) throws Exception {
        if (!NativeTarget.room(room) || ids.isEmpty() || ids.size() != labels.size()) return false;
        // Check the entire ordered list in batches. Never query for a private contact remark.
        List<String> named = new ArrayList<>();
        for (int i = 0; i < ids.size(); i++) {
            if (!personal(ids.get(i), self)) return false;
            if (!ids.get(i).equals(labels.get(i))) named.add(ids.get(i));
        }
        Map<String, String> nicknames = new TreeMap<>();
        for (int start = 0; start < named.size(); start += BATCH) {
            List<String> batch = named.subList(start, Math.min(named.size(), start + BATCH));
            String sql = "SELECT username,substr(nickname,1,128) FROM rcontact WHERE username COLLATE BINARY IN ("
                    + String.join(",", Collections.nCopies(batch.size(), "?")) + ")";
            CurrentStore.read(loader, self, sql, batch.toArray(new String[0]), rows -> {
                while (rows.next()) {
                    String id = rows.text(0);
                    if (!batch.contains(id) || nicknames.put(id, rows.text(1)) != null)
                        throw new IOException("ambiguous_card");
                }
                return null;
            });
        }
        Roster current = roster(loader, self, room);
        return matchesMembers(current.ids, ids, labels, nicknames, current.names);
    }

    static boolean matchesMembers(SortedSet<String> roster, List<String> ids, List<String> labels,
                                  Map<String, String> nicknames) {
        return matchesMembers(roster, ids, labels, nicknames, Collections.emptyMap());
    }

    static boolean matchesMembers(SortedSet<String> roster, List<String> ids, List<String> labels,
                                  Map<String, String> nicknames, Map<String, String> roomNames) {
        for (int i = 0; i < ids.size(); i++) {
            String id = ids.get(i), label = labels.get(i);
            if (!roster.contains(id) || !(label.equals(id) || label.equals(nicknames.get(id))
                    || label.equals(roomNames.get(id)))) return false;
        }
        return true;
    }

    private static void members(ClassLoader loader, String self, String room, String q, String after,
                                Page page) throws Exception {
        Roster roster = roster(loader, self, room);
        List<String> requested = new ArrayList<>(roster.ids.tailSet(after));
        requested.remove(after);
        for (int start = 0; start < requested.size() && !page.more; start += BATCH) {
            List<String> batch = requested.subList(start, Math.min(requested.size(), start + BATCH));
            String sql = CARDS + "username COLLATE BINARY IN ("
                    + String.join(",", Collections.nCopies(batch.size(), "?")) + ")";
            Map<String, Card> details = CurrentStore.read(loader, self, sql, batch.toArray(new String[0]), rows -> {
                Map<String, Card> result = new TreeMap<>();
                while (rows.next()) {
                    Card entry = card(rows, self);
                    if (!batch.contains(entry.id) || result.put(entry.id, entry) != null)
                        throw new IOException("ambiguous_card");
                }
                return result;
            });
            for (String id : batch) {
                if (!personal(id, self)) continue;
                Card entry = details.get(id);
                if (entry == null) entry = new Card(id, "", "", "", false);
                String name = roster.names.getOrDefault(id, "");
                if (entry.matches(q, name) && !page.offer(entry, name)) break;
            }
        }
        Roster checked = roster(loader, self, room);
        if (!roster.ids.equals(checked.ids) || !roster.names.equals(checked.names))
            throw new IOException("room_changed");
    }

    private static Card card(CurrentStore.Rows rows, String self) throws Exception {
        String id = rows.text(0);
        boolean friend = personal(id, self) && (rows.number(4) & 9) == 1 && rows.number(5) == 0;
        return new Card(id, rows.text(1), rows.text(2), rows.text(3), friend);
    }

    static final class Card {
        final String id, nickname, remark, alias;
        final boolean friend;
        Card(String id, String nickname, String remark, String alias, boolean friend) {
            this.id = id;
            this.nickname = nickname;
            this.remark = remark;
            this.alias = alias;
            this.friend = friend;
        }
        boolean matches(String q) {
            return matches(q, "");
        }
        boolean matches(String q, String roomName) {
            if (q.isEmpty()) return true;
            String needle = q.toLowerCase(Locale.ROOT);
            for (String field : Arrays.asList(id, nickname, remark, alias, roomName)) {
                if (field.toLowerCase(Locale.ROOT).contains(needle)) return true;
            }
            return false;
        }
        String display() {
            if (!remark.trim().isEmpty()) return remark;
            return nickname.trim().isEmpty() ? id : nickname;
        }
        String publicName(String roomName) {
            if (!roomName.trim().isEmpty()) return roomName;
            return nickname.trim().isEmpty() ? id : nickname;
        }
    }

    private static final class Page {
        final int limit;
        final JSONArray items = new JSONArray();
        int bytes;
        boolean more;
        String last = "";
        Page(int limit) { this.limit = limit; }
        boolean offer(Card card) throws Exception {
            return offer(card, null);
        }
        boolean offer(Card card, String roomName) throws Exception {
            JSONObject target = new JSONObject().put("type", NativeTarget.room(card.id) ? "room" : "contact")
                    .put("id", card.id);
            JSONObject item = new JSONObject().put("target", target).put("nickname", card.nickname)
                    .put("remark", roomName == null ? card.remark : "")
                    .put("display_name", roomName == null ? card.display() : card.publicName(roomName))
                    .put("is_friend", card.friend);
            if (roomName != null && !roomName.isEmpty()) item.put("room_nickname", roomName);
            int size = item.toString().getBytes(StandardCharsets.UTF_8).length + 1;
            if (items.length() >= limit || bytes + size > MAX_RESPONSE) {
                more = true;
                return false;
            }
            items.put(item);
            last = card.id;
            bytes += size;
            return true;
        }
    }
}
