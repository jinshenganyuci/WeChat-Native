package cc.nanci.hermes.m1.adapter;

import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import cc.nanci.hermes.m1.adapter.IncomingMedia.Missing;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;

/**
 * 3240 only. Called with a verified inbound row. Only the initial download grant can submit.
 * Submit at most once, using WeChat's own queues and policy checks. No URLs, paths or keys
 * come from the caller. An ambiguous submit is never grounds to submit again.
 */
final class NativeDownload {
    private static final String MESSAGE = "com.tencent.mm.storage.i9";
    private static final String APP = "com.tencent.mm.pluginsdk.model.app.";
    private static final String MODEL = "com.tencent.mm.modelbase.";
    private static final String IMAGE = ".msg.img.$";

    private NativeDownload() {}

    // Mirrors y71.s0.H for normal-quality images (compressType 0). Before a transfer
    // starts, the image table's totalLen is often zero. The native metadata must give
    // a positive, bounded length for the selected representation.
    static boolean imageSize(Map<?, ?> meta, int total) throws Missing {
        if (meta == null || total < 0) return false;
        boolean tp = present(meta.get(IMAGE + "tpurl"));
        if (!tp && !present(meta.get(IMAGE + "cdnmidimgurl"))) return false;
        long bytes = length(meta.get(IMAGE + (tp ? "tplength" : "length")));
        if (bytes <= 0 || (total != 0 && total != bytes)) return false;
        Object alternative = meta.get(IMAGE + "hevc_mid_size");
        return alternative == null || "".equals(alternative) || length(alternative) >= 0;
    }

    private static boolean present(Object value) {
        return value instanceof String text && !text.isEmpty();
    }

    private static long length(Object value) throws Missing {
        if (!(value instanceof String text) || !text.matches("[0-9]{1,18}")) return -1;
        long size = Long.parseLong(text);
        if (size > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
        return size;
    }

    // y71.l0 stores this sentinel in bigImgPath until y71.s0 materializes the image.
    // Accept only the exact server ID on this row. Never pass it to the VFS.
    static boolean imageLocator(String value, long server) {
        return server > 0 && (("SERVERID://" + server).equals(value) || Media3240.filename(value));
    }

    static boolean image(IncomingMedia.Verified media, Object image, boolean first)
            throws Exception {
        CurrentStore.Login login = media.login;
        NativeInbox.Header h = media.header;
        Object row = media.row;
        ClassLoader loader = login.loader;
        Class<?> info = loader.loadClass("y71.a0");
        long imageId = info.getField("a").getLong(image);
        if (imageId <= 0 || !h.chat.equals(info.getField("m").get(image))
                || info.getField("p").getInt(image) != 0
                || !imageLocator((String) info.getField("e").get(image), h.server)) return false;
        if (info.getField("c").getInt(image) != 0) return true;
        String xml = (String) info.getField("t").get(image);
        if (xml == null || xml.isEmpty() || xml.length() > 512 * 1024) return false;
        Map<?, ?> meta = (Map<?, ?>) loader.loadClass("com.tencent.mm.sdk.platformtools.la")
                .getMethod("d", String.class, String.class, String.class).invoke(null, xml, "msg", null);
        if (!imageSize(meta, info.getField("d").getInt(image))) return false;

        Class<?> pair = loader.loadClass("com.tencent.mm.plugin.msg.MsgIdTalker");
        Object key = loader.loadClass("et3.o1").getMethod("a", loader.loadClass(MESSAGE)).invoke(null, row);
        if (key == null || pair.getField("d").getLong(key) != h.local
                || !h.chat.equals(pair.getMethod("a").invoke(key))) return false;
        Class<?> listener = loader.loadClass("pb0.w");
        // WeChat owns completion. The next fetch re-reads the matching database record
        // and actual bytes rather than trusting an asynchronous success callback.
        Object observer = !first ? null : Proxy.newProxyInstance(loader, new Class<?>[]{listener}, (proxy, method, args) ->
                switch (method.getName()) {
                    case "hashCode" -> System.identityHashCode(proxy);
                    case "equals" -> proxy == args[0];
                    case "toString" -> "ImageTransferObserver";
                    default -> null; // pb0.w.d, n, o all return void.
                });
        Class<?> queue = loader.loadClass("y71.j");
        Method active = queue.getMethod("h", long.class, pair, int.class);
        Method add = queue.getMethod("c", long.class, pair, int.class, Object.class, int.class, listener);
        Object service = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("pb0.y"));
        Method downloads = loader.loadClass("ob0.e").getMethod("Yj");

        if (first) media.recheck();
        // The download service's queue is owned by the main looper. Only query/enqueue
        // there. No IPC, database scans, waiting or streaming on the host UI thread.
        Handler main = new Handler(Looper.getMainLooper());
        long until = SystemClock.elapsedRealtime() + 1500;
        FutureTask<Boolean> dispatch = new FutureTask<>(() -> {
            if (!login.valid() || SystemClock.elapsedRealtime() >= until) return false;
            Object manager = downloads.invoke(service);
            if ((boolean) active.invoke(manager, imageId, key, 0)
                    || (boolean) active.invoke(manager, imageId, key, 1)) return true;
            if (!first || !login.valid() || SystemClock.elapsedRealtime() >= until) return false;
            return (boolean) add.invoke(manager, imageId, key, 0, row, 0x7f080737, observer);
        });
        if (!main.post(dispatch)) return false;
        try {
            return dispatch.get(1500, TimeUnit.MILLISECONDS);
        } finally {
            main.removeCallbacks(dispatch);
            dispatch.cancel(false);
        }
    }

    // k0.e resolves by attachment id before its local message fallback. A
    // matching name and size alone never establish ownership of an entry.
    static String attachmentId(String id, String fallback) {
        if (id == null || id.isEmpty()) {
            if (fallback == null || fallback.isEmpty() || fallback.length() > 4096) return null;
            id = Integer.toString(fallback.hashCode());
        }
        return id.matches("[A-Za-z0-9_+.=@:-]{1,512}") ? id : null;
    }

    // The original event and a later quote have independent daemon grants.
    // Coalesce grants for the same verified original while its queue state
    // has not yet reached appattach. No file paths, XML or content are kept.
    static final class Submissions {
        private final Map<String, Long> active = new LinkedHashMap<>();

        synchronized boolean claim(String account, NativeInbox.Header h, long now) {
            String key = account + "/" + h.chat + "/" + h.local + "/" + h.server;
            active.entrySet().removeIf(e -> now - e.getValue() >= 30000);
            if (active.containsKey(key) || active.size() >= 256) return false;
            active.put(key, now);
            return true;
        }

        synchronized void refused(String account, NativeInbox.Header h) {
            active.remove(account + "/" + h.chat + "/" + h.local + "/" + h.server);
        }
    }

    private static final Submissions DOCUMENTS = new Submissions();

    static synchronized void document(IncomingMedia.Verified media, Object app, String name, long size) throws Exception {
        CurrentStore.Login login = media.login;
        NativeInbox.Header h = media.header;
        Object row = media.row;
        ClassLoader loader = login.loader;
        Class<?> payload = loader.loadClass("oz0.r");
        Class<?> message = loader.loadClass(MESSAGE);
        // k0.Y parses j() (unstripped content). Refuse a different interpretation.
        String content = (String) message.getMethod("j").invoke(row);
        if (content == null || content.length() > 512 * 1024) throw new Missing("unavailable");
        Object raw = payload.getMethod("v", String.class).invoke(null, content);
        if (raw == null || payload.getField("i").getInt(raw) != 6
                || size != payload.getField("m").getLong(raw) || !name.equals(payload.getMethod("n").invoke(raw)))
            throw new Missing("unavailable");
        String ext = (String) payload.getField("p").get(raw);
        if (present(ext) && !Media3240.filename(ext)) throw new Missing("unavailable");
        String id = mediaId(payload, app);
        if (id == null || !id.equals(mediaId(payload, raw))) throw new Missing("unavailable");
        Class<?> logic = loader.loadClass(APP + "k0");
        Method init = logic.getMethod("Y", String.class, message);
        Class<?> scene = loader.loadClass("q54.l0");
        Class<?> callback = loader.loadClass(MODEL + "v0");
        Method enqueue = loader.loadClass(MODEL + "t1").getMethod("g", loader.loadClass(MODEL + "o1"));
        Object network = loader.loadClass("o61.i9").getMethod("e").invoke(null);
        // WeChat may already have allocated the incoming row without starting
        // a transfer. Never initialize twice. Both indexes and the selected
        // download must identify this exact fresh, untouched destination.
        media.recheck();
        Object created = Media3240.attachment(loader, h.chat, h.local, false);
        Object indexed = byMediaId(loader, id);
        if (created == null) {
            if (indexed != null || occupiedRow(loader, id) || !login.valid())
                throw new Missing("unavailable");
            // Use the native initializer including its signature checks and
            // destination allocation. A native refusal is final.
            if (!(boolean) init.invoke(null, id, row) || !login.valid()) throw new Missing("unavailable");
            created = Media3240.attachment(loader, h.chat, h.local, false);
        }
        String path = destination(login, h, created, id, size);
        if (path == null) throw new Missing("pending");
        if (indexed != null && !path.equals(destination(login, h, indexed, id, size)))
            throw new Missing("unavailable");
        Object download = scene.getConstructor(long.class, String.class, String.class, callback)
                .newInstance(h.local, h.chat, id, null);
        // The constructor can fall back to media ID. Validate the object it actually
        // selected before it can reach the network queue.
        Object selected = field(scene, "g", download);
        if (!Long.valueOf(h.local).equals(field(scene, "m", download))
                || !h.chat.equals(field(scene, "n", download))
                || !path.equals(destination(login, h, selected, id, size))) throw new Missing("unavailable");
        media.recheck();
        if (!DOCUMENTS.claim(login.user, h, SystemClock.elapsedRealtime())) throw new Missing("pending");
        if (Boolean.FALSE.equals(enqueue.invoke(network, download))) {
            DOCUMENTS.refused(login.user, h);
            throw new Missing("unavailable");
        }
    }

    private static Object field(Class<?> owner, String name, Object instance) throws Exception {
        Field f = owner.getDeclaredField(name);
        f.setAccessible(true);
        return f.get(instance);
    }

    static String mediaId(Class<?> payload, Object app) throws Exception {
        return attachmentId((String) payload.getField("q").get(app), (String) payload.getField("M").get(app));
    }

    // Do not use k0.h/e.I1 as probes. They may migrate a file even on a lookup.
    // This only locates a candidate. The caller must verify chat, message and contents.
    static Object byMediaId(ClassLoader loader, String id) throws Exception {
        Object store = loader.loadClass(APP + "u5").getMethod("Rj").invoke(null);
        Object candidate = loader.loadClass(APP + "d").getConstructor().newInstance();
        Field server = loader.loadClass("tm.s").getField("field_mediaSvrId");
        server.set(candidate, id);
        boolean found = (boolean) loader.loadClass("el5.n0")
                .getMethod("get", loader.loadClass("el5.f0"), String[].class)
                .invoke(store, candidate, new String[]{"mediaSvrId"});
        if (!found) return null;
        if (!id.equals(server.get(candidate))) throw new Missing("unavailable");
        return candidate;
    }

    // k0.Y tries a numeric attachment ID as a table row ID before the normal
    // media lookup. Never let a new download bind to an unrelated numbered row.
    private static boolean occupiedRow(ClassLoader loader, String id) throws Exception {
        long numeric;
        try { numeric = Long.parseLong(id); } catch (NumberFormatException nonNumeric) { return false; }
        if (numeric <= 0) return false;
        Object store = loader.loadClass(APP + "u5").getMethod("Rj").invoke(null);
        Object candidate = loader.loadClass(APP + "d").getConstructor().newInstance();
        return (boolean) loader.loadClass("el5.n0").getMethod("get", long.class, loader.loadClass("el5.f0"))
                .invoke(store, numeric, candidate);
    }

    private static String destination(CurrentStore.Login login, NativeInbox.Header h, Object record,
                                      String id, long size) throws Exception {
        Class<?> f = login.loader.loadClass("tm.s");
        if (!freshFor(f, h, record, id, size)) return null;
        String path = (String) f.getField("field_fileFullPath").get(record);
        if (!Media3240.documentPath(login, path) || ((boolean) login.loader.loadClass("com.tencent.mm.vfs.d7")
                .getMethod("j", String.class).invoke(null, path) && Media3240.length(login.loader, path) != 0))
            return null;
        return path;
    }

    static boolean freshFor(Class<?> f, NativeInbox.Header h, Object record, String id, long size) throws Exception {
        if (record == null || id == null || !h.chat.equals(f.getField("field_msgInfoTalker").get(record))
                || h.local != f.getField("field_msgInfoId").getLong(record)
                || !id.equals(f.getField("field_mediaSvrId").get(record))
                || f.getField("field_isUpload").getBoolean(record)
                || f.getField("field_type").getLong(record) != 6) return false;
        return fresh(size, f.getField("field_totalLen").getLong(record),
                f.getField("field_status").getLong(record), f.getField("field_offset").getLong(record),
                f.getField("field_netTimes").getLong(record));
    }

    static boolean fresh(long expected, long size, long status, long offset, long attempts) {
        return expected > 0 && expected <= NativeJob.MAX_MEDIA_BYTES && expected == size
                && status == 101 && offset == 0 && attempts == 0;
    }
}
