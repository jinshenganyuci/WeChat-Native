package cc.nanci.hermes.m1.adapter;

import java.util.Locale;
import java.util.regex.Pattern;

/** Target syntax mirrors daemon/internal/model/inbound.go. Authorization stays with the permit. */
public final class NativeTarget {
    public static final String FILE_HELPER = "filehelper";
    private static final Pattern ID = Pattern.compile("[A-Za-z0-9_-]{1,128}");
    private static final String ROOM = "@chatroom";

    private NativeTarget() {}

    public static boolean valid(String target) {
        return FILE_HELPER.equals(target) || person(target) || room(target);
    }

    public static boolean person(String target) {
        if (target == null || !ID.matcher(target).matches()) return false;
        String lower = target.toLowerCase(Locale.ROOT);
        return switch (lower) {
            case "all", "filehelper", "weixin", "fmessage", "newsapp", "notification_messages",
                    "brandsessionholder", "medianote", "floatbottle", "weixinreminder", "qqmail",
                    "weibo", "message_fold" -> false;
            default -> !lower.startsWith("gh_");
        };
    }

    public static boolean room(String target) {
        return target != null && target.endsWith(ROOM)
                && ID.matcher(target).region(0, target.length() - ROOM.length()).matches();
    }

    static boolean outgoing(String target, long id, Object talker, long rowId, int direction) {
        return id > 0 && id == rowId && direction == 1 && target.equals(talker);
    }

    // M2 unscoped attachment/image records may omit the talker. Only filehelper can use
    // that legacy evidence, and only after the outgoing message row has matched exactly.
    static boolean media(String target, String talker, boolean scoped) {
        return target.equals(talker) || (!scoped && FILE_HELPER.equals(target)
                && (talker == null || talker.isEmpty()));
    }
}
