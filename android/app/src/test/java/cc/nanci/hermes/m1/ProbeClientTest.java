package cc.nanci.hermes.m1;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.io.IOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.junit.Test;

public final class ProbeClientTest {
    private static final int IO_TIMEOUT_MS = 3000;
    private static final int SERVER_TIMEOUT_MS = 5000;
    private static final SecureRandom RANDOM = new SecureRandom();

    @Test
    public void requiresExactModuleUidIncludingAndroidUser() throws Exception {
        ProbeClient.requirePeerUid(99910048);
        for (int uid : new int[] {-1, 0, 2000, 10048, 99910047, 99910049}) {
            IOException failure = expectFailure(IOException.class,
                    () -> ProbeClient.requirePeerUid(uid));
            assertEquals("Untrusted probe peer", failure.getMessage());
        }
    }

    @Test
    public void defaultTransportValidatesBeforeOpeningLocalSocket() throws Exception {
        expectFailure(IOException.class, () -> ProbeClient.exchange(null, "PING"));
        expectFailure(IOException.class, () -> ProbeClient.exchange(new byte[32], "READY 0 3240"));
    }

    @Test
    public void exchangesPingAndReadyUsingAuthenticatedFrames() throws Exception {
        assertEquals("PONG", exchange("PING", (socket, key) -> {
            Wire wire = authenticate(socket, key, "PING");
            wire.reply("PONG", false);
            assertEquals(-1, wire.input.read());
        }));
        assertEquals("ACK", exchange("READY 999 3240", (socket, key) -> {
            Wire wire = authenticate(socket, key, "READY 999 3240");
            wire.reply("ACK", false);
            assertEquals(-1, wire.input.read());
        }));
    }

    @Test
    public void pairedExchangeRequiresExactAuthenticatedResponse() throws Exception {
        String command = "PAIR_READY 999 3240";
        assertEquals("PAIR_ACK", exchange(command, (socket, key) ->
            authenticate(socket, key, command).reply("PAIR_ACK", false)));
        expectFailure(IOException.class, () -> exchange(command, (socket, key) ->
            authenticate(socket, key, command).reply("ACK", false)));
    }

    @Test
    public void rejectsIncorrectServerAuthenticationBeforeSendingRequest() throws Exception {
        IOException failure = expectFailure(IOException.class,
                () -> exchange("PING", (socket, key) -> {
                    Wire wire = handshake(socket, key);
                    wire.writeServerTag(true);
                    assertEquals(-1, wire.input.read());
                }));
        assertEquals("Probe server authentication failed", failure.getMessage());
    }

    @Test
    public void rejectsResponseWithIncorrectAuthentication() throws Exception {
        IOException failure = expectFailure(IOException.class,
                () -> exchange("PING", (socket, key) -> {
                    Wire wire = authenticate(socket, key, "PING");
                    wire.reply("PONG", true);
                }));
        assertEquals("Probe response authentication failed", failure.getMessage());
    }

    @Test
    public void rejectsUnexpectedAuthenticatedPayloadWithoutEchoingIt() throws Exception {
        IOException failure = expectFailure(IOException.class,
                () -> exchange("PING", (socket, key) -> {
                    Wire wire = authenticate(socket, key, "PING");
                    wire.reply("unrecognized-payload", false);
                }));
        assertEquals("Unexpected probe response", failure.getMessage());
    }

    @Test
    public void rejectsInvalidResponseLengthsBeforeReadingBody() throws Exception {
        for (int size : new int[] {0, 1025, 0x80000000}) {
            IOException failure = expectFailure(IOException.class,
                    () -> exchange("PING", (socket, key) -> {
                        Wire wire = authenticate(socket, key, "PING");
                        wire.output.writeInt(size);
                        wire.output.flush();
                        assertEquals(-1, wire.input.read());
                    }));
            assertEquals("Invalid probe response length", failure.getMessage());
        }
    }

    @Test
    public void rejectsTruncatedResponse() throws Exception {
        expectFailure(EOFException.class, () -> exchange("PING", (socket, key) -> {
            Wire wire = authenticate(socket, key, "PING");
            wire.output.writeInt(4);
            wire.output.write(ascii("PO"));
            wire.output.flush();
        }));
    }

    @Test
    public void timesOutWhenPeerDoesNotSendNonce() throws Exception {
        expectFailure(SocketTimeoutException.class, () -> exchange("PING", 500, (socket, key) -> {
            // Keeping the socket open until the client disconnects avoids an early EOF.
            assertEquals(-1, socket.getInputStream().read());
        }));
    }

    @Test
    public void validatesRequestAndKeyBeforeConnecting() throws Exception {
        IOException invalidRequest = expectFailure(IOException.class,
                () -> ProbeClient.exchangeAtPort(new byte[32], "READY 0 3240", 1, 500));
        assertEquals("Unsupported probe request", invalidRequest.getMessage());

        IOException invalidKey = expectFailure(IOException.class,
                () -> ProbeClient.exchangeAtPort(new byte[31], "PING", 1, 500));
        assertEquals("Invalid probe key length", invalidKey.getMessage());
    }

    private static String exchange(String request, ServerHandler handler) throws Exception {
        return exchange(request, IO_TIMEOUT_MS, handler);
    }

    private static String exchange(String request, int timeoutMs, ServerHandler handler)
            throws Exception {
        byte[] key = random32();
        try (ServerSocket listener = new ServerSocket()) {
            InetAddress loopback = InetAddress.getByAddress(new byte[] {127, 0, 0, 1});
            listener.bind(new InetSocketAddress(loopback, 0));
            listener.setSoTimeout(SERVER_TIMEOUT_MS);
            FutureTask<Void> served = new FutureTask<>(() -> {
                try (Socket socket = listener.accept()) {
                    socket.setSoTimeout(SERVER_TIMEOUT_MS);
                    handler.run(socket, key);
                }
                return null;
            });
            Thread thread = new Thread(served, "m1-java-probe-fixture");
            thread.setDaemon(true);
            thread.start();
            try {
                return ProbeClient.exchangeAtPort(key, request, listener.getLocalPort(), timeoutMs);
            } finally {
                served.get(SERVER_TIMEOUT_MS + 1000, TimeUnit.MILLISECONDS);
            }
        }
    }

    private static Wire authenticate(Socket socket, byte[] key, String expectedRequest)
            throws Exception {
        Wire wire = handshake(socket, key);
        wire.writeServerTag(false);
        wire.readRequest(expectedRequest);
        return wire;
    }

    private static Wire handshake(Socket socket, byte[] key) throws Exception {
        Wire wire = new Wire(socket, key);
        wire.output.write(wire.serverNonce);
        wire.output.flush();
        wire.input.readFully(wire.clientNonce);
        byte[] clientTag = new byte[32];
        wire.input.readFully(clientTag);
        assertTrue("Invalid client authentication tag",
                MessageDigest.isEqual(wire.tag("m1/client"), clientTag));
        return wire;
    }

    private static <T extends IOException> T expectFailure(Class<T> type, IoAction action)
            throws Exception {
        try {
            action.run();
        } catch (IOException failure) {
            if (!type.isInstance(failure)) {
                throw failure;
            }
            return type.cast(failure);
        }
        throw new AssertionError("Expected " + type.getSimpleName());
    }

    private static byte[] random32() {
        byte[] bytes = new byte[32];
        RANDOM.nextBytes(bytes);
        return bytes;
    }

    private static byte[] ascii(String value) {
        return value.getBytes(StandardCharsets.US_ASCII);
    }

    private interface IoAction {
        void run() throws Exception;
    }

    private interface ServerHandler {
        void run(Socket socket, byte[] key) throws Exception;
    }

    private static final class Wire {
        final DataInputStream input;
        final DataOutputStream output;
        final byte[] serverNonce = random32();
        final byte[] clientNonce = new byte[32];
        final byte[] key;

        Wire(Socket socket, byte[] key) throws IOException {
            this.input = new DataInputStream(socket.getInputStream());
            this.output = new DataOutputStream(socket.getOutputStream());
            this.key = key;
        }

        void writeServerTag(boolean corruptTag) throws Exception {
            byte[] tag = tag("m1/server");
            if (corruptTag) {
                tag[0] ^= 1;
            }
            output.write(tag);
            output.flush();
        }

        void readRequest(String expectedRequest) throws Exception {
            byte[] length = new byte[4];
            input.readFully(length);
            int count = ByteBuffer.wrap(length).getInt();
            assertTrue("Request size outside protocol bounds", count >= 1 && count <= 1024);
            byte[] payload = new byte[count];
            input.readFully(payload);
            byte[] tag = new byte[32];
            input.readFully(tag);
            assertTrue("Invalid request authentication tag",
                    MessageDigest.isEqual(tag("m1/request", length, payload), tag));
            assertTrue("Unexpected request payload", Arrays.equals(ascii(expectedRequest), payload));
        }

        void reply(String text, boolean corruptTag) throws Exception {
            byte[] body = ascii(text);
            byte[] length = ByteBuffer.allocate(4).putInt(body.length).array();
            byte[] tag = tag("m1/response", length, body);
            if (corruptTag) {
                tag[0] ^= 1;
            }
            output.write(length);
            output.write(body);
            output.write(tag);
            output.flush();
        }

        byte[] tag(String purpose, byte[]... frame) throws Exception {
            Mac hmac = Mac.getInstance("HmacSHA256");
            hmac.init(new SecretKeySpec(key, "HmacSHA256"));
            hmac.update(ascii(purpose));
            hmac.update(serverNonce);
            hmac.update(clientNonce);
            for (byte[] bytes : frame) {
                hmac.update(bytes);
            }
            return hmac.doFinal();
        }
    }
}
