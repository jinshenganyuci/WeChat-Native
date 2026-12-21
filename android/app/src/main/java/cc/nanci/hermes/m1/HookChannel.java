package cc.nanci.hermes.m1;

import java.io.Closeable;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.CharBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.Arrays;
import javax.net.ssl.KeyManager;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLHandshakeException;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;
import org.json.JSONException;
import org.json.JSONObject;
import org.json.JSONTokener;

/** One authenticated connection. A failed exchange permanently closes this channel. */
final class HookChannel implements Closeable {
    private static final int PORT = 38673;
    private static final int CONNECT_TIMEOUT_MS = 3000;
    private static final int READ_TIMEOUT_MS = 16000;
    private static final int MAX_FRAME_BYTES = 196608;
    private static final String TLS_VERSION = "TLSv1.3";

    private final SSLSocket socket;
    private final DataInputStream input;
    private final OutputStream output;

    HookChannel(byte[] pin, byte[] secret) throws Exception {
        PinnedTrustManager trust = new PinnedTrustManager(pin);
        if (secret == null || secret.length != 32) {
            throw new IllegalArgumentException("Invalid channel secret length");
        }
        SSLContext context = SSLContext.getInstance(TLS_VERSION);
        context.init(new KeyManager[0], new TrustManager[] {trust}, null);
        InetAddress address = InetAddress.getByAddress(new byte[] {127, 0, 0, 1});
        Socket tcp = new Socket(Proxy.NO_PROXY);
        SSLSocket tls = null;
        byte[] credential = secret.clone();
        boolean authenticated = false;
        try {
            tcp.setTcpNoDelay(true);
            tcp.setSoTimeout(READ_TIMEOUT_MS);
            tcp.connect(new InetSocketAddress(address, PORT), CONNECT_TIMEOUT_MS);
            tls = (SSLSocket) context.getSocketFactory().createSocket(
                    tcp, address.getHostAddress(), PORT, true);
            tls.setEnabledProtocols(new String[] {TLS_VERSION});
            tls.setSoTimeout(READ_TIMEOUT_MS);
            tls.startHandshake();
            if (!TLS_VERSION.equals(tls.getSession().getProtocol())) {
                throw new SSLHandshakeException("Unexpected channel protocol");
            }
            input = new DataInputStream(tls.getInputStream());
            output = tls.getOutputStream();
            output.write(credential);
            output.flush();
            if (input.readUnsignedByte() != 0x01) {
                throw new IOException("Channel authentication failed");
            }
            socket = tls;
            authenticated = true;
        } finally {
            Arrays.fill(credential, (byte) 0);
            if (!authenticated) {
                closeQuietly(tls);
                closeQuietly(tcp);
            }
        }
    }

    JSONObject call(JSONObject request) throws Exception {
        return call(request, null, 0);
    }

    /** One bounded binary suffix, covered by the same pinned TLS stream as its JSON header. */
    synchronized JSONObject call(JSONObject request, byte[] bytes, int length) throws Exception {
        boolean received = false;
        try {
            if (socket.isClosed()) {
                throw new IOException("Channel closed");
            }
            if (request != null && !validSuffix("piece".equals(request.optString("op")),
                    request.optLong("length", 0), bytes, length)) {
                throw new IOException("Invalid binary suffix");
            }
            String json = request == null ? null : request.toString();
            if (json == null || json.length() > MAX_FRAME_BYTES) {
                throw new IOException("Invalid channel request");
            }
            ByteBuffer payload = StandardCharsets.UTF_8.newEncoder().encode(CharBuffer.wrap(json));
            int size = checkedLength(payload.remaining());
            byte[] frame = ByteBuffer.allocate(4 + size).putInt(size).put(payload).array();
            output.write(frame);
            if (bytes != null) output.write(bytes, 0, length);
            output.flush();

            byte[] body = new byte[checkedLength(input.readInt())];
            input.readFully(body);
            String reply = StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(body)).toString();
            JSONTokener parser = new JSONTokener(reply);
            JSONObject result = new JSONObject(parser);
            while (parser.more()) {
                char c = parser.next();
                if (c != ' ' && c != '\t' && c != '\n' && c != '\r') {
                    throw new IOException("Trailing channel reply data");
                }
            }
            received = true;
            return result;
        } catch (JSONException ignored) {
            // Android's parser messages may contain the entire reply.
            throw new IOException("Invalid channel reply");
        } finally {
            if (!received) {
                close();
            }
        }
    }

    static boolean validSuffix(boolean piece, long declared, byte[] bytes, int length) {
        if (!piece) return bytes == null && length == 0 && declared == 0;
        return bytes != null && length == declared && length > 0 && length <= 96 * 1024
                && length <= bytes.length;
    }

    private static int checkedLength(int length) throws IOException {
        if (length < 1 || length > MAX_FRAME_BYTES) {
            throw new IOException("Invalid channel frame length");
        }
        return length;
    }

    @Override
    public void close() {
        closeQuietly(socket);
    }

    private static void closeQuietly(Closeable target) {
        if (target != null) {
            try {
                target.close();
            } catch (IOException | RuntimeException ignored) {
                // Preserve the original failure.
            }
        }
    }

    static final class PinnedTrustManager implements X509TrustManager {
        private final byte[] pin;

        PinnedTrustManager(byte[] pin) {
            if (pin == null || pin.length != 32) {
                throw new IllegalArgumentException("Invalid certificate pin length");
            }
            this.pin = pin.clone();
        }

        @Override
        public void checkServerTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            if (chain == null || chain.length != 1 || chain[0] == null) {
                throw new CertificateException("Expected a single server certificate");
            }
            X509Certificate leaf = chain[0];
            leaf.checkValidity();
            try {
                byte[] digest = MessageDigest.getInstance("SHA-256").digest(leaf.getEncoded());
                if (!MessageDigest.isEqual(pin, digest)) {
                    throw new CertificateException("Server certificate mismatch");
                }
            } catch (NoSuchAlgorithmException unavailable) {
                throw new CertificateException("Cannot verify server certificate", unavailable);
            }
        }

        @Override
        public void checkClientTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            throw new CertificateException("Client certificates are not accepted");
        }

        @Override
        public X509Certificate[] getAcceptedIssuers() {
            return new X509Certificate[0];
        }
    }
}
