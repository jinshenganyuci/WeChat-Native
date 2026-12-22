package cc.nanci.hermes.m1.adapter;

import android.app.Application;
import android.os.Looper;
import android.os.Process;
import cc.nanci.hermes.m1.ClonePolicy;
import java.util.List;
import java.util.Objects;
import org.json.JSONObject;

/** Build the same native Favorite event as the 3240 chat menu, without publishing it. */
final class NativeFavoriteMessage {
    private static final String EVENT = "com.tencent.mm.autogen.events.DoFavoriteEvent";
    private static final String MESSAGE = "com.tencent.mm.storage.i9";
    private static final int CHAT_SCENE = 40;

    private NativeFavoriteMessage() {}

    static Object prepare(CurrentStore.Login login, JSONObject request) throws Exception {
        if (Process.myUid() != 99910355 || !ClonePolicy.PACKAGE.equals(Application.getProcessName())
                || Looper.myLooper() == Looper.getMainLooper() || Thread.currentThread().isInterrupted()
                || !"add".equals(request.opt("mode")) || !"message".equals(request.opt("kind"))
                || !(request.opt("key") instanceof String key) || !key.matches("[0-9a-f]{64}")
                || !(request.opt("target") instanceof String chat) || !(request.opt("sender_id") instanceof String sender)
                || !validSource(login.user, chat, sender) || !login.valid()
                || !NativeDirectory.friend(login.loader, login.user, sender)) throw unavailable();
        long local = IncomingMedia.localId(request.opt("local_id"));
        long server = IncomingMedia.messageId(request.opt("message_id"));
        ClassLoader loader = login.loader;
        Class<?> message = loader.loadClass(MESSAGE);
        NativeQuote.Original original = NativeQuote.original(loader, chat, server, true);
        if (original == null || original.local != local) throw unavailable();
        int messageType = (int) message.getMethod("getType").invoke(original.row);
        int kind = favoriteType(messageType, original.kind);
        if (kind == 0 || (kind == 8 && !"file".equals(Media3240.subtype(loader, original.row, 49)))) {
            throw unavailable();
        }
        NativeInbox.Header header = new NativeInbox.Header(local, server, chat, messageType, sender,
                request.optString("owner_followup", ""));
        IncomingMedia.recheck(login, header, original.kind);

        Class<?> eventType = loader.loadClass(EVENT);
        Object event = eventType.getConstructor().newInstance();
        Class<?> dataType = loader.loadClass("qm.i4");
        Object data = eventType.getField("g").get(event);
        if (!dataType.isInstance(data)) throw unavailable();
        dataType.getField("m").setInt(data, CHAT_SCENE);
        dataType.getField("n").setBoolean(data, false);
        dataType.getField("q").setBoolean(data, false);
        // kg5.h2.k copies the row and builds the source and attachment with native logic.
        if (!login.valid() || !(boolean) loader.loadClass("kg5.h2")
                .getMethod("k", eventType, message, boolean.class).invoke(null, event, original.row, false)
                || data != eventType.getField("g").get(event)
                || !matchesPayload(dataType, data, loader.loadClass("ci5.ws0"), loader.loadClass("ci5.it0"),
                        loader.loadClass("ci5.xr0"), kind, original.text, chat, sender, login.user, server)) throw unavailable();

        // Detect a logout, revocation, or a replaced message while building the event.
        IncomingMedia.recheck(login, header, original.kind);
        NativeQuote.Original current = NativeQuote.original(loader, chat, server, true);
        if (current == null || current.local != local || !original.kind.equals(current.kind)
                || !Objects.equals(original.text, current.text)
                || (int) message.getMethod("getType").invoke(current.row) != messageType
                || (kind == 8 && !"file".equals(Media3240.subtype(loader, current.row, 49)))
                || Thread.currentThread().isInterrupted() || !login.valid()) throw unavailable();
        return event;
    }

    // This only validates the address shape. Both native row checks above
    // independently match the owner sender prefix, conversation and IDs.
    static boolean validSource(String self, String chat, String sender) {
        return NativeTarget.person(self) && NativeDirectory.personal(sender, self)
                && (sender.equals(chat) || NativeTarget.room(chat));
    }

    static int favoriteType(int messageType, String kind) {
        return switch (messageType) {
            case 1 -> "text".equals(kind) ? 1 : 0;
            case 3 -> "image".equals(kind) ? 2 : 0;
            case 34 -> "voice".equals(kind) ? 3 : 0;
            case 43 -> "video".equals(kind) ? 4 : 0;
            case 62 -> "video".equals(kind) ? 16 : 0;
            case 49, 0x41000031 -> "file".equals(kind) ? 8 : 0;
            default -> 0;
        };
    }

    static boolean matchesPayload(Class<?> dataType, Object data, Class<?> recordType, Class<?> sourceType,
                                  Class<?> mediaType, int kind, String text, String chat, String sender, String self,
                                  long server)
            throws ReflectiveOperationException {
        if (!dataType.isInstance(data) || !validSource(self, chat, sender) || server <= 0
                || !(kind >= 1 && kind <= 4 || kind == 8 || kind == 16)
                || dataType.getField("l").getInt(data) != 0 || dataType.getField("m").getInt(data) != CHAT_SCENE
                || dataType.getField("n").getBoolean(data) || dataType.getField("q").getBoolean(data)
                || dataType.getField("c").getInt(data) != kind) return false;
        Object record = dataType.getField("a").get(data);
        if (!recordType.isInstance(record)) return false;
        Object source = recordType.getField("d").get(record);
        String id = Long.toString(server);
        if (!sourceType.isInstance(source) || !id.equals(sourceType.getField("m").get(source))
                || !id.equals(sourceType.getField("s").get(source))) {
            return false;
        }
        int sourceKind = sourceType.getField("d").getInt(source);
        Object from = sourceType.getField("f").get(source), to = sourceType.getField("h").get(source);
        if (NativeTarget.room(chat)) {
            if ((sourceKind != 1 && sourceKind != 2) || !(sender.equals(from) || chat.equals(from))
                    || !(self.equals(to) || chat.equals(to)) || Objects.equals(from, to)) return false;
        } else if (sourceKind != 1 || !sender.equals(from) || !self.equals(to)) return false;
        if (!(recordType.getField("f").get(record) instanceof List<?> attachments)) return false;
        if (kind == 1) return attachments.isEmpty() && NativeInbox.checkedText(text) != null
                && text.equals(dataType.getField("e").get(data));
        if (attachments.size() != 1) return false;
        Object media = attachments.get(0);
        // The native legality check records an expired/oversized attachment here even when k returns true.
        return mediaType.isInstance(media) && mediaType.getField("j2").getInt(media) == 0
                && mediaType.getField("E2").getLong(media) == server
                && mediaType.getField("I").getInt(media) == (kind == 16 ? 15 : kind);
    }

    private static IncomingMedia.Missing unavailable() { return new IncomingMedia.Missing("unavailable"); }
}
