package cc.nanci.hermes.m1.adapter;

import android.util.Log;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Objects;
import java.util.concurrent.atomic.AtomicBoolean;
import org.json.JSONObject;

/** Not part of the regular APK. No network, writes, payload logging or changes to the poll cursor. */
final class ReceiptInspection {
    private static final AtomicBoolean DONE = new AtomicBoolean();
    static final String HEADER = "SELECT msgSvrId,type FROM message WHERE msgId=? AND isSend=0 AND talker=? LIMIT 1";

    static boolean matches(long local, long server, String owner, String expected) throws Exception {
        if (server <= 0 || local <= 0 || !NativeTarget.person(owner)) return false;
        String data = local + "\n" + server + "\n" + owner;
        return NativeReceipt.hex(MessageDigest.getInstance("SHA-256")
                .digest(data.getBytes(StandardCharsets.UTF_8))).equals(expected);
    }

    static void once(ClassLoader loader, String self, String owner, String slots, long expires) {
        long now = System.currentTimeMillis();
        if (owner == null || now > expires || expires - now > 1800000L || !DONE.compareAndSet(false, true)) return;
        int sequence = 0;
        for (String slot : slots.split(";")) {
            if (++sequence > 8 || Thread.currentThread().isInterrupted()) return;
            StringBuilder out = new StringBuilder("sample=").append(sequence);
            try {
                String[] parts = slot.split(":");
                long local = Long.parseLong(parts[0]);
                long[] header = CurrentStore.read(loader, self, HEADER, new String[]{parts[0], owner},
                        r -> r.next() ? new long[]{r.number(0), r.number(1)} : null);
                if (header == null || !matches(local, header[0], owner, parts[2])) continue;
                JSONObject task = new JSONObject().put("local_id", local).put("target", owner)
                        .put("sender_id", owner).put("message_id", Long.toString(header[0]));
                out.append(" type=").append(header[1]);
                String kind = parts[1];
                if ("quote".equals(kind)) {
                    Object row = IncomingMedia.verifiedRow(loader,
                            new NativeInbox.Header(local, header[0], owner, header[1], owner));
                    NativeQuote.Reply ref = NativeQuote.decode(loader, row);
                    if (ref == null) continue;
                    task.put("quoted_message_id", Long.toString(ref.server));
                    kind = "file";
                }
                IncomingMedia.Verified v = IncomingMedia.verify(loader, self, task, kind);
                v.recheck();
                out.append(" verified=").append(v.header.type);
                if ("file".equals(kind)) document(v, out);
                else if ("native_gif".equals(kind)) sticker(v, out);
                // Exercise the exact consumer path down to EOF, including
                // the final digest and grant recheck. No bytes leave the app.
                task.put("kind", kind).put("start_download", false);
                try (IncomingMedia media = IncomingMedia.open(loader, self, task, null)) {
                    if (media.size > 2 * 1024 * 1024L) {
                        out.append(" above_audit_limit");
                    } else {
                        byte[] buffer = new byte[32768];
                        for (long remaining = media.size; remaining > 0;) {
                            int amount = (int) Math.min(remaining, buffer.length);
                            media.read(buffer, amount);
                            remaining -= amount;
                        }
                        media.complete();
                        out.append(" complete=").append(media.size).append(" mime=").append(media.mime);
                    }
                }
            } catch (Exception | LinkageError problem) {
                failure(out, problem);
            }
            Log.i("HermesReceipt", out.toString());
        }
        Log.i("HermesReceipt", "done");
    }

    static void failure(StringBuilder out, Throwable problem) {
        out.append(" failure=").append(problem.getClass().getSimpleName());
        if (problem instanceof IncomingMedia.Missing missing) out.append('/').append(missing.state);
        for (StackTraceElement at : problem.getStackTrace()) {
            if (at.getClassName().startsWith("cc.nanci.hermes.m1.adapter.")) {
                out.append(" at=").append(at.getFileName()).append(':').append(at.getLineNumber());
                break;
            }
        }
    }

    private static void document(IncomingMedia.Verified v, StringBuilder out) throws Exception {
        ClassLoader loader = v.login.loader;
        Class<?> payload = loader.loadClass("oz0.r");
        Object app = NativeReceipt.appMessage(loader, v.row);
        if (app == null) { out.append(" no_app"); return; }
        String name = (String) payload.getField("f").get(app);
        long size = payload.getField("m").getLong(app);
        String id = NativeDownload.mediaId(payload, app);
        String primary = (String) payload.getField("q").get(app);
        String alternate = (String) payload.getField("M").get(app);
        String ext = (String) payload.getField("p").get(app);
        String raw = (String) loader.loadClass("com.tencent.mm.storage.i9").getMethod("j").invoke(v.row);
        Object parsed = raw == null || raw.length() > 524288 ? null : payload.getMethod("v", String.class).invoke(null, raw);
        out.append(" subtype=").append(payload.getField("i").getInt(app)).append(" size=").append(size)
                .append(" nameOk=").append(Media3240.filename(name))
                .append(" qlen=").append(primary == null ? -1 : primary.length())
                .append(" altLen=").append(alternate == null ? -1 : alternate.length())
                .append(" idOk=").append(id != null)
                .append(" extOk=").append(ext == null || ext.isEmpty() || Media3240.filename(ext))
                .append(" md5=").append(GalleryGif.validKey((String) payload.getField("u").get(app)))
                .append(" parsed=").append(parsed != null);
        if (parsed != null) {
            out.append(" rawType=").append(payload.getField("i").getInt(parsed))
                    .append(" rawSize=").append(payload.getField("m").getLong(parsed))
                    .append(" rawNameSame=").append(Objects.equals(name, payload.getMethod("n").invoke(parsed)))
                    .append(" rawIdSame=").append(Objects.equals(id, NativeDownload.mediaId(payload, parsed)));
        }
        Object migration = loader.loadClass("pz0.t").getField("t1").get(null);
        boolean scoped = (boolean) loader.loadClass("pz0.s").getMethod("a", String.class).invoke(migration,"appattach");
        out.append(" scoped=").append(scoped);
        Class<?> f = loader.loadClass("tm.s");
        Object local = loader.loadClass("com.tencent.mm.pluginsdk.model.app.d").getConstructor().newInstance();
        f.getField("field_msgInfoId").setLong(local, v.header.local);
        f.getField("field_msgInfoTalker").set(local, v.header.chat);
        Object store = loader.loadClass("com.tencent.mm.pluginsdk.model.app.u5").getMethod("Rj").invoke(null);
        boolean found = (boolean) loader.loadClass("el5.n0").getMethod("get", loader.loadClass("el5.f0"), String[].class)
                .invoke(store, local, scoped ? new String[]{"msgInfoId","msgInfoTalker"} : new String[]{"msgInfoId"});
        out.append(" local=");
        if (found) record(v, out, f, local, id, size);
        else out.append("empty");
        out.append(" index=");
        Object matching = id == null ? null : NativeDownload.byMediaId(loader, id);
        if (matching != null) record(v, out, f, matching, id, size);
        else out.append("empty");
        // The caller will pass only this exact verified event to open().
    }

    private static void record(IncomingMedia.Verified v, StringBuilder out, Class<?> f, Object row,
                               String id, long size) throws Exception {
        String chat = (String) f.getField("field_msgInfoTalker").get(row);
        String path = (String) f.getField("field_fileFullPath").get(row);
        boolean under = Media3240.documentPath(v.login, path);
        out.append("sameRow:").append(v.header.local == f.getField("field_msgInfoId").getLong(row))
                .append(",chat:").append(v.header.chat.equals(chat) ? "same" : chat == null || chat.isEmpty() ? "unset" : "different")
                .append(",id:").append(Objects.equals(id, f.getField("field_mediaSvrId").get(row)))
                .append(",upload:").append(f.getField("field_isUpload").getBoolean(row));
        for (String field : new String[]{"type","status","totalLen","offset","netTimes"})
            out.append(',').append(field).append(':').append(f.getField("field_" + field).getLong(row));
        out.append(",path:").append(path == null || path.isEmpty() ? "empty" : under ? "accepted" : "outside")
                .append(",len:").append(under && v.header.chat.equals(chat) ? Media3240.length(v.login.loader, path) : -1)
                .append(",fresh:").append(NativeDownload.freshFor(f, v.header, row, id, size));
    }

    private static void sticker(IncomingMedia.Verified v, StringBuilder out) throws Exception {
        ClassLoader loader = v.login.loader;
        String key = v.header.type == 47 ? GalleryGif.resourceKey(loader, v.row)
                : (String) loader.loadClass("oz0.r").getField("r").get(NativeReceipt.appMessage(loader, v.row));
        if (!GalleryGif.validKey(key)) { out.append(" no_key"); return; }
        Object info = loader.loadClass("db2.h").getMethod("N", String.class).invoke(Media3240.manager(loader), key);
        if (info == null) { out.append(" cold"); return; }
        Class<?> c = loader.loadClass("com.tencent.mm.storage.emotion.EmojiInfo");
        String path = (String) c.getMethod("c1").invoke(info);
        boolean under = Media3240.under(path, Media3240.root(loader, "emoji"));
        out.append(" stickerKeyMatches=").append(key.equalsIgnoreCase((String)c.getMethod("getMd5").invoke(info)))
                .append(" wrapped=").append(((int)c.getMethod("a2").invoke(info) & 1) != 0)
                .append(" inCache=").append(under).append(" length=").append(under ? Media3240.length(loader,path) : -1);
    }
}
