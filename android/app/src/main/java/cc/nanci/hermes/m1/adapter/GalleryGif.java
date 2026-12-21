package cc.nanci.hermes.m1.adapter;

import android.content.Context;
import cc.nanci.hermes.m1.media.AnimatedGif;
import java.io.BufferedInputStream;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Method;
import java.security.DigestInputStream;
import java.security.MessageDigest;

/** 3240 ChattingUI gallery (un$$b → l8.b). The picker handles GIFs before compression. */
final class GalleryGif {
    static final int TYPE = 47;
    private GalleryGif() {}

    static void send(NativeJob job) throws Exception {
        String path = MediaHandoff.source(job, "native_gif");
        ClassLoader loader = job.loader;
        Class<?> limits = loader.loadClass("zp.c");
        int bytes = (int) limits.getMethod("e").invoke(null);
        int edge = (int) limits.getMethod("c").invoke(null);
        String key;
        try (InputStream source = new FileInputStream(job.file)) {
            key = inspect(source, job.file.length(), job.sha256, bytes, edge);
        }

        Class<?> service = loader.loadClass("db2.h");
        Class<?> info = loader.loadClass("com.tencent.mm.storage.emotion.EmojiInfo");
        Class<?> row = loader.loadClass("com.tencent.mm.storage.i9");
        Method submit = service.getMethod("a0", String.class, info, row, loader.loadClass("af5.d"), int.class);
        Object manager = Media3240.manager(loader);
        if (!service.isInstance(manager) || submit.getReturnType() != void.class)
            throw new IllegalStateException("gallery_binding_changed");

        // The album hands WeChat the unchanged path. WeChat manages a temporary
        // message resource (catalog 65, temp=1) on a cache miss. No collection operation.
        job.check();
        Method find = service.getMethod("N", String.class);
        Object item = find.invoke(manager, key);
        if (item == null || missingTemporaryResource(loader, info, item, key)) {
            job.check();
            Object cached = service.getMethod("I", Context.class, String.class).invoke(manager, job.context, path);
            if (!key.equals(cached)) throw new IOException("gallery_source_unavailable");
            item = find.invoke(manager, key);
        }
        if (!info.isInstance(item) || !key.equals(info.getMethod("getMd5").invoke(item)))
            throw new IOException("gallery_source_mismatch");
        // A cache key alone is not proof that WeChat actually stored the original.
        IncomingMedia.Source cached = Media3240.gifSource(loader, manager, item);
        try (InputStream stream = cached.stream) {
            if (cached.size != job.file.length() || !NativeReceipt.digestMatches(job, stream, cached.size, null))
                throw new IOException("gallery_cache_mismatch");
        }
        int origin = (int) info.getMethod("v0").invoke(item);
        try (GalleryInsert insert = new GalleryInsert(loader, row, job.target, item, key)) {
            insert.watch();
            job.check();
            if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
            job.beginSubmission();
            try {
                submit.invoke(manager, job.target, item, null, null, origin);
            } finally {
                // A synchronous exception can follow a committed insert or a scheduled task.
                long local = insert.awaitId();
                if (local > 0) job.record(local);
            }
            if (job.nativeId() == 0) throw new IOException("gallery_id_unknown");
        }
    }

    // WeChat may retain a resource row after evicting its local bytes. Only
    // repopulate an ungrouped, temporary album resource, never a user's collection.
    private static boolean missingTemporaryResource(ClassLoader loader, Class<?> info, Object item, String key)
            throws Exception {
        if (!key.equals(info.getMethod("getMd5").invoke(item))) throw new IOException("gallery_key_mismatch");
        String path = (String) info.getMethod("c1").invoke(item);
        if (!Media3240.under(path, Media3240.root(loader, "emoji"))) throw new IOException("gallery_path");
        if (Media3240.length(loader, path) > 0) return false;
        int catalog = info.getField("field_catalog").getInt(item);
        int temporary = info.getField("field_temp").getInt(item);
        String group = (String) info.getMethod("getGroupId").invoke(item);
        if (!replaceable(catalog, temporary, group)) throw new IOException("gallery_protected_resource");
        return true;
    }

    static boolean replaceable(int catalog, int temporary, String group) {
        return catalog == 65 && temporary == 1 && (group == null || group.isEmpty());
    }

    // MD5 is the native resource identifier. SHA-256 binds the original to this action.
    static String inspect(InputStream input, long length, String sha256, int maxBytes, int edge) throws Exception {
        if (maxBytes <= 0 || edge <= 0) throw new IOException("gallery_limits_unavailable");
        if (length > maxBytes) throw new NativeJob.UnsupportedMedia("gallery_size");
        MessageDigest sha = MessageDigest.getInstance("SHA-256"), key = MessageDigest.getInstance("MD5");
        AnimatedGif.Result gif;
        try {
            gif = AnimatedGif.inspect(new BufferedInputStream(new DigestInputStream(
                    new DigestInputStream(input, sha), key)));
        } catch (AnimatedGif.Rejected invalid) {
            throw new NativeJob.UnsupportedMedia("gif_format");
        }
        if (gif.byteCount != length || !NativeReceipt.hex(sha.digest()).equals(sha256))
            throw new IOException("gallery_source_changed");
        if (gif.width > edge || gif.height > edge) throw new NativeJob.UnsupportedMedia("gallery_dimensions");
        return NativeReceipt.hex(key.digest());
    }

    static String resourceKey(ClassLoader loader, Object row) throws ReflectiveOperationException {
        Class<?> message = loader.loadClass("com.tencent.mm.storage.i9");
        String key = (String) message.getMethod("B0").invoke(row);
        if (validKey(key)) return key;
        // 3240 can omit the image-path column. Read the native content of this exact row only.
        String content = (String) message.getMethod("j").invoke(row);
        if (content == null || content.isEmpty() || content.length() > 512 * 1024) return null;
        Class<?> parsed = loader.loadClass("com.tencent.mm.storage.z4");
        key = (String) parsed.getField("d").get(parsed.getConstructor(String.class).newInstance(content));
        return validKey(key) ? key : null;
    }

    static boolean validKey(String key) { return key != null && key.matches("[A-Fa-f0-9]{32}"); }
}
