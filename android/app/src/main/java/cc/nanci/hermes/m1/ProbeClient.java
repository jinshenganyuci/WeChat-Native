package cc.nanci.hermes.m1;

import android.net.Credentials;
import android.net.LocalSocket;
import android.net.LocalSocketAddress;
import java.io.EOFException;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.concurrent.TimeUnit;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/** One authenticated exchange with the local M1 daemon. */
public final class ProbeClient {
    static final String SOCKET_NAME = "cc.nanci.hermes.m1.999.v1";
    // Pinned to the M1 module installation on the test device, Android user 999.
    static final int MODULE_UID = 99910048;
    private static final int TIMEOUT_MS = 3000;
    private static final int KEY_BYTES = 32;
    private static final int NONCE_BYTES = 32;
    private static final int TAG_BYTES = 32;
    private static final int MAX_PAYLOAD_BYTES = 1024;
    private static final String MAC_ALGORITHM = "HmacSHA256";
    private static final SecureRandom RANDOM = new SecureRandom();

    private ProbeClient() {}

    /** Explicit local pairing diagnostic only. Possession of the key does not prove peer UID. */
    static String exchangePaired(byte[] key) throws IOException {
        return exchangeAtPort(key, "PAIR_READY 999 3240", 38672, TIMEOUT_MS);
    }

    public static String exchange(byte[] key, String request) throws IOException {
        String expected = validate(key, request);
        long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(TIMEOUT_MS);
        try (LocalSocket socket = new LocalSocket()) {
            // Open the descriptor before setting timeouts. Android's two-argument
            // LocalSocket.connect is unsupported. No bytes are read before the UID check.
            InputStream input = socket.getInputStream();
            socket.setSoTimeout(TIMEOUT_MS);
            socket.connect(new LocalSocketAddress(SOCKET_NAME,
                    LocalSocketAddress.Namespace.ABSTRACT));
            Credentials peer = socket.getPeerCredentials();
            requirePeerUid(peer == null ? -1 : peer.getUid());
            return exchangeFrames(key, request, expected, input, socket.getOutputStream(),
                    socket::setSoTimeout, deadline);
        }
    }

    static void requirePeerUid(int uid) throws IOException {
        if (uid != MODULE_UID) {
            throw new IOException("Untrusted probe peer");
        }
    }

    // Explicit test transport. An Android IPC failure never falls back to TCP.
    static String exchangeAtPort(byte[] key, String request, int port, int timeoutMs)
            throws IOException {
        String expected = validate(key, request);
        if (port < 1 || port > 65535 || timeoutMs < 1) {
            throw new IOException("Invalid probe connection parameters");
        }
        try (Socket socket = new Socket(Proxy.NO_PROXY)) {
            InetAddress loopback = InetAddress.getByAddress(new byte[] {127, 0, 0, 1});
            long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs);
            socket.connect(new InetSocketAddress(loopback, port), timeoutMs);
            return exchangeFrames(key, request, expected, socket.getInputStream(),
                    socket.getOutputStream(), socket::setSoTimeout, deadline);
        }
    }

    private static String validate(byte[] key, String request) throws IOException {
        if (key == null || key.length != KEY_BYTES) {
            throw new IOException("Invalid probe key length");
        }
        if ("PING".equals(request)) {
            return "PONG";
        }
        if ("READY 999 3240".equals(request)) {
            return "ACK";
        }
        if ("PAIR_READY 999 3240".equals(request)) {
            return "PAIR_ACK";
        }
        throw new IOException("Unsupported probe request");
    }

    private interface TimeoutSetter {
        void set(int milliseconds) throws IOException;
    }

    private static String exchangeFrames(byte[] key, String request, String expected,
            InputStream input, OutputStream output, TimeoutSetter timeout, long deadline)
            throws IOException {
        byte[] keyCopy = key.clone();
        try {
            Mac mac = Mac.getInstance(MAC_ALGORITHM);
            mac.init(new SecretKeySpec(keyCopy, MAC_ALGORITHM));
            byte[] clientNonce = new byte[NONCE_BYTES];
            RANDOM.nextBytes(clientNonce);

            byte[] serverNonce = new byte[NONCE_BYTES];
            readFully(timeout, input, serverNonce, deadline);
            byte[] clientTag = tag(mac, "m1/client", serverNonce, clientNonce);
            byte[] hello = new byte[NONCE_BYTES + TAG_BYTES];
            System.arraycopy(clientNonce, 0, hello, 0, NONCE_BYTES);
            System.arraycopy(clientTag, 0, hello, NONCE_BYTES, TAG_BYTES);
            output.write(hello);

            byte[] serverTag = new byte[TAG_BYTES];
            readFully(timeout, input, serverTag, deadline);
            if (!MessageDigest.isEqual(tag(mac, "m1/server", serverNonce, clientNonce),
                    serverTag)) {
                throw new IOException("Probe server authentication failed");
            }

            byte[] requestBytes = request.getBytes(StandardCharsets.US_ASCII);
            int requestLength = requestBytes.length;
            byte[] length = new byte[] {
                (byte) (requestLength >>> 24), (byte) (requestLength >>> 16),
                (byte) (requestLength >>> 8), (byte) requestLength
            };
            byte[] requestTag = tag(mac, "m1/request", serverNonce, clientNonce,
                    length, requestBytes);
            byte[] frame = new byte[length.length + requestLength + TAG_BYTES];
            System.arraycopy(length, 0, frame, 0, length.length);
            System.arraycopy(requestBytes, 0, frame, length.length, requestLength);
            System.arraycopy(requestTag, 0, frame, length.length + requestLength, TAG_BYTES);
            output.write(frame);

            readFully(timeout, input, length, deadline);
            long responseLength = ((length[0] & 0xffL) << 24) | ((length[1] & 0xffL) << 16)
                    | ((length[2] & 0xffL) << 8) | (length[3] & 0xffL);
            if (responseLength < 1 || responseLength > MAX_PAYLOAD_BYTES) {
                throw new IOException("Invalid probe response length");
            }
            byte[] responseBytes = new byte[(int) responseLength];
            byte[] responseTag = new byte[TAG_BYTES];
            readFully(timeout, input, responseBytes, deadline);
            readFully(timeout, input, responseTag, deadline);
            if (!MessageDigest.isEqual(tag(mac, "m1/response", serverNonce, clientNonce,
                    length, responseBytes), responseTag)) {
                throw new IOException("Probe response authentication failed");
            }
            if (!Arrays.equals(expected.getBytes(StandardCharsets.US_ASCII), responseBytes)) {
                throw new IOException("Unexpected probe response");
            }
            return expected;
        } catch (GeneralSecurityException ignored) {
            throw new IOException("Probe authentication unavailable");
        } finally {
            Arrays.fill(keyCopy, (byte) 0);
        }
    }

    private static byte[] tag(Mac mac, String domain, byte[]... parts) {
        mac.update(domain.getBytes(StandardCharsets.US_ASCII));
        for (byte[] part : parts) {
            mac.update(part);
        }
        return mac.doFinal();
    }

    private static void readFully(TimeoutSetter timeout, InputStream input, byte[] bytes, long deadline)
            throws IOException {
        int offset = 0;
        while (offset < bytes.length) {
            long remaining = deadline - System.nanoTime();
            if (remaining <= 0) {
                throw new SocketTimeoutException("Probe exchange timed out");
            }
            long millis = TimeUnit.NANOSECONDS.toMillis(remaining);
            timeout.set((int) Math.max(1, millis));
            int count = input.read(bytes, offset, bytes.length - offset);
            if (count < 0) {
                throw new EOFException("Incomplete probe exchange");
            }
            offset += count;
        }
    }

    public static void main(String[] args) {
        if (args.length != 1) {
            System.err.println("Expected one probe key file path");
            System.exit(2);
            return;
        }

        byte[] key = new byte[KEY_BYTES];
        boolean ok = false;
        try {
            try (InputStream input = new FileInputStream(args[0])) {
                for (int offset = 0; offset < key.length;) {
                    int count = input.read(key, offset, key.length - offset);
                    if (count < 0) {
                        throw new IOException("Invalid probe key length");
                    }
                    offset += count;
                }
                if (input.read() != -1) {
                    throw new IOException("Invalid probe key length");
                }
            }
            System.out.println(exchange(key, "PING"));
            ok = true;
        } catch (IOException | SecurityException ignored) {
            System.err.println("Probe failed");
        } finally {
            Arrays.fill(key, (byte) 0);
        }
        if (!ok) {
            System.exit(1);
        }
    }
}
