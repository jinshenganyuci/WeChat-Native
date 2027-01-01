package cc.nanci.hermes.m1.adapter;

import cc.nanci.hermes.m1.adapter.IncomingMedia.Missing;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.Arrays;

/** The native sticker kind describes a message, not the codec of its original resource. */
enum StickerFormat {
    GIF("image/gif", "wechat-animation.gif"),
    PNG("image/png", "wechat-sticker.png"),
    JPEG("image/jpeg", "wechat-sticker.jpg"),
    WEBP("image/webp", "wechat-sticker.webp");

    final String mime, filename;

    StickerFormat(String mime, String filename) {
        this.mime = mime;
        this.filename = filename;
    }

    static boolean supports(String mime) {
        for (StickerFormat format : values()) if (format.mime.equals(mime)) return true;
        return false;
    }

    // Only the local resource or the native renderer's output can determine this.
    // The receiving daemon independently validates the complete stream before use.
    static StickerFormat identify(byte[] data, long size) throws Missing {
        if (size < 16 || data.length < 16) throw new Missing("pending");
        if (data[0] == 'G' && data[1] == 'I' && data[2] == 'F' && data[3] == '8'
                && (data[4] == '7' || data[4] == '9') && data[5] == 'a') return GIF;
        String mime = Media3240.imageMime(Arrays.copyOf(data, 8));
        if (PNG.mime.equals(mime)) return PNG;
        if (JPEG.mime.equals(mime)) return JPEG;
        if (data[0] == 'R' && data[1] == 'I' && data[2] == 'F' && data[3] == 'F'
                && data[8] == 'W' && data[9] == 'E' && data[10] == 'B' && data[11] == 'P'
                && data[12] == 'V' && data[13] == 'P' && data[14] == '8'
                && (data[15] == ' ' || data[15] == 'L' || data[15] == 'X')) {
            long declared = Integer.toUnsignedLong(ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)
                    .getInt(4)) + 8;
            if (declared > NativeJob.MAX_MEDIA_BYTES) throw new Missing("too_large");
            if (declared != size) throw new Missing(declared > size ? "pending" : "unavailable");
            return WEBP;
        }
        return null;
    }
}
