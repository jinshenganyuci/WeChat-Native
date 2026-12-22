package cc.nanci.hermes.m1.adapter;

import android.app.Application;
import android.os.Looper;
import android.os.Process;
import android.util.Log;
import cc.nanci.hermes.m1.ClonePolicy;
import java.io.IOException;
import java.lang.reflect.Method;
import java.net.URI;
import org.json.JSONObject;

/** WeChat 3240, one worker. Only the daemon can issue an add permit. */
public final class NativeFavorites {
    private NativeFavorites() {}

    public static JSONObject perform(ClassLoader loader, String self, JSONObject request) throws Exception {
        boolean check = "check".equals(request.opt("mode"));
        try {
            if (Process.myUid() != 99910355 || !ClonePolicy.PACKAGE.equals(Application.getProcessName())
                    || Looper.myLooper() == Looper.getMainLooper()) throw new IOException();
            CurrentStore.Login login = new CurrentStore.Login(loader, self);
            String sender = request.getString("sender_id");
            authorize(login, sender);
            JSONObject result = switch (request.getString("mode")) {
                case "query" -> NativeFavoriteStore.query(login, request);
                case "check", "add" -> write(login, request, check);
                default -> throw new IOException();
            };
            authorize(login, sender);
            return result;
        } catch (Exception | LinkageError problem) {
            diagnostic(problem);
            return state(check ? "unknown" : "unavailable");
        }
    }

    private static void authorize(CurrentStore.Login login, String sender) throws Exception {
        if (!NativeDirectory.personal(sender, login.user) || !login.valid()
                || !NativeDirectory.friend(login.loader, login.user, sender)
                || Thread.currentThread().isInterrupted() || !login.valid()) throw new IOException();
    }

    private static JSONObject write(CurrentStore.Login login, JSONObject request, boolean check) throws Exception {
        String kind = request.getString("kind");
        boolean message = "message".equals(kind);
        String source = sourceId(kind, request.getString("key"), request.optString("message_id", ""));
        String expected = kind, expectedText = request.optString("text", "");
        if (message) {
            String chat = request.getString("target");
            String sender = request.getString("sender_id");
            if (!NativeFavoriteMessage.validSource(login.user, chat, sender)) throw new IOException();
            NativeQuote.Original row = NativeQuote.original(login.loader, chat, Long.parseLong(source), true);
            if (row == null || row.local != IncomingMedia.localId(request.opt("local_id"))) throw new IOException();
            int messageType = (int) login.loader.loadClass("com.tencent.mm.storage.i9").getMethod("getType").invoke(row.row);
            IncomingMedia.recheck(login, new NativeInbox.Header(row.local, Long.parseLong(source), chat,
                    messageType, sender, request.optString("owner_followup", "")), row.kind);
            expected = row.kind;
            if (!("image".equals(expected) || "file".equals(expected) || "voice".equals(expected)
                    || "video".equals(expected) || "text".equals(expected))) throw new IOException();
            if ("text".equals(expected)) expectedText = NativeFavoriteStore.bounded(row.text, 4000, true);
        } else if ("note".equals(kind)) {
            expectedText = NativeFavoriteNote.draft(expectedText).preview();
        }
        String url = request.optString("url", "");
        String oldId = request.optString("id", "");
        JSONObject prior = NativeFavoriteStore.find(login, source);
        if (prior != null) return receipt(prior, oldId, expected, expectedText, url);
        if (check || !oldId.isEmpty()) return state("unknown");

        ClassLoader loader = login.loader;
        Object item;
        Method submit;
        if (message) {
            item = NativeFavoriteMessage.prepare(login, request);
            submit = item.getClass().getMethod("e");
        } else {
            submit = loader.loadClass("com.tencent.mm.plugin.fav.ui.e0").getMethod("a",
                    loader.loadClass("xg2.y3"), boolean.class);
            item = "note".equals(kind) ? NativeFavoriteNote.prepare(login, source, request.getString("text"))
                    : draft(loader.loadClass("xg2.y3"), loader.loadClass("ci5.it0"), login.user, source,
                            kind, expectedText, url, request.optString("title", ""), System.currentTimeMillis());
        }
        authorize(login, request.getString("sender_id"));
        try {
            // Publication can succeed even when the event listener returns false.
            if (message) submit.invoke(item);
            else submit.invoke(null, item, false);
            for (int delay : new int[]{0, 60, 140, 280, 480}) {
                if (delay != 0) Thread.sleep(delay);
                JSONObject saved = NativeFavoriteStore.find(login, source);
                if (saved != null) return receipt(saved, oldId, expected, expectedText, url);
            }
        } catch (Exception | LinkageError error) {
            diagnostic(error);
            if (error instanceof InterruptedException) Thread.currentThread().interrupt();
        }
        return state("unknown");
    }

    static String sourceId(String kind, String key, String message) throws IOException {
        if (!key.matches("[0-9a-f]{64}")) throw new IOException();
        if ("message".equals(kind)) return Long.toString(NativeFavoriteStore.idNumber(message));
        if (!message.isEmpty() || !("text".equals(kind) || "note".equals(kind) || "link".equals(kind)))
            throw new IOException();
        return "wn_" + key;
    }

    static Object draft(Class<?> itemType, Class<?> sourceType, String self, String sourceId,
                        String kind, String text, String url, String title, long now) throws Exception {
        boolean link = "link".equals(kind);
        if (link) {
            if (!text.isEmpty() || url.isEmpty() || !url.equals(NativeFavoriteStore.safeUrl(url))
                    || !title.equals(NativeFavoriteStore.bounded(title, 200, false))) throw new IOException();
            if (title.isEmpty()) title = NativeFavoriteStore.bounded(URI.create(url).getHost(), 200, false);
        } else if (!"text".equals(kind) || text.isBlank() || !text.equals(NativeFavoriteStore.bounded(text, 4000, true))
                || !url.isEmpty() || !title.isEmpty()) throw new IOException();

        Object item = itemType.getConstructor().newInstance();
        itemType.getField("field_type").setInt(item, link ? 5 : 1);
        itemType.getField("field_sourceType").setInt(item, 4);
        itemType.getField("field_sourceId").set(item, sourceId);
        itemType.getField("field_fromUser").set(item, self);
        itemType.getField("field_toUser").set(item, self);
        itemType.getField("field_sourceCreateTime").setLong(item, now);
        Object proto = itemType.getField("field_favProto").get(item);
        Object origin = sourceType.getConstructor().newInstance();
        sourceType.getMethod("i", int.class).invoke(origin, 4);
        sourceType.getMethod("f", String.class).invoke(origin, self);
        sourceType.getMethod("k", String.class).invoke(origin, self);
        sourceType.getMethod("j", String.class).invoke(origin, sourceId);
        sourceType.getMethod("d", long.class).invoke(origin, now);
        proto.getClass().getMethod("o", sourceType).invoke(proto, origin);
        if (link) {
            proto.getClass().getMethod("p", String.class).invoke(proto, title);
            sourceType.getMethod("g", String.class).invoke(origin, url);
        } else proto.getClass().getMethod("e", String.class).invoke(proto, text);
        return item;
    }

    static boolean matches(String oldId, String expected, String text, String url, String id,
                           String actual, String foundText, String foundUrl) {
        if (!oldId.isEmpty() && !oldId.equals(id) || !expected.equals(actual)) return false;
        return switch (expected) {
            case "link" -> !url.isEmpty() && url.equals(foundUrl);
            case "text", "note" -> !text.isEmpty() && text.equals(foundText);
            case "file", "voice", "image", "video" -> true;
            default -> false;
        };
    }

    private static JSONObject receipt(JSONObject row, String oldId, String kind, String text, String url) throws Exception {
        String id = row.getString("id");
        NativeFavoriteStore.idNumber(id);
        if (!matches(oldId, kind, text, url, id, row.getString("kind"), row.optString("text", ""),
                row.optString("url", ""))) return state("unknown");
        return state(row.getBoolean("synced") ? "synced" : "local").put("id", id);
    }

    private static JSONObject state(String value) throws Exception { return new JSONObject().put("state", value); }

    private static void diagnostic(Throwable problem) {
        String location = "";
        for (StackTraceElement frame : problem.getStackTrace()) {
            if (frame.getClassName().startsWith("cc.nanci.hermes.m1.adapter.")) {
                location = frame.getFileName() + "#" + frame.getLineNumber();
                break;
            }
        }
        Throwable cause = problem;
        for (int i = 0; i < 4 && cause.getCause() != null; i++) cause = cause.getCause();
        Log.w("HermesM2", "favorites unavailable " + cause.getClass().getSimpleName() + " " + location);
    }
}
