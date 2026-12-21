package cc.nanci.hermes.m1.media;

import static cc.nanci.hermes.m1.media.FixtureFile.Result.ATTACHMENT_MISMATCH;
import static cc.nanci.hermes.m1.media.FixtureFile.Result.CACHE_INCOMPLETE;
import static cc.nanci.hermes.m1.media.FixtureFile.Result.CACHE_UNREADABLE;
import static cc.nanci.hermes.m1.media.FixtureFile.Result.DIGEST_MISMATCH;
import static cc.nanci.hermes.m1.media.FixtureFile.Result.SIZE_MISMATCH;
import static cc.nanci.hermes.m1.media.FixtureFile.Result.VERIFIED;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;

import org.junit.Test;

public final class FixtureFileTest {
    private static final String ACCOUNT = "wxid_fixture";
    private static final String NAME = "hermes-m1-样本.txt";
    private static final long EPOCH = 5L;
    private static final long MESSAGE = 42L;
    private static final String SHA_ABC =
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
    private static final String SHA_EMPTY =
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

    @Test
    public void verifiesTheSelectedCacheAndClosesIt() {
        FixtureFile.ObservedAttachment candidate = attachment(true, 0, 3, 3);
        TrackedStream stream = new TrackedStream(new byte[] {'a', 'b', 'c'});
        assertEquals(VERIFIED, FixtureFile.verify(expectation(), candidate, selected -> {
            assertSame(candidate, selected);
            return stream;
        }));
        assertTrue(stream.closed);
    }

    @Test
    public void rejectsOtherUsersAccountsBindingsConversationsMessagesAndNamesBeforeOpen() {
        FixtureFile.ObservedAttachment[] wrong = {
            attachment(0, ACCOUNT, EPOCH, "filehelper", MESSAGE, NAME),
            attachment(999, "wxid_other", EPOCH, "filehelper", MESSAGE, NAME),
            attachment(999, ACCOUNT, EPOCH + 1, "filehelper", MESSAGE, NAME),
            attachment(999, ACCOUNT, EPOCH, "group@chatroom", MESSAGE, NAME),
            attachment(999, ACCOUNT, EPOCH, "filehelper", MESSAGE + 1, NAME),
            attachment(999, ACCOUNT, EPOCH, "filehelper", MESSAGE, "other.txt"),
            attachment(999, ACCOUNT, EPOCH, "FileHelper", MESSAGE, NAME),
            attachment(999, null, EPOCH, "filehelper", MESSAGE, NAME)
        };
        for (FixtureFile.ObservedAttachment candidate : wrong) {
            assertEquals(ATTACHMENT_MISMATCH,
                    FixtureFile.verify(expectation(), candidate, unreachableCache()));
        }
    }

    @Test
    public void rejectsPartialAndOutOfBoundsCacheMetadataBeforeOpen() {
        assertEquals(CACHE_INCOMPLETE, verifyWithoutOpen(attachment(false, 0, 3, 3)));
        assertEquals(CACHE_INCOMPLETE, verifyWithoutOpen(attachment(true, 1, 3, 3)));
        assertEquals(CACHE_INCOMPLETE, verifyWithoutOpen(attachment(true, -1, 3, 3)));
        assertEquals(CACHE_INCOMPLETE, verifyWithoutOpen(attachment(true, 0, 2, 3)));
        assertEquals(CACHE_INCOMPLETE, verifyWithoutOpen(attachment(true, 0, -1, 3)));
        assertEquals(CACHE_INCOMPLETE, verifyWithoutOpen(attachment(true, 0, 3, -1)));
        assertEquals(SIZE_MISMATCH, verifyWithoutOpen(attachment(true, 0, 4, 3)));
        assertEquals(SIZE_MISMATCH, verifyWithoutOpen(attachment(true, 0, 4, 4)));
        assertEquals(SIZE_MISMATCH, verifyWithoutOpen(attachment(true, 0,
                Long.MAX_VALUE, Long.MAX_VALUE)));
    }

    @Test
    public void detectsTruncationExtraBytesAndCorruptBytesAndClosesEachStream() {
        assertStream(SIZE_MISMATCH, new byte[] {'a', 'b'});
        assertStream(SIZE_MISMATCH, new byte[] {'a', 'b', 'c', 'd'});
        assertStream(DIGEST_MISMATCH, new byte[] {'a', 'b', 'd'});
    }

    @Test
    public void doesNotReadBeyondTheAuthorizedLengthAndOneEofCheck() {
        TrackedStream stream = new TrackedStream(new byte[100]);
        assertEquals(SIZE_MISMATCH,
                FixtureFile.verify(expectation(), attachment(true, 0, 3, 3), selected -> stream));
        assertEquals(4, stream.bytesRead());
        assertTrue(stream.closed);
    }

    @Test
    public void failsClosedWhenTheAdapterCannotOpenTheSelectedCache() {
        FixtureFile.ObservedAttachment candidate = attachment(true, 0, 3, 3);
        assertEquals(CACHE_UNREADABLE, FixtureFile.verify(expectation(), candidate, null));
        assertEquals(CACHE_UNREADABLE, FixtureFile.verify(expectation(), candidate, selected -> null));
        assertEquals(CACHE_UNREADABLE, FixtureFile.verify(expectation(), candidate, selected -> {
            throw new IOException("private adapter diagnostic");
        }));
    }

    @Test
    public void rejectsNonProgressingCacheStream() {
        final boolean[] closed = {false};
        InputStream nonProgressing = new InputStream() {
            @Override
            public int read() {
                return -1;
            }

            @Override
            public int read(byte[] output, int offset, int count) {
                return 0;
            }

            @Override
            public void close() {
                closed[0] = true;
            }
        };
        assertEquals(CACHE_UNREADABLE, FixtureFile.verify(expectation(),
                attachment(true, 0, 3, 3), selected -> nonProgressing));
        assertTrue(closed[0]);
    }

    @Test
    public void acceptsAnExplicitlyAuthorizedEmptyFixture() {
        FixtureFile.Expectation empty = new FixtureFile.Expectation(999, ACCOUNT, EPOCH,
                MESSAGE, NAME, 0, SHA_EMPTY);
        assertEquals(VERIFIED, FixtureFile.verify(empty, attachment(true, 0, 0, 0),
                selected -> new ByteArrayInputStream(new byte[0])));
    }

    @Test
    public void refusesMalformedFixtureAuthorization() {
        expectInvalid(() -> new FixtureFile.Expectation(0, ACCOUNT, EPOCH, MESSAGE, NAME, 3, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, "", EPOCH, MESSAGE, NAME, 3, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, ACCOUNT, 0, MESSAGE, NAME, 3, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, ACCOUNT, EPOCH, 0, NAME, 3, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, ACCOUNT, EPOCH, MESSAGE,
                "file:///x", 3, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, ACCOUNT, EPOCH, MESSAGE,
                "parent\\fixture", 3, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, ACCOUNT, EPOCH, MESSAGE,
                NAME, FixtureFile.MAX_FIXTURE_BYTES + 1, SHA_ABC));
        expectInvalid(() -> new FixtureFile.Expectation(999, ACCOUNT, EPOCH, MESSAGE,
                NAME, 3, "g" + SHA_ABC.substring(1)));
    }

    private static FixtureFile.Expectation expectation() {
        return new FixtureFile.Expectation(999, ACCOUNT, EPOCH, MESSAGE, NAME, 3, SHA_ABC);
    }

    private static FixtureFile.ObservedAttachment attachment(boolean complete, long offset,
                                                               long cached, long declared) {
        return new FixtureFile.ObservedAttachment(999, ACCOUNT, EPOCH, "filehelper", MESSAGE,
                NAME, complete, offset, cached, declared);
    }

    private static FixtureFile.ObservedAttachment attachment(int user, String account, long epoch,
                                                               String talker, long message, String name) {
        return new FixtureFile.ObservedAttachment(user, account, epoch, talker, message, name,
                true, 0, 3, 3);
    }

    private static FixtureFile.CachedStream unreachableCache() {
        return selected -> {
            fail("verification accessed a rejected attachment");
            return null;
        };
    }

    private static FixtureFile.Result verifyWithoutOpen(FixtureFile.ObservedAttachment candidate) {
        return FixtureFile.verify(expectation(), candidate, unreachableCache());
    }

    private static void assertStream(FixtureFile.Result result, byte[] bytes) {
        TrackedStream stream = new TrackedStream(bytes);
        assertEquals(result, FixtureFile.verify(expectation(), attachment(true, 0, 3, 3),
                selected -> stream));
        assertTrue(stream.closed);
    }

    private static void expectInvalid(Runnable action) {
        try {
            action.run();
            fail("accepted invalid fixture authorization");
        } catch (IllegalArgumentException expected) {
            // Fixture metadata is rejected before a cache adapter can be called.
        }
    }

    private static final class TrackedStream extends ByteArrayInputStream {
        private boolean closed;

        private TrackedStream(byte[] bytes) {
            super(bytes);
        }

        private int bytesRead() {
            return pos;
        }

        @Override
        public void close() {
            closed = true;
        }
    }
}
