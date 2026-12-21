package cc.nanci.hermes.m1;

import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Movie;
import android.os.Process;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardOpenOption;
import java.util.Collections;

import cc.nanci.hermes.m1.media.AnimatedGif;
import cc.nanci.hermes.m1.media.FixtureFile;
import cc.nanci.hermes.m1.mention.InboundGroupMention;

/** Local debug app_process entry point. All three samples are synthetic and hard-coded. */
public final class DeviceFixtures {
    private static final int TEST_UID = 99910048;
    private static final String SAMPLE_ACCOUNT = "fixture_bot";
    private static final String SAMPLE_GROUP = "12345@chatroom";
    private static final String SAMPLE_SENDER = "fixture_sender";

    private DeviceFixtures() {}

    public static void main(String[] args) {
        if (Process.myUid() != TEST_UID || args.length != 0) {
            System.err.println("fixtures denied");
            System.exit(2);
            return;
        }
        String stage = "gif";
        try {
            verifyGif();
            System.out.println("fixture gif decoded_frames=2 distinct=true");
            stage = "file";
            verifyFile();
            System.out.println("fixture file sha256=verified removed=true");
            stage = "mention";
            verifyMention();
            System.out.println("fixture mention native=true typed=false");
        } catch (Exception | LinkageError failure) {
            System.err.println("fixture " + stage + " failed " + failure.getClass().getSimpleName());
            System.exit(1);
        }
    }

    @SuppressWarnings("deprecation") // Movie permits deterministic time sampling without a UI thread.
    private static void verifyGif() throws IOException {
        // GIF89a, black and white global table. Each image occupies 1 pixel for 100 ms.
        byte[] gif = {
                'G', 'I', 'F', '8', '9', 'a', 1, 0, 1, 0, (byte) 0x80, 0, 0,
                0, 0, 0, -1, -1, -1,
                0x21, (byte) 0xf9, 4, 0, 10, 0, 0, 0,
                0x2c, 0, 0, 0, 0, 1, 0, 1, 0, 0, 2, 2, 0x44, 1, 0,
                0x21, (byte) 0xf9, 4, 0, 10, 0, 0, 0,
                0x2c, 0, 0, 0, 0, 1, 0, 1, 0, 0, 2, 2, 0x4c, 1, 0, 0x3b
        };
        AnimatedGif.Result parsed = AnimatedGif.inspect(new ByteArrayInputStream(gif));
        require(parsed.width == 1 && parsed.height == 1 && parsed.frameCount == 2
                && parsed.declaredDurationMillis == 200 && parsed.byteCount == gif.length);
        Movie movie = Movie.decodeByteArray(gif, 0, gif.length);
        require(movie != null && movie.width() == 1 && movie.height() == 1);
        Bitmap pixel = Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888);
        try {
            Canvas canvas = new Canvas(pixel);
            movie.setTime(50);
            movie.draw(canvas, 0, 0);
            require(pixel.getPixel(0, 0) == Color.BLACK);
            pixel.eraseColor(Color.TRANSPARENT);
            movie.setTime(150);
            movie.draw(canvas, 0, 0);
            require(pixel.getPixel(0, 0) == Color.WHITE);
        } finally {
            pixel.recycle();
        }
    }

    private static void verifyFile() throws IOException {
        Path home = Paths.get("/data/user/999/cc.nanci.hermes.m1");
        Path directory = home.resolve("m1diag");
        require(Files.isDirectory(home, LinkOption.NOFOLLOW_LINKS));
        Files.createDirectories(directory);
        require(Files.isDirectory(directory, LinkOption.NOFOLLOW_LINKS));
        Path file = Files.createTempFile(directory, "fixture-", ".bin");
        try {
            Files.write(file, new byte[] {'a', 'b', 'c'}, StandardOpenOption.WRITE,
                    LinkOption.NOFOLLOW_LINKS);
            String name = file.getFileName().toString();
            // Published SHA-256 test vector for the three bytes "abc".
            FixtureFile.Expectation expected = new FixtureFile.Expectation(999, SAMPLE_ACCOUNT,
                    1, 1, name, 3, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
            FixtureFile.ObservedAttachment observed = new FixtureFile.ObservedAttachment(
                    999, SAMPLE_ACCOUNT, 1, "filehelper", 1, name, true, 0, Files.size(file), 3);
            require(FixtureFile.verify(expected, observed,
                    ignored -> Files.newInputStream(file, LinkOption.NOFOLLOW_LINKS))
                    == FixtureFile.Result.VERIFIED);
        } finally {
            Files.delete(file);
        }
    }

    private static void verifyMention() {
        String xml = "<msgsource><atuserlist><![CDATA[" + SAMPLE_ACCOUNT + "]]></atuserlist></msgsource>";
        require(authorized(frame(xml)));
        require(!authorized(frame("@" + SAMPLE_ACCOUNT + " hello")));
        require(!authorized(frame("<msgsource><text>@" + SAMPLE_ACCOUNT + " hello</text></msgsource>")));
    }

    private static boolean authorized(byte[] buffer) {
        return InboundGroupMention.isAuthorizedMention(InboundGroupMention.Direction.INBOUND,
                SAMPLE_ACCOUNT, SAMPLE_GROUP, SAMPLE_SENDER, buffer, SAMPLE_ACCOUNT, SAMPLE_GROUP,
                Collections.singleton(SAMPLE_SENDER));
    }

    private static byte[] frame(String source) {
        byte[] xml = source.getBytes(StandardCharsets.UTF_8);
        return ByteBuffer.allocate(10 + xml.length)
                .put((byte) '{').putShort((short) 0).putInt(7)
                .putShort((short) xml.length).put(xml).put((byte) '}').array();
    }

    private static void require(boolean condition) {
        if (!condition) throw new IllegalStateException();
    }
}
