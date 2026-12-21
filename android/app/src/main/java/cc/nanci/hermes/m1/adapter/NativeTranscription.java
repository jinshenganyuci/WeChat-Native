package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.adapter.IncomingMedia.Missing;

/** WeChat 8.0.81/3240. Read only completed VoiceTransText records, never partial UI callbacks. */
final class NativeTranscription {
    private NativeTranscription() {}

    static String read(CurrentStore.Login login, NativeInbox.Header h, Object row, boolean first) throws Exception {
        ClassLoader loader = login.loader;
        Class<?> message = loader.loadClass("com.tencent.mm.storage.i9");
        // fw.p0.Sj(row) delegates to B0() in 3240. Never take a caller-provided file name.
        String name = (String) message.getMethod("B0").invoke(row);
        if (h.type != 34 || name == null || !name.matches("[A-Za-z0-9_-]{1,128}"))
            throw new Missing("unavailable");
        Object store = loader.loadClass("j91.w0").getMethod("Sj").invoke(null);
        var find = loader.loadClass("com.tencent.mm.storage.tb").getMethod("x1", String.class);
        String text = completed(find.invoke(store, name), h.local, name);
        if (text != null || !first) return text;

        // A committed one-shot grant permits a single publish. Wait briefly for WeChat's
        // own incoming voice download, without occupying its UI or changing its queues.
        Object voices = loader.loadClass("j91.w0").getMethod("Yj").invoke(null);
        var lookup = loader.loadClass("j91.n1").getMethod("E1", String.class);
        // Bound to 2.4 s inside the 4 s client timeout. No sleep on a ready voice.
        long deadline = android.os.SystemClock.elapsedRealtime() + 2400;
        for (int delay = 100; !ready(lookup.invoke(voices, name), h, name); delay = Math.min(500, delay + 100)) {
            long remaining = deadline - android.os.SystemClock.elapsedRealtime();
            if (remaining <= 0 || !login.valid()) throw new Missing("unavailable");
            Thread.sleep(Math.min(remaining, delay));
        }
        Object event = loader.loadClass("com.tencent.mm.autogen.events.ExtTranslateVoiceEvent")
                .getConstructor().newInstance();
        configure(event.getClass().getField("g").get(event), h, name);
        IncomingMedia.recheck(login, h, "voice");
        if (!name.equals(message.getMethod("B0").invoke(IncomingMedia.verifiedRow(loader, h)))
                || !login.valid()) throw new Missing("unavailable");
        // ks4.c dispatches on WeChat's own looper and writes the completed result before
        // invoking the UI callback. This worker never waits for a callback or retains a chat.
        text = completed(find.invoke(store, name), h.local, name);
        if (text != null) return text;
        if (!login.valid() || Thread.currentThread().isInterrupted()
                || !Boolean.TRUE.equals(event.getClass().getMethod("e").invoke(event)))
            throw new Missing("unavailable");
        return null;
    }

    static String completed(Object saved, long local, String name) throws Exception {
        if (saved == null) return null;
        Class<?> type = saved.getClass();
        // tb.x1 returns a blank sb even when the cursor contains no row.
        String text = (String) type.getField("field_content").get(saved);
        long id = type.getField("field_msgId").getLong(saved);
        String key = (String) type.getField("field_cmsgId").get(saved);
        boolean empty = text == null || text.isEmpty();
        if (empty && id == 0 && (key == null || key.isEmpty())) return null;
        if (local != id || !name.equals(key)) throw new Missing("unavailable");
        return empty ? null : IncomingMedia.validateTranscript(text);
    }

    static boolean ready(Object voice, NativeInbox.Header h, String name) throws Exception {
        if (voice == null) return false;
        Class<?> type = voice.getClass();
        // A partially downloaded row can still lack the final sender and local id.
        // No action is possible until every identity check below succeeds.
        if (type.getField("i").getInt(voice) != 99 || type.getField("h").getInt(voice) <= 0) return false;
        if (!name.equals(type.getField("b").get(voice)) || !h.chat.equals(type.getField("c").get(voice))
                || !h.chat.equals(type.getField("x").get(voice)) || !h.sender.equals(type.getField("n").get(voice))
                || h.server != type.getField("e").getLong(voice) || h.local != type.getField("m").getLong(voice))
            throw new Missing("unavailable");
        return true;
    }

    static void configure(Object request, NativeInbox.Header h, String name) throws Exception {
        Class<?> type = request.getClass();
        type.getField("a").set(request, name);
        type.getField("b").set(request, Long.toString(h.local));
        type.getField("c").setInt(request, 0); // start only. Never cancel or clear WeChat's cache.
        type.getField("d").setInt(request, 1); // persist the native final result
        type.getField("e").set(request, (Runnable) () -> {});
        type.getField("f").setInt(request, h.room ? 2 : 1);
        type.getField("g").set(request, h.chat);
        type.getField("h").setInt(request, 0);
        type.getField("i").setLong(request, 0L);
    }
}
