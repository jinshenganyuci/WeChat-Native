package cc.nanci.hermes.m1.adapter;

import android.media.MediaExtractor;
import android.media.MediaFormat;
import cc.nanci.hermes.m1.adapter.IncomingMedia.Missing;
import cc.nanci.hermes.m1.adapter.IncomingMedia.Source;
import java.io.DataInputStream;
import java.io.EOFException;
import java.io.FileDescriptor;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InterruptedIOException;
import java.lang.reflect.Field;
import java.lang.reflect.Method;

/** WeChat arm64 3240 gallery video. All lookups are bound to the native message. */
final class NativeVideo {
    private static final String MSG = "com.tencent.mm.storage.i9";
    private static final String LOGIC = "f91.b2";
    private static final String INFO = "f91.u1";
    private static final int NEW = 111, FAILED = 198, COMPLETE = 199;

    private NativeVideo() {}

    // The daemon validates MP4 sample tables and AVC access units. Independently
    // verify the container here before handing the cached original to WeChat.
    static void checkHeader(DataInputStream in, long size) throws IOException {
        if (size > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
        if (size <= 0) throw new Missing("unavailable");
        long box = Integer.toUnsignedLong(in.readInt());
        if (in.readInt() != 0x66747970) throw new Missing("unavailable"); // ftyp
        int header = box == 1 ? 16 : 8;
        if (box == 1) box = in.readLong();
        if (box > size || box < header + 8 || (box & 3) != 0)
            throw new Missing("unavailable");
        boolean mp4 = false;
        long remaining = box - header;
        byte[] words = new byte[(int) Math.min(remaining, 32 * 1024)];
        for (long at = 0; at < remaining;) {
            if (Thread.currentThread().isInterrupted()) throw new InterruptedIOException();
            int count = (int) Math.min(words.length, remaining - at);
            in.readFully(words, 0, count);
            for (int off = 0; off < count; off += 4) {
                if (at == 0 && off == 4) continue; // minor version
                int brand = ((words[off] & 255) << 24) | ((words[off + 1] & 255) << 16)
                        | ((words[off + 2] & 255) << 8) | (words[off + 3] & 255);
                if (brand == 0x71742020) throw new Missing("unavailable"); // QuickTime MOV
                if (brand == 0x69736f6d || (brand >= 0x69736f32 && brand <= 0x69736f39)
                        || brand == 0x61766331 || brand == 0x6d703431 || brand == 0x6d703432
                        || brand == 0x4d345620 || brand == 0x4d534e56) mp4 = true;
            }
            at += count;
        }
        if (!mp4) throw new Missing("unavailable");
    }

    // lk0.s3.h delegates to d9.V1. VideoSendElement.d carries rounded seconds
    // despite its toString label. Clamp positive sub-second values because
    // sk0.y0.C checks for a positive duration during message setup.
    static int durationSeconds(long microseconds) throws IOException {
        if (microseconds <= 0) throw new NativeJob.UnsupportedMedia("video_duration");
        long rounded = microseconds / 1_000_000;
        if (microseconds % 1_000_000 >= 500_000) rounded++;
        if (rounded > Integer.MAX_VALUE) throw new NativeJob.UnsupportedMedia("video_duration");
        return (int) Math.max(1, rounded);
    }

    private static int inspect(NativeJob job) throws IOException {
        try (FileInputStream file = new FileInputStream(job.file)) {
            long size = file.getChannel().size();
            try {
                checkHeader(new DataInputStream(file), size);
            } catch (Missing invalid) {
                if ("too_large".equals(invalid.state)) throw invalid;
                throw new NativeJob.UnsupportedMedia("video_container");
            } catch (EOFException invalid) {
                if (file.getChannel().size() != size) throw invalid;
                throw new NativeJob.UnsupportedMedia("video_container");
            }
            FileDescriptor descriptor = file.getFD();
            MediaExtractor media = new MediaExtractor();
            try {
                try {
                    media.setDataSource(descriptor, 0, size);
                } catch (IllegalArgumentException invalid) {
                    throw new NativeJob.UnsupportedMedia("video_extractor");
                } catch (IOException unreadable) {
                    // A cached file can disappear or change during inspection.
                    if (!job.file.isFile() || job.file.length() != size) throw unreadable;
                    throw new NativeJob.UnsupportedMedia("video_extractor");
                }
                int seconds = 0;
                for (int i = 0; i < media.getTrackCount(); i++) {
                    MediaFormat format = media.getTrackFormat(i);
                    String mime = format.getString(MediaFormat.KEY_MIME);
                    if (mime == null || !mime.startsWith("video/")) continue;
                    if (seconds != 0 || !"video/avc".equals(mime)
                            || format.getInteger(MediaFormat.KEY_WIDTH, 0) <= 0
                            || format.getInteger(MediaFormat.KEY_HEIGHT, 0) <= 0)
                        throw new NativeJob.UnsupportedMedia("video_track");
                    seconds = durationSeconds(format.getLong(MediaFormat.KEY_DURATION, 0L));
                }
                if (seconds == 0) throw new NativeJob.UnsupportedMedia("video_missing");
                return seconds;
            } finally {
                media.release();
            }
        }
    }

    static void checkGalleryDuration(int seconds, int limit) throws NativeJob.UnsupportedMedia {
        if (limit > 0 && seconds > limit) throw new NativeJob.UnsupportedMedia("video_duration_wechat");
    }

    private static void checkGalleryDuration(ClassLoader loader, int seconds) throws Exception {
        // AlbumPreviewUI.z8 compares rounded seconds with zp.a.a() in the C2C
        // gallery. Read the current value from WeChat before constructing a send task.
        Class<?> config = loader.loadClass("zp.a");
        Method max = config.getMethod("a");
        Field singleton = config.getField("a");
        if (max.getReturnType() != int.class || singleton.getType() != config)
            throw new IOException("video_binding_changed");
        checkGalleryDuration(seconds, (int) max.invoke(singleton.get(null)));
    }

    static void send(NativeJob job) throws Exception {
        String path = MediaHandoff.source(job, "video");
        int seconds = inspect(job);
        job.check();
        ClassLoader loader = job.loader;
        checkGalleryDuration(loader, seconds);
        // The gallery uses f91.a2 to allocate a fresh, account-native file name.
        // Mask 0x64 supplies the default thumbnail/cross-data/forward-info. The
        // original path belongs to the module cache; WeChat owns any transcoding.
        String key = (String) loader.loadClass("f91.a2").getMethod("a", String.class).invoke(null, job.target);
        if (!validKey(key)) throw new IOException("video_key");
        Class<?> elementClass = loader.loadClass("lk0.a3");
        Object element = elementClass.getConstructor(String.class, String.class, String.class,
                        boolean.class, int.class, loader.loadClass("lk0.x2"), loader.loadClass("o61.l7"),
                        int.class, loader.loadClass("kotlin.jvm.internal.j"))
                .newInstance(key, path, null, false, seconds, null, null, 0x64, null);
        Class<?> from = loader.loadClass("lk0.p3"), extra = loader.loadClass("lk0.o3");
        Object gallery = extra.getConstructor(from).newInstance(from.getField("f").get(null));
        Class<?> params = loader.loadClass("lk0.n3");
        Object request = params.getConstructor(String.class, elementClass, boolean.class, extra)
                .newInstance(job.target, element, false, gallery);
        if (!job.target.equals(params.getField("a").get(request)) || params.getField("b").get(request) != element
                || params.getField("c").getBoolean(request) || !path.equals(elementClass.getField("a").get(element))
                || elementClass.getField("c").getBoolean(element)
                || elementClass.getField("d").getInt(element) != seconds
                || !("NS" + key).equals(elementClass.getField("g").get(element)))
            throw new IOException("video_parameters_changed");

        Object factory = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("mk0.a2"));
        Object task = loader.loadClass("lk0.e3").getMethod("ik", params).invoke(factory, request);
        Class<?> send = loader.loadClass("sk0.y0"), controller = loader.loadClass("kv3.d0");
        Method submit = controller.getDeclaredMethod("c", loader.loadClass("kv3.h0"));
        Method snapshot = send.getDeclaredMethod("e0"); // pk0.o0 reads this after local insertion.
        Class<?> talker = loader.loadClass("com.tencent.mm.plugin.msg.MsgIdTalker");
        Field pair = MediaHandoff.field(loader.loadClass("kv3.o0"), "g", talker);
        Field target = MediaHandoff.field(talker, "e", String.class);
        Field id = MediaHandoff.field(talker, "d", long.class);
        if (!send.isInstance(task) || snapshot.getReturnType() != loader.loadClass("pk0.u0")
                || submit.getReturnType() != loader.loadClass("kotlinx.coroutines.flow.k"))
            throw new IOException("video_binding_changed");
        MediaHandoff.submit(job, snapshot, call -> {
            if (call.thisObject != task || call.getResult() == null) return 0;
            Object keyPair = pair.get(call.getResult());
            return keyPair != null && job.target.equals(target.get(keyPair)) ? id.getLong(keyPair) : 0;
        }, submit, controller.getField("a").get(null), task);
    }

    // Native storage f91.v1.f interpolates the file key into a lookup. Only pass
    // the app's generated basename, never a filename supplied by the caller.
    static boolean validKey(String key) {
        return key != null && key.matches("[A-Za-z0-9_-]{1,128}");
    }

    private static Object record(ClassLoader loader, String key) throws Exception {
        if (!validKey(key)) throw new Missing("unavailable");
        Object info = loader.loadClass(LOGIC).getMethod("h", String.class).invoke(null, key);
        if (info == null) throw new Missing("pending");
        if (!key.equals(loader.loadClass(INFO).getMethod("e").invoke(info))) throw new Missing("unavailable");
        return info;
    }

    static boolean bound(String target, long local, long server, Object talker, Object user,
                         long actualLocal, long actualServer) {
        return NativeTarget.valid(target) && local > 0 && local == actualLocal && server >= 0
                && server == actualServer && target.equals(talker) && target.equals(user);
    }

    private static boolean bound(Class<?> f, Object info, String target, long local, long server) throws Exception {
        return bound(target, local, server, f.getField("r").get(info), f.getMethod("i").invoke(info),
                f.getField("n").getLong(info), f.getField("c").getLong(info));
    }

    // sk0.r0 copies the server ID to both rows on success. WeChat may transcode
    // an upload, so compare the authenticated task identity rather than file size.
    static boolean matches(NativeJob job, long localId, long serverId, boolean sent) throws Exception {
        ClassLoader loader = job.loader;
        Object lookup = loader.loadClass("pz0.i0").getField("u1").get(null);
        Object row = loader.loadClass("pz0.h0").getMethod("k", String.class, long.class)
                .invoke(lookup, job.target, localId);
        Class<?> m = loader.loadClass(MSG), f = loader.loadClass(INFO);
        if (row == null || (int) m.getMethod("getType").invoke(row) != 43
                || !NativeTarget.outgoing(job.target, localId, m.getMethod("N0").invoke(row),
                        (long) m.getMethod("getMsgId").invoke(row), (int) m.getMethod("C0").invoke(row))
                || (long) m.getMethod("G0").invoke(row) != serverId
                || (int) m.getMethod("M0").invoke(row) != (sent ? 2 : 5)) return false;
        Object info = record(loader, (String) m.getMethod("B0").invoke(row));
        if (!bound(f, info, job.target, localId, serverId)) return false;
        int status = f.getField("i").getInt(info);
        return sent ? status == COMPLETE && serverId > 0 && f.getField("m").getInt(info) > 0
                    : status == FAILED && serverId == 0;
    }

    static boolean fresh(int status, int attempts, int offset, int downloaded, long started) {
        // f91.e2.f inserts 111. A paused, streaming or already-started transfer
        // is owned by WeChat; never convert it into a second download.
        return status == NEW && attempts == 0 && offset == 0 && downloaded == 0 && started == 0;
    }

    private static Object incoming(CurrentStore.Login login, NativeInbox.Header h, String key) throws Exception {
        Class<?> f = login.loader.loadClass(INFO);
        Object info = record(login.loader, key);
        if (!bound(f, info, h.chat, h.local, h.server) || !h.sender.equals(f.getMethod("f").invoke(info))
                || f.getField("m").getInt(info) <= 0) throw new Missing("unavailable");
        long size = f.getField("f").getInt(info);
        if (size <= 0 || !login.valid()) throw new Missing("unavailable");
        return info;
    }

    private static boolean idle(Class<?> f, Object info) throws Exception {
        return fresh(f.getField("i").getInt(info), f.getField("o").getInt(info),
                f.getField("d").getInt(info), f.getField("e").getInt(info), f.getField("l").getLong(info));
    }

    static Source video(IncomingMedia.Verified media, boolean first) throws Exception {
        CurrentStore.Login login = media.login;
        NativeInbox.Header h = media.header;
        Object row = media.row;
        if ((h.type != 43 && h.type != 62) || h.server <= 0) throw new Missing("unavailable");
        ClassLoader loader = login.loader;
        Class<?> f = loader.loadClass(INFO), m = loader.loadClass(MSG);
        String key = (String) m.getMethod("B0").invoke(row);
        Object info = incoming(login, h, key);
        if (!(boolean) f.getMethod("k").invoke(info)) {
            if (f.getField("i").getInt(info) == FAILED) throw new Missing("unavailable");
            if (first && idle(f, info)) {
                Method start = loader.loadClass(LOGIC).getMethod("F", String.class);
                media.recheck();
                Object current = incoming(login, h, key);
                if (idle(f, current) && f.getField("f").getInt(current) == f.getField("f").getInt(info)
                        && login.valid()) start.invoke(null, key);
            }
            throw new Missing("pending");
        }
        // t42.n uses the normal VIDEO resolver in read mode. Do not pass a
        // video_path marker, CDN identifier or poster path to a filesystem API.
        Object service = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("et3.u0"));
        Class<?> resource = loader.loadClass("i06.e0");
        String path = (String) loader.loadClass("pd0.b").getMethod("sk", m, resource, String.class, boolean.class)
                .invoke(service, row, resource.getField("s").get(null), key, false);
        if (!Media3240.under(path, Media3240.root(loader, "c2c") + "/video")
                && !Media3240.under(path, Media3240.legacy(login, "video"))) throw new Missing("unavailable");
        long size = f.getField("f").getInt(info);
        if (Media3240.length(loader, path) != size) throw new Missing("pending");
        media.recheck();
        // A valid ftyp may span more than a small mark buffer. Keep its scan
        // separate so the response starts at byte zero without retaining it.
        try (DataInputStream header = new DataInputStream(Media3240.open(loader, path))) {
            checkHeader(header, size);
        }
        media.recheck();
        if (Media3240.length(loader, path) != size) throw new Missing("pending");
        return new Source("wechat-video.mp4", "video/mp4", size, Media3240.open(loader, path));
    }
}
