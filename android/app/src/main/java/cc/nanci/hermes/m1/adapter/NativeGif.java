package cc.nanci.hermes.m1.adapter;

import android.content.Context;

import java.io.ByteArrayInputStream;
import java.io.DataInputStream;
import java.io.FileInputStream;
import java.io.InputStream;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.security.MessageDigest;

import cc.nanci.hermes.m1.media.AnimatedGif;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** 3240's single GIF share path. All preparation and dispatch stay on the calling worker. */
final class NativeGif {
    private static final int APP_EMOJI = 0x100031;
    private static final String SDK = "com.tencent.mm.opensdk.modelmsg.";
    // The pinned 3240 WXEmojiObject.checkArgs bounds both payload forms at 0xa00000.
    // Apply this before allocating the byte array required by WeChat's import API.
    private static final long SDK_PAYLOAD_MAX = 0xa00000L;

    private NativeGif() {}

    static void send(NativeJob job) throws Exception {
        MediaHandoff.source(job, "native_gif");
        ClassLoader loader = job.loader;
        Class<?> info = loader.loadClass("com.tencent.mm.storage.emotion.EmojiInfo");
        Class<?> app = loader.loadClass("oz0.r");
        Method dispatch = loader.loadClass("com.tencent.mm.ui.chatting.n3")
                .getDeclaredMethod("f", info, String.class, app);
        Method insert = loader.loadClass("com.tencent.mm.storage.j9").getDeclaredMethod(
                "Dc", loader.loadClass("com.tencent.mm.storage.i9"));
        if (dispatch.getReturnType() != void.class || insert.getReturnType() != long.class) {
            throw new IllegalStateException("gif_binding_changed");
        }

        byte[] data = readGif(job);
        // WeChat indexes an emoji by MD5. Authorization and payload checks use SHA-256.
        String md5 = hex(MessageDigest.getInstance("MD5").digest(data));
        Object emoji = prepare(job, info, md5, data);
        InsertEvidence evidence = new InsertEvidence(insert.getParameterTypes()[0], app, md5, job.target);
        XC_MethodHook.Unhook registration = XposedBridge.hookMethod(insert, evidence);
        if (registration == null) throw new IllegalStateException("gif_observer_unavailable");
        try {
            if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
            job.check();
            job.beginSubmission();
            evidence.active = true;
            dispatch.invoke(null, emoji, job.target, null);
        } finally {
            evidence.active = false;
            try {
                registration.unhook();
            } finally {
                // A later native exception must not discard an already observed insert.
                if (evidence.id > 0) job.record(evidence.id);
            }
        }
        if (evidence.id <= 0) throw new IllegalStateException("gif_id_unknown");
    }

    private static byte[] readGif(NativeJob job) throws Exception {
        Class<?> limits = job.loader.loadClass("zp.c");
        int maxBytes = (int) limits.getMethod("a").invoke(null);
        int maxEdge = (int) limits.getMethod("c").invoke(null);
        long size = job.file.length();
        if (size <= 0 || size > NativeJob.MAX_MEDIA_BYTES) {
            throw new IllegalArgumentException("gif_size");
        }
        if (maxBytes <= 0 || maxEdge <= 0) throw new IllegalStateException("gif_limits_unavailable");
        if (size > SDK_PAYLOAD_MAX || size > maxBytes) throw new NativeJob.UnsupportedMedia("gif_size");
        // Use a single verified snapshot for validation and native import.
        byte[] data;
        try {
            data = new byte[(int) size];
        } catch (OutOfMemoryError exhausted) {
            throw new NativeJob.UnsupportedMedia("gif_preparation_memory");
        }
        try (DataInputStream in = new DataInputStream(new FileInputStream(job.file))) {
            in.readFully(data);
            if (in.read() != -1) throw new IllegalArgumentException("gif_changed");
        }
        if (!hex(MessageDigest.getInstance("SHA-256").digest(data)).equalsIgnoreCase(job.sha256)) {
            throw new IllegalArgumentException("gif_digest");
        }
        AnimatedGif.Result gif;
        try {
            gif = AnimatedGif.inspect(new ByteArrayInputStream(data));
        } catch (AnimatedGif.Rejected invalid) {
            throw new NativeJob.UnsupportedMedia("gif_format");
        }
        if (gif.width > maxEdge || gif.height > maxEdge) throw new NativeJob.UnsupportedMedia("gif_edge");
        return data;
    }

    private static Object prepare(NativeJob job, Class<?> info, String md5, byte[] data) throws Exception {
        ClassLoader loader = job.loader;
        Class<?> payload = loader.loadClass(SDK + "WXEmojiObject");
        Method check = payload.getMethod("checkArgs");
        if (check.getReturnType() != boolean.class) throw new IllegalStateException("gif_binding_changed");
        Object value = payload.getConstructor(byte[].class).newInstance((Object) data);
        if (Boolean.FALSE.equals(check.invoke(value))) throw new NativeJob.UnsupportedMedia("gif_rejected");

        Object service = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("pa2.t"));
        Object manager = loader.loadClass("m70.h").getMethod("Rj").invoke(service);
        Class<?> owner = loader.loadClass("db2.h");
        Method lookup = owner.getMethod("N", String.class);
        job.check();
        Object emoji = lookup.invoke(manager, md5);
        if (emoji == null) {
            Class<?> message = loader.loadClass(SDK + "WXMediaMessage");
            Object request = message.getConstructor(loader.loadClass(SDK + "WXMediaMessage$IMediaObject"))
                    .newInstance(value);
            Method store = owner.getMethod("J", Context.class, message, String.class);
            job.check();
            Object key = store.invoke(manager, job.context, request, "");
            // A rejected local import has not invoked the chat sender. A different
            // non-empty identifier is an integrity failure and must stop the job.
            if (key == null || "".equals(key)) throw new NativeJob.UnsupportedMedia("gif_import_rejected");
            if (!md5.equals(key)) throw new IllegalStateException("gif_import_unconfirmed");
            emoji = lookup.invoke(manager, md5);
        }
        if (emoji == null) throw new NativeJob.UnsupportedMedia("gif_import_missing");
        if (!info.isInstance(emoji) || !md5.equals(info.getMethod("getMd5").invoke(emoji))) {
            throw new IllegalStateException("gif_not_registered");
        }
        // Do not overwrite an existing sticker or trust its lookup key alone.
        String path = (String) info.getMethod("c1").invoke(emoji);
        if (path == null || path.isEmpty()) throw new IllegalStateException("gif_unavailable");
        Method open = loader.loadClass("com.tencent.mm.vfs.d7").getMethod("F", String.class);
        try (InputStream in = (InputStream) open.invoke(null, path)) {
            byte[] chunk = new byte[8192];
            int offset = 0;
            while (offset < data.length) {
                int count = in.read(chunk, 0, Math.min(chunk.length, data.length - offset));
                if (count <= 0) throw new IllegalStateException("gif_incomplete");
                for (int i = 0; i < count; i++) {
                    if (chunk[i] != data[offset++]) throw new IllegalStateException("gif_cache_mismatch");
                }
            }
            if (in.read() != -1) throw new IllegalStateException("gif_cache_mismatch");
        }
        return emoji;
    }

    /** 3240 maps app subtype 8 to 0x100031 and inserts synchronously in k0.M. */
    private static final class InsertEvidence extends XC_MethodHook {
        final Thread worker = Thread.currentThread();
        final String md5, target;
        final Method type, direction, talker, content, parse;
        final Field emojiKey;
        boolean active;
        long id;

        InsertEvidence(Class<?> row, Class<?> app, String md5, String target)
                throws ReflectiveOperationException {
            this.md5 = md5;
            this.target = target;
            type = row.getMethod("getType");
            direction = row.getMethod("C0");
            talker = row.getMethod("N0");
            content = row.getMethod("O1");
            parse = app.getMethod("v", String.class);
            emojiKey = MediaHandoff.field(app, "r", String.class);
        }

        @Override protected void afterHookedMethod(MethodHookParam call) {
            if (Thread.currentThread() != worker || !active || call.hasThrowable()) return;
            try {
                if (!(call.getResult() instanceof Long local) || local <= 0) return;
                Object row = call.args[0];
                if ((int) type.invoke(row) != APP_EMOJI || (int) direction.invoke(row) != 1
                        || !target.equals(talker.invoke(row))) return;
                Object parsed = parse.invoke(null, content.invoke(row));
                if (parsed != null && md5.equals(emojiKey.get(parsed))) {
                    id = id == 0 || id == local ? local : -1;
                }
            } catch (ReflectiveOperationException | RuntimeException | LinkageError unavailable) {
                // No proof. Do not modify the native row, query history, or try another route.
            }
        }
    }

    private static String hex(byte[] bytes) {
        StringBuilder result = new StringBuilder(bytes.length * 2);
        for (byte b : bytes) {
            result.append(Character.forDigit((b >>> 4) & 15, 16));
            result.append(Character.forDigit(b & 15, 16));
        }
        return result.toString();
    }
}
