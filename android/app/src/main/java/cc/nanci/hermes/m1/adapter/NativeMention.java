package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.mention.InboundGroupMention;

import java.io.IOException;
import java.util.HashMap;

/** The verified 3240 wire format for a single member mention. */
final class NativeMention {
    static final String KIND = "mention";
    static final int FLAG = 1;
    static final int BUILDER_MODE = 5;
    private static final char SEPARATOR = '\u2005';

    private NativeMention() {}

    static String memberId(String kind, String target, String self, String text, Object value)
            throws IOException {
        if (!KIND.equals(kind) && value == null) return "";
        if (!KIND.equals(kind) || !NativeTarget.room(target) || !(value instanceof String id)
                || !NativeDirectory.personal(id, self)) throw new IOException("invalid_mention");
        label(text);
        return id;
    }

    static String label(String text) throws IOException {
        if (text == null || text.length() > 16000 || text.codePointCount(0, text.length()) > 8000
                || !text.startsWith("@")) throw new IOException("invalid_mention");
        int split = text.indexOf(SEPARATOR);
        if (split < 2 || text.indexOf(SEPARATOR, split + 1) >= 0)
            throw new IOException("invalid_mention");
        String label = text.substring(1, split);
        String body = text.substring(split + 1);
        if (label.codePointCount(0, label.length()) > 128 || space(label.codePointAt(0))
                || space(label.codePointBefore(label.length())) || body.codePoints().allMatch(NativeMention::space)
                || label.codePoints().anyMatch(c -> c == '@' || c == '＠' || c == 0x2028 || c == 0x2029
                        || Character.getType(c) == Character.FORMAT || prohibited(c))
                || body.codePoints().anyMatch(c -> c != '\t' && c != '\r' && c != '\n' && prohibited(c))
                || label.equals("所有人") || label.equals("全体成员")
                || label.equalsIgnoreCase("everyone") || label.equalsIgnoreCase("all"))
            throw new IOException("invalid_mention");
        return label;
    }

    private static boolean prohibited(int c) {
        return Character.isISOControl(c) || Character.getType(c) == Character.SURROGATE;
    }

    private static boolean space(int c) {
        return c == 0x85 || c == ' ' || c >= '\t' && c <= '\r' || Character.isSpaceChar(c);
    }

    static boolean matchesLabel(String label, String id, String nickname) {
        return label.equals(id) || label.equals(nickname);
    }

    static HashMap<String, String> metadata(String id) {
        if (!NativeTarget.person(id)) throw new IllegalArgumentException("invalid_mention");
        // ChatFooter 3240 X0 emits CDATA, even when exactly one recipient is selected.
        HashMap<String, String> result = new HashMap<>();
        result.put("atuserlist", "<![CDATA[" + id + "]]>");
        return result;
    }

    static boolean matchesSource(Object source, String id) {
        return source instanceof String xml && InboundGroupMention.hasSingleNativeRecipient(xml, id);
    }
}
