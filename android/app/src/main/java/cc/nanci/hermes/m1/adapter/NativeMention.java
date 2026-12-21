package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.mention.InboundGroupMention;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

/** One native text operation with an ordered atuserlist and corresponding visible labels. */
public final class NativeMention {
    static final String KIND = "mention";
    static final int FLAG = 1;
    static final int BUILDER_MODE = 5;
    private static final char SEPARATOR = '\u2005';

    private final String room, self, text;
    private final List<String> ids, labels;

    private NativeMention(String room, String self, String text, List<String> ids, List<String> labels) {
        this.room = room;
        this.self = self;
        this.text = text;
        this.ids = Collections.unmodifiableList(ids);
        this.labels = Collections.unmodifiableList(labels);
    }

    /** Accept exactly one of the legacy member_id or the negotiated member_ids array. */
    public static NativeMention parse(String kind, String target, String self, String text,
                                      Object single, List<?> batch, boolean batchSupported) throws IOException {
        if (!KIND.equals(kind) && single == null && batch == null) return null;
        if (!KIND.equals(kind) || !NativeTarget.room(target)
                || (batch != null && (!batchSupported || single != null || batch.size() < 2
                || batch.size() > InboundGroupMention.MAX_RECIPIENTS))) throw new IOException("invalid_mention");
        List<?> raw = batch == null ? Collections.singletonList(single) : batch;
        List<String> ids = new ArrayList<>(raw.size());
        Set<String> seen = new HashSet<>();
        for (Object value : raw) {
            if (!(value instanceof String id) || !NativeDirectory.personal(id, self)
                    || id.equalsIgnoreCase("everyone") || !seen.add(id))
                throw new IOException("invalid_mention");
            ids.add(id);
        }
        return new NativeMention(target, self, text, ids, labels(text, ids.size()));
    }

    private static List<String> labels(String text, int count) throws IOException {
        if (text == null || text.length() > 16000 || text.codePointCount(0, text.length()) > 8000)
            throw new IOException("invalid_mention");
        List<String> result = new ArrayList<>(count);
        int pos = 0;
        for (int i = 0; i < count; i++) {
            int split = text.indexOf(SEPARATOR, pos);
            if (split < pos + 2 || !text.startsWith("@", pos)) throw new IOException("invalid_mention");
            String label = text.substring(pos + 1, split);
            if (label.codePointCount(0, label.length()) > 128 || space(label.codePointAt(0))
                    || space(label.codePointBefore(label.length()))
                    || label.codePoints().anyMatch(c -> c == '@' || c == '＠' || c == 0x2028 || c == 0x2029
                            || Character.getType(c) == Character.FORMAT || prohibited(c))
                    || label.equals("所有人") || label.equals("全体成员")
                    || label.equalsIgnoreCase("everyone") || label.equalsIgnoreCase("all"))
                throw new IOException("invalid_mention");
            result.add(label);
            pos = split + 1;
        }
        // The native labels themselves are a valid message, with or without a trailing body.
        if (text.indexOf(SEPARATOR, pos) >= 0 || text.substring(pos).codePoints()
                .anyMatch(c -> c != '\t' && c != '\r' && c != '\n' && prohibited(c)))
            throw new IOException("invalid_mention");
        return result;
    }

    private static boolean prohibited(int c) {
        return Character.isISOControl(c) || Character.getType(c) == Character.SURROGATE;
    }

    private static boolean space(int c) {
        return c == 0x85 || c == ' ' || c >= '\t' && c <= '\r' || Character.isSpaceChar(c);
    }

    boolean matches(String account, String target, String body) {
        return self.equals(account) && room.equals(target) && text.equals(body);
    }

    public boolean matchesPermit(NativeMention permit) {
        return permit != null && matches(permit.self, permit.room, permit.text) && ids.equals(permit.ids);
    }

    public boolean current(ClassLoader loader) throws Exception {
        return NativeDirectory.mentionMembers(loader, self, room, ids, labels);
    }

    HashMap<String, String> metadata() {
        // ChatFooter 3240 X0 emits CDATA, even when exactly one recipient is selected.
        HashMap<String, String> result = new HashMap<>();
        result.put("atuserlist", "<![CDATA[" + String.join(",", ids) + "]]>");
        return result;
    }

    boolean matchesSource(Object source) {
        return source instanceof String xml && InboundGroupMention.hasExactNativeRecipients(xml, ids);
    }
}
