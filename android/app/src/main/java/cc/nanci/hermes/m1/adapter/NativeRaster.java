package cc.nanci.hermes.m1.adapter;

import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Rect;
import cc.nanci.hermes.m1.adapter.IncomingMedia.Missing;
import cc.nanci.hermes.m1.adapter.IncomingMedia.Source;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;

/** 3240 can store completed chat photos as WXAM. Use the same decoder as its image viewer. */
final class NativeRaster {
    private NativeRaster() {}

    static boolean wrapped(byte[] head) {
        return head != null && head.length >= 4 && head[0]=='w' && head[1]=='x'
                && ((head[2]=='a' && head[3]=='m') || (head[2]=='g' && head[3]=='f'));
    }

    static boolean bitmapRepresentable(int width, int height) {
        // Android's software bitmap allocation size must fit a signed int.
        return width > 0 && height > 0 && (long) width * height <= Integer.MAX_VALUE / 4;
    }

    private static Bitmap decode(Method decoder, InputStream in, BitmapFactory.Options options) throws Exception {
        try {
            return (Bitmap) decoder.invoke(null, in, null, options);
        } catch (InvocationTargetException failure) {
            if (failure.getCause() instanceof OutOfMemoryError) throw new Missing("too_large");
            throw failure;
        }
    }

    static Source convert(IncomingMedia.Verified media, String path, File cache) throws Exception {
        CurrentStore.Login login = media.login;
        ClassLoader loader = login.loader;
        Method decoder = loader.loadClass("com.tencent.mm.graphics.e")
                .getMethod("g", InputStream.class, Rect.class, BitmapFactory.Options.class);
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inJustDecodeBounds = true;
        try (InputStream in = Media3240.open(loader, path)) {
            Bitmap probe = decode(decoder, in, options);
            if (probe != null) probe.recycle();
        }
        int width = options.outWidth, height = options.outHeight;
        if (width <= 0 || height <= 0) throw new Missing("unavailable");
        if (!bitmapRepresentable(width, height)) throw new Missing("too_large");
        media.recheck();
        options.inJustDecodeBounds = false;
        options.inSampleSize = 1;
        options.inScaled = false;
        options.inPreferredConfig = Bitmap.Config.ARGB_8888;
        Bitmap photo = null;
        try {
            try (InputStream in = Media3240.open(loader, path)) {
                photo = decode(decoder, in, options);
            }
            if (photo == null || photo.getWidth() != width || photo.getHeight() != height || !login.valid())
                throw new Missing("unavailable");
            // Retain full decoded pixels. Stream into an unlinked private file
            // to avoid a second full-size in-memory copy in the host process.
            return png(photo, cache);
        } catch (OutOfMemoryError exhausted) {
            throw new Missing("too_large");
        } finally {
            if (photo != null) photo.recycle();
        }
    }

    private static Source png(Bitmap photo, File cache) throws Exception {
        if (!cache.getCanonicalPath().equals("/data/user/999/com.tencent.mm/cache"))
            throw new Missing("unavailable");
        File tmp = File.createTempFile("wn-photo-", ".part", cache);
        FileInputStream reader = null;
        boolean linked = true;
        try {
            long size;
            try (FileOutputStream out = new FileOutputStream(tmp)) {
                reader = new FileInputStream(tmp);
                if (!tmp.delete()) throw new Missing("unavailable");
                linked = false;
                PngOutput output = new PngOutput(out);
                boolean success = photo.compress(Bitmap.CompressFormat.PNG, 100, output);
                if (output.overflow) throw new Missing("too_large");
                if (!success) throw new Missing("unavailable");
                size = output.written;
                if (size <= 0) throw new Missing("unavailable");
            }
            Source result = new Source("wechat-image.png", "image/png", size, reader);
            reader = null;
            return result;
        } finally {
            if (linked) tmp.delete();
            if (reader != null) reader.close();
        }
    }

    private static final class PngOutput extends OutputStream {
        final OutputStream file;
        long written;
        boolean overflow;

        PngOutput(OutputStream file) { this.file = file; }

        private void check(int length) throws IOException {
            if (Thread.currentThread().isInterrupted()) throw new Missing("unavailable");
            if (length > NativeJob.MAX_MEDIA_BYTES - written) {
                overflow = true;
                throw new Missing("too_large");
            }
        }

        @Override public void write(int value) throws IOException {
            check(1);
            file.write(value);
            written++;
        }

        @Override public void write(byte[] data, int offset, int length) throws IOException {
            check(length);
            file.write(data, offset, length);
            written += length;
        }
    }
}
