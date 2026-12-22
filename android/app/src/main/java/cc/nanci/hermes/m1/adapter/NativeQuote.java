package cc.nanci.hermes.m1.adapter;

import android.os.Looper;
import java.io.IOException;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import org.json.JSONObject;

/** 3240 native reply. The caller supplies only the new text and a ledger-bound server ID. */
final class NativeQuote {
    private static final String MESSAGE = "com.tencent.mm.storage.i9";
    private static final String ITEM = "com.tencent.mm.plugin.msgquote.model.MsgQuoteItem";
    private static final int SUBTYPE = 57;

    private NativeQuote() {}

    // The embedded display name, MSG source, content and sender are untrusted. Never
    // use them to address a lookup, supply text to Hermes, or populate another reply.
    static final class Reply {
        final String text;
        final long server;

        Reply(String text, long server) {
            this.text = text;
            this.server = server;
        }

        boolean matches(String expectedText, long original) {
            return original > 0 && server == original && text.equals(expectedText);
        }
    }

    static Reply decode(ClassLoader loader, Object row) throws ReflectiveOperationException {
        Object app = NativeReceipt.appMessage(loader, row);
        Class<?> payload = loader.loadClass("oz0.r");
        if (!payload.isInstance(app) || payload.getField("i").getInt(app) != SUBTYPE) return null;
        Object item = payload.getField("x2").get(app);
        Class<?> quote = loader.loadClass(ITEM);
        if (!quote.isInstance(item)) return null;
        long server = quote.getField("e").getLong(item);
        String text = NativeInbox.checkedText((String) payload.getField("f").get(app));
        return server > 0 && text != null ? new Reply(text, server) : null;
    }

    // The caller has independently matched the native ID, account, conversation,
    // direction and status. The original may have been deleted since delivery.
    static boolean matches(NativeJob job, Object row) throws Exception {
        Reply result = decode(job.loader, row);
        return result != null && result.matches(job.text, job.quoteMessageId);
    }

    static final class Original {
        final Object row;
        final long local;
        final String kind, text;
        final boolean outbound;

        Original(Object row, long local, String kind, String text) {
            this(row, local, kind, text, false);
        }

        Original(Object row, long local, String kind, String text, boolean outbound) {
            this.row = row;
            this.local = local;
            this.kind = kind;
            this.text = text;
            this.outbound = outbound;
        }
    }

    // pz0.h0.l is the server-ID lookup, not k (local ID). ChatFooter.n1 also
    // excludes the revoked bit of tm.d8.F and type 10000. Restrict new sends
    // to incoming events. In a DM a reply can also refer to our own sent row.
    static Original original(ClassLoader loader, String chat, long server, boolean sending) throws Exception {
        return original(loader, chat, server, sending, null, null);
    }

    // Derive the expected author from the already admitted reply. The original must
    // independently pass the same exact sender prefix, direction and native @ checks.
    static NativeInbox.Header previewHeader(String self, NativeInbox.Header reply, String chat,
                                            long local, long server, int type, int direction) {
        if (reply == null || !reply.room || !reply.chat.equals(chat) || direction != 0
                || !NativeDirectory.personal(reply.sender, self) || !NativeTarget.person(self)
                || local <= 0 || server <= 0 || local == reply.local || server == reply.server) return null;
        return new NativeInbox.Header(local, server, chat, type, reply.sender);
    }

    // The checked native row can supply its media kind to an owner reply.
    // No content, filename or sender is taken from a quoted preview. Reading
    // bytes still needs an independently accepted, currently authorized event.
    static boolean ownerMediaPreview(NativeInbox.Header reply, String chat, long local, long server,
                                     int direction, String kind) {
        return reply != null && reply.owner && reply.room && reply.chat.equals(chat) && direction == 0
                && local > 0 && local < reply.local && server > 0 && server != reply.server
                && ("image".equals(kind) || "native_gif".equals(kind) || "file".equals(kind) || "video".equals(kind));
    }

    private static Original original(ClassLoader loader, String chat, long server, boolean sending,
                                     String self, NativeInbox.Header reply) throws Exception {
        return original(loader, chat, server, sending, self, reply, true);
    }

    private static Original original(ClassLoader loader, String chat, long server, boolean sending,
                                     String self, NativeInbox.Header reply, boolean mentioned) throws Exception {
        if (server <= 0 || !(NativeTarget.person(chat) || NativeTarget.room(chat))) return null;
        boolean roomPreview = !sending && NativeTarget.room(chat);
        if (roomPreview && reply == null) return null;
        Object store = loader.loadClass("pz0.i0").getField("u1").get(null);
        Object row = loader.loadClass("pz0.h0").getMethod("l", String.class, long.class)
                .invoke(store, chat, server);
        Class<?> message = loader.loadClass(MESSAGE);
        if (!message.isInstance(row) || !chat.equals(message.getMethod("N0").invoke(row))
                || server != (long) message.getMethod("G0").invoke(row)) return null;
        long local = (long) message.getMethod("getMsgId").invoke(row);
        int direction = (int) message.getMethod("C0").invoke(row);
        if (local <= 0 || (direction != 0 && (sending || direction != 1
                || (int) message.getMethod("M0").invoke(row) != 2))) return null;
        if ((loader.loadClass("tm.d8").getField("F").getInt(row) & 4) != 0) return null;
        int type = (int) message.getMethod("getType").invoke(row);
        JSONObject admitted = null;
        if (roomPreview) {
            if (!roomQuoteAllowed(reply.owner, mentioned, direction)) return null;
            // Incoming quoted rows are authenticated by the current event's
            // native @ and exact room/server lookup. Do not trust the display
            // name embedded in the quote card, so an administrator may quote
            // another member's message.
            if (direction == 0) {
                // Resolve the actual sender prefix from the referenced SQLite
                // row. The current reply sender is the administrator, and may
                // differ from the person whose message was quoted.
                NativeInbox.Header source = NativeInbox.quotedSource(loader, self, chat, local, server, type);
                if (source != null) {
                    // Do not run the normal inbox reader here. That reader
                    // intentionally requires the *source* message to @ the
                    // bot, which is unrelated to an administrator quoting an
                    // arbitrary same-room member message. The row, room,
                    // server ID and sender prefix were already authenticated
                    // by quotedSource.
                    admitted = quotedContent(loader, source, row, type, direction);
                }
            }
        }
        String kind = new NativeInbox.Header(local, server, chat, type, null).kind();
        if (kind == null && (type == 47 || type == 49)) kind = Media3240.subtype(loader, row, type);
        if (kind == null) return null;
        if (roomPreview && admitted == null && direction != 1
                && !roomQuoteAllowed(reply.owner, mentioned, direction)) return null;
        String text = null;
        if ("text".equals(kind) && admitted != null) {
            text = NativeInbox.checkedText(admitted.getString("text"));
            if (text == null) return null;
        } else if ("text".equals(kind)) {
            // i06.d1.c strips through the room sender's colon. Remove only
            // its separator newline, preserving user-authored whitespace.
            String body = (String) loader.loadClass("i06.d1").getMethod("c", message).invoke(null, row);
            text = checkedOriginalText(chat, direction, body);
            if (text == null) return null;
        } else if ("quote".equals(kind)) {
            Reply nested = decode(loader, row);
            if (nested == null) return null;
            text = nested.text; // One level only. Never walk a reference chain.
        }
        return new Original(row, local, kind, text, direction == 1);
    }

    private static JSONObject quotedContent(ClassLoader loader, NativeInbox.Header source, Object row,
                                            int type, int direction) throws Exception {
        String kind = source.kind();
        if (kind == null && (type == 47 || type == 49)) kind = Media3240.subtype(loader, row, type);
        if (kind == null) return null;
        JSONObject value = new JSONObject().put("kind", kind);
        if ("text".equals(kind)) {
            String body = (String) loader.loadClass("i06.d1").getMethod("c",
                    loader.loadClass(MESSAGE)).invoke(null, row);
            String text = checkedOriginalText(source.chat, direction, body);
            if (text == null) return null;
            value.put("text", text);
        } else if ("quote".equals(kind)) {
            Reply nested = decode(loader, row);
            if (nested == null) return null;
            value.put("text", nested.text);
        }
        return value;
    }

    static String checkedOriginalText(String chat, int direction, String body) {
        if (direction == 0 && NativeTarget.room(chat)) {
            if (body == null || !body.startsWith("\n")) return null;
            body = body.substring(1);
        }
        return NativeInbox.checkedText(body);
    }

    static JSONObject inbound(ClassLoader loader, String self, NativeInbox.Header h, Object row) throws Exception {
        return inbound(loader, self, h, row, true);
    }

    /**
     * A room quote of an incoming message still needs a real @ mention. The
     * sole no-mention exception is the verified owner quoting a row sent by
     * this bot in the same room.
     */
    static JSONObject inbound(ClassLoader loader, String self, NativeInbox.Header h, Object row,
                              boolean mentioned) throws Exception {
        if (self == null || self.isEmpty() || !self.equals(NativeAccount.current(loader))) return null;
        Reply reply = decode(loader, row);
        if (reply == null || reply.server == h.server) return null;
        Original source;
        try {
            source = original(loader, h.chat, reply.server, false, self, h, mentioned);
        } catch (IOException | ReflectiveOperationException | RuntimeException | LinkageError unavailable) {
            source = null;
        }
        if (!self.equals(NativeAccount.current(loader))) return null;
        // In a room, an unmentioned quote is admitted only for the pinned
        // owner and only when the exact referenced row is outbound from this
        // account. This is independent of the short follow-up window.
        if (h.room && !mentioned && (h.owner == false || source == null || !source.outbound
                || source.local >= h.local)) return null;
        // `outbound` is an in-process attestation used by NativeInbox to mint
        // owner_bot_quote. NativeInbox removes it before the event crosses the
        // phone boundary, so the public Quoted schema remains display-only.
        JSONObject quoted = new JSONObject().put("message_id", Long.toString(reply.server))
                .put("available", source != null).put("kind", source == null ? "unknown" : source.kind)
                .put("outbound", source != null && source.outbound);
        if (source != null && source.text != null) quoted.put("text", source.text);
        return new JSONObject().put("text", reply.text).put("quoted", quoted);
    }

    static boolean roomQuoteAllowed(boolean owner, boolean mentioned, int direction) {
        return direction == 0 ? mentioned : direction == 1 && owner;
    }

    // Input-bar quote builder K0 is independent of the view lifecycle on this
    // build. It populates af5.a from the verified i9 row using WeChat's own
    // author, display-name, body, timestamp, source and message-type logic.
    static Object build(ClassLoader loader, String target, String text, long server, Object row) throws Exception {
        Class<?> component = loader.loadClass("com.tencent.mm.ui.chatting.component.ChattingVoice2TxtComponent");
        Class<?> common = loader.loadClass("ue5.c");
        Method builder = component.getDeclaredMethod("K0", String.class, loader.loadClass(MESSAGE), String.class);
        if (builder.getReturnType() != common) throw new IllegalStateException("quote_builder_changed");
        Object payload = builder.invoke(component.getConstructor().newInstance(), target, row, text);
        Object app = common.getMethod("k").invoke(payload);
        int base = loader.loadClass("yd5.k").getField("d").getInt(app);
        int extension = loader.loadClass("ce5.b").getField("e").getInt(app);
        Class<?> proto = loader.loadClass("com.tencent.mm.protobuf.e");
        Object ref = proto.getMethod("getOrDefault", int.class).invoke(app, extension + 0x4d);
        Class<?> quote = loader.loadClass("af5.a");
        if (!quote.isInstance(ref) || (long) quote.getMethod("q").invoke(ref) != server
                || !target.equals(quote.getMethod("l").invoke(ref))
                || (int) proto.getMethod("getInteger", int.class).invoke(app, base + 6) != SUBTYPE
                || !text.equals(proto.getMethod("getString", int.class).invoke(app, base + 2))) {
            throw new IllegalStateException("quote_payload_changed");
        }
        return payload;
    }

    // pu.v0 reconstructs gv.a via pu.t0 before pu.u0 constructs gv.d.
    // Only the wrapper changes. The destination, original payload instance
    // and absent extension must still belong to this exact native request.
    static boolean sameRequest(Class<?> base, Class<?> params, Object wrapped,
                               String target, Object payload) throws ReflectiveOperationException {
        return params.isInstance(wrapped) && payload != null && target.equals(base.getField("a").get(wrapped))
                && base.getField("b").get(wrapped) == payload && base.getField("c").get(wrapped) == null;
    }

    static void send(NativeJob job) throws Exception {
        if (Looper.myLooper() == Looper.getMainLooper()) throw new IllegalStateException("worker_only");
        if (!"quote".equals(job.kind) || job.file != null || NativeInbox.checkedText(job.text) == null) {
            throw new IllegalArgumentException("invalid_quote");
        }
        job.check();
        ClassLoader loader = job.loader;
        Original original = original(loader, job.target, job.quoteMessageId, true);
        if (original == null) throw new IllegalStateException("quote_unavailable");
        Object payload = build(loader, job.target, job.text, job.quoteMessageId, original.row);
        Class<?> params = loader.loadClass("gv.a");
        Object request = params.getConstructor(String.class, loader.loadClass("ue5.c"), byte[].class)
                .newInstance(job.target, payload, null);
        Class<?> base = loader.loadClass("tu.a");
        if (!job.target.equals(base.getField("a").get(request)) || payload != base.getField("b").get(request)) {
            throw new IllegalStateException("quote_arguments_changed");
        }
        // Registered subtype 57 factory (pu.l1 / pu.u0). k0.N may return a
        // null local ID on the asynchronous branch. Retain the actual task.
        Object service = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("qu.h0"));
        Class<?> sender = loader.loadClass("pu.h");
        Object task = sender.getMethod("ik", base).invoke(service, request);
        Class<?> quote = loader.loadClass("gv.d");
        Method send = sender.getDeclaredMethod("Ak", loader.loadClass("kv3.h0"));
        Method snapshot = loader.loadClass("uv.l").getDeclaredMethod("n");
        Class<?> talker = loader.loadClass("com.tencent.mm.plugin.msg.MsgIdTalker");
        Field pair = MediaHandoff.field(loader.loadClass("kv3.o0"), "g", talker);
        Field target = MediaHandoff.field(talker, "e", String.class);
        Field id = MediaHandoff.field(talker, "d", long.class);
        if (!quote.isInstance(task) || !sameRequest(base, params, MediaHandoff.field(quote, "t", params).get(task),
                job.target, payload)
                || snapshot.getReturnType() != pair.getDeclaringClass() || send.getReturnType() != void.class) {
            throw new IllegalStateException("quote_binding_changed");
        }
        Original current = original(loader, job.target, job.quoteMessageId, true);
        if (current == null || current.local != original.local || !current.kind.equals(original.kind)
                || !java.util.Objects.equals(current.text, original.text)) throw new IllegalStateException("quote_changed");
        job.check();
        MediaHandoff.submit(job, snapshot, call -> {
            if (call.thisObject != task || call.getResult() == null) return 0;
            Object identity = pair.get(call.getResult());
            return identity != null && job.target.equals(target.get(identity)) ? id.getLong(identity) : 0;
        }, send, service, task);
    }
}
