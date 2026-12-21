package cc.nanci.hermes.m1.media;

import java.io.IOException;
import java.io.InputStream;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

/** Read-only verification of an explicitly authorized M1 filehelper attachment. */
public final class FixtureFile {
    public static final int TEST_USER_ID = 999;
    public static final String TEST_CONVERSATION = "filehelper";
    public static final long MAX_FIXTURE_BYTES = 32L * 1024 * 1024;

    private FixtureFile() {}

    public enum Result {
        VERIFIED,
        ATTACHMENT_MISMATCH,
        CACHE_INCOMPLETE,
        SIZE_MISMATCH,
        DIGEST_MISMATCH,
        CACHE_UNREADABLE
    }

    public static final class Expectation {
        private final int userId;
        private final String accountId;
        private final long bindingEpoch;
        private final long localMessageId;
        private final String filename;
        private final long expectedBytes;
        private final byte[] expectedSha256;

        public Expectation(int userId, String accountId, long bindingEpoch,
                           long localMessageId, String filename, long expectedBytes,
                           String expectedSha256Hex) {
            if (userId != TEST_USER_ID || !validName(accountId, 128) || bindingEpoch <= 0
                    || localMessageId <= 0 || !validName(filename, 255)
                    || expectedBytes < 0 || expectedBytes > MAX_FIXTURE_BYTES) {
                throw new IllegalArgumentException("Invalid fixture authorization");
            }
            this.userId = userId;
            this.accountId = accountId;
            this.bindingEpoch = bindingEpoch;
            this.localMessageId = localMessageId;
            this.filename = filename;
            this.expectedBytes = expectedBytes;
            this.expectedSha256 = decodeSha256(expectedSha256Hex);
        }
    }

    /** A snapshot from the selected message in the currently bound account. */
    public static final class ObservedAttachment {
        public final int userId;
        public final String accountId;
        public final long bindingEpoch;
        public final String conversationId;
        public final long localMessageId;
        public final String filename;
        public final boolean fullyCached;
        /** Byte position where the cache stream begins. Download progress belongs in cachedBytes. */
        public final long cachedOffset;
        public final long cachedBytes;
        public final long declaredBytes;

        public ObservedAttachment(int userId, String accountId, long bindingEpoch,
                                  String conversationId, long localMessageId, String filename,
                                  boolean fullyCached, long cachedOffset, long cachedBytes,
                                  long declaredBytes) {
            this.userId = userId;
            this.accountId = accountId;
            this.bindingEpoch = bindingEpoch;
            this.conversationId = conversationId;
            this.localMessageId = localMessageId;
            this.filename = filename;
            this.fullyCached = fullyCached;
            this.cachedOffset = cachedOffset;
            this.cachedBytes = cachedBytes;
            this.declaredBytes = declaredBytes;
        }
    }

    @FunctionalInterface
    public interface CachedStream {
        /**
         * Open the already complete cache of the selected attachment at byte zero. The adapter
         * must check that the observed binding and message still identify this cache at open time.
         * The stream must remain pinned to that cache for its lifetime. This must not trigger a
         * download. Verification owns and closes any stream returned here.
         */
        InputStream open(ObservedAttachment attachment) throws IOException;
    }

    /** Reads synchronously and should run off the UI thread. */
    public static Result verify(Expectation expected, ObservedAttachment observed,
                                CachedStream cache) {
        if (expected == null || observed == null || observed.userId != expected.userId
                || !expected.accountId.equals(observed.accountId)
                || observed.bindingEpoch != expected.bindingEpoch
                || !TEST_CONVERSATION.equals(observed.conversationId)
                || observed.localMessageId != expected.localMessageId
                || !expected.filename.equals(observed.filename)) {
            return Result.ATTACHMENT_MISMATCH;
        }
        if (!observed.fullyCached || observed.cachedOffset != 0 || observed.cachedBytes < 0
                || observed.declaredBytes < 0 || observed.cachedBytes < observed.declaredBytes) {
            return Result.CACHE_INCOMPLETE;
        }
        if (observed.declaredBytes != expected.expectedBytes
                || observed.cachedBytes != expected.expectedBytes) {
            return Result.SIZE_MISMATCH;
        }
        if (cache == null || Thread.currentThread().isInterrupted()) {
            return Result.CACHE_UNREADABLE;
        }

        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            try (InputStream stream = cache.open(observed)) {
                if (stream == null) {
                    return Result.CACHE_UNREADABLE;
                }
                byte[] buffer = new byte[8192];
                long remaining = expected.expectedBytes;
                while (remaining > 0) {
                    if (Thread.currentThread().isInterrupted()) {
                        return Result.CACHE_UNREADABLE;
                    }
                    int requested = (int) Math.min(buffer.length, remaining);
                    int read = stream.read(buffer, 0, requested);
                    if (read == -1) {
                        return Result.SIZE_MISMATCH;
                    }
                    if (read < 1 || read > requested) {
                        return Result.CACHE_UNREADABLE;
                    }
                    digest.update(buffer, 0, read);
                    remaining -= read;
                }
                if (Thread.currentThread().isInterrupted()) {
                    return Result.CACHE_UNREADABLE;
                }
                if (stream.read() != -1) {
                    return Result.SIZE_MISMATCH;
                }
            }
            return MessageDigest.isEqual(digest.digest(), expected.expectedSha256)
                    ? Result.VERIFIED : Result.DIGEST_MISMATCH;
        } catch (IOException | NoSuchAlgorithmException | RuntimeException unreadable) {
            return Result.CACHE_UNREADABLE;
        }
    }

    private static boolean validName(String value, int maxChars) {
        if (value == null || value.isEmpty() || value.length() > maxChars
                || ".".equals(value) || "..".equals(value) || !value.equals(value.trim())) {
            return false;
        }
        for (int i = 0; i < value.length();) {
            int codePoint = value.codePointAt(i);
            int type = Character.getType(codePoint);
            if (codePoint == '/' || codePoint == '\\' || type == Character.CONTROL
                    || type == Character.FORMAT || type == Character.SURROGATE) {
                return false;
            }
            i += Character.charCount(codePoint);
        }
        return true;
    }

    private static byte[] decodeSha256(String value) {
        if (value == null || value.length() != 64) {
            throw new IllegalArgumentException("Invalid fixture digest");
        }
        byte[] decoded = new byte[32];
        for (int i = 0; i < decoded.length; i++) {
            int high = hex(value.charAt(2 * i));
            int low = hex(value.charAt(2 * i + 1));
            if (high < 0 || low < 0) {
                throw new IllegalArgumentException("Invalid fixture digest");
            }
            decoded[i] = (byte) ((high << 4) | low);
        }
        return decoded;
    }

    private static int hex(char value) {
        if (value >= '0' && value <= '9') {
            return value - '0';
        }
        if (value >= 'a' && value <= 'f') {
            return value - 'a' + 10;
        }
        if (value >= 'A' && value <= 'F') {
            return value - 'A' + 10;
        }
        return -1;
    }
}
