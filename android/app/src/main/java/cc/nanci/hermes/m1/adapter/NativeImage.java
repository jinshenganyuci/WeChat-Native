package cc.nanci.hermes.m1.adapter;

import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import java.io.DataInputStream;
import java.io.EOFException;
import java.io.FileInputStream;
import java.lang.reflect.Field;
import java.lang.reflect.Method;

/** WeChat 3240 gallery image. A GIF or document must never take this path. */
final class NativeImage {
    private NativeImage() {}

    static void send(NativeJob job) throws Exception {
        String path = MediaHandoff.source(job, "image");
        BitmapFactory.Options bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        try (FileInputStream raw = new FileInputStream(job.file)) {
            byte[] head = new byte[8];
            try {
                new DataInputStream(raw).readFully(head);
            } catch (EOFException unsupported) {
                throw new NativeJob.UnsupportedMedia("image_format");
            }
            String mime = Media3240.imageMime(head);
            if (mime == null) throw new NativeJob.UnsupportedMedia("image_format");
            // Probe only the encoded dimensions. The gallery pipeline owns decoding and sending.
            raw.getChannel().position(0);
            Bitmap probe;
            try {
                probe = BitmapFactory.decodeFileDescriptor(raw.getFD(), null, bounds);
            } catch (OutOfMemoryError exhausted) {
                throw new NativeJob.UnsupportedMedia("image_preparation_memory");
            }
            if (probe != null) probe.recycle();
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0 || !mime.equals(bounds.outMimeType))
                throw new NativeJob.UnsupportedMedia("image_format");
        }
        ClassLoader loader = job.loader;
        String account = NativeAccount.current(loader);
        if (account.isEmpty()) throw new IllegalStateException("no_account");
        job.check();
        Class<?> cross = loader.loadClass("pb0.i0");
        Object options = cross.getConstructor().newInstance();
        cross.getField("a").setInt(options, 3); // Chat gallery, not the photo editor.
        Class<?> params = loader.loadClass("wb0.l");
        Object request = params.getConstructor(String.class, int.class, String.class, String.class, cross)
                .newInstance(path, 0, account, job.target, options);
        Field target = MediaHandoff.field(params, "d", String.class);
        if (!path.equals(params.getField("a").get(request))
                || !account.equals(params.getField("c").get(request))
                || !job.target.equals(target.get(request))) {
            throw new IllegalStateException("image_parameters_changed");
        }

        Class<?> event = loader.loadClass("wb0.h");
        Field original = MediaHandoff.field(event, "a", params);
        Field id = MediaHandoff.field(event, "c", long.class);
        Method notify = loader.loadClass("jc0.v1").getDeclaredMethod("X7", event);
        Method submit = loader.loadClass("ac0.w").getDeclaredMethod("tk", params);
        Object service = loader.loadClass("dn5.n0").getMethod("c", Class.class)
                .invoke(null, loader.loadClass("xt.i1"));
        if (notify.getReturnType() != void.class || !submit.getDeclaringClass().isInstance(service)
                || submit.getReturnType() != loader.loadClass("kotlinx.coroutines.flow.k")) {
            throw new IllegalStateException("image_binding_changed");
        }
        MediaHandoff.submit(job, notify, call -> {
            Object snapshot = call.args[0];
            if (snapshot == null || original.get(snapshot) != request
                    || !job.target.equals(target.get(request))) return 0;
            return id.getLong(snapshot);
        }, submit, service, request);
    }
}
