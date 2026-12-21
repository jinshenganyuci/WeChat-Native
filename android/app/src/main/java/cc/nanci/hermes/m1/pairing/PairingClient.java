package cc.nanci.hermes.m1.pairing;

import android.net.Credentials;
import android.net.LocalSocket;
import android.net.LocalSocketAddress;
import android.os.Process;
import android.os.UserHandle;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.SocketTimeoutException;
import java.util.concurrent.TimeUnit;

import cc.nanci.hermes.m1.BuildConfig;

final class PairingClient {
    private static final String SOCKET = "cc.nanci.hermes.pair.v1";
    private static final int DAEMON_UID = BuildConfig.PAIRING_DAEMON_UID;
    private static final int DEADLINE_MS = 2600;

    static boolean allowedUser() {
        // The launcher and the managed WeChat may live in different Android users.
        // Only the remote peer must match the provisioned daemon UID.
        return Process.myUserHandle().equals(
                UserHandle.getUserHandleForUid(BuildConfig.PAIRING_PANEL_USER * 100000));
    }

    static final class Reply {
        final String address;
        final boolean paired;
        final boolean connected;
        final String label;
        final String token;
        final int ttl;
        final PairingWire.External external;
        final boolean legacy;
        final String marker;

        Reply(String address, boolean paired, boolean connected, String label, String token, int ttl,
              PairingWire.External external, boolean legacy, String marker) {
            this.address = address;
            this.paired = paired;
            this.connected = connected;
            this.label = label;
            this.token = token;
            this.ttl = ttl;
            this.external = external;
            this.legacy = legacy;
            this.marker = marker;
        }

        Reply withoutToken() {
            return new Reply(address, paired, connected, label, "", 0, external, legacy, marker);
        }
    }

    Reply request(PairingWire.Command command, String expected) throws IOException {
        if (!allowedUser()) throw new IOException("Unavailable for this Android user");
        long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(DEADLINE_MS);
        try (LocalSocket socket = new LocalSocket()) {
            InputStream input = new BufferedInputStream(socket.getInputStream());
            socket.setSoTimeout(DEADLINE_MS);
            socket.connect(new LocalSocketAddress(SOCKET, LocalSocketAddress.Namespace.ABSTRACT));
            Credentials peer = socket.getPeerCredentials();
            if (peer == null || peer.getUid() != DAEMON_UID) throw new IOException("Unexpected daemon uid");
            socket.getOutputStream().write(command.request(expected));
            JSONObject body = new JSONObject(PairingWire.readLine(input, () -> {
                long ms = TimeUnit.NANOSECONDS.toMillis(deadline - System.nanoTime());
                if (ms <= 0) throw new SocketTimeoutException("Pairing response timed out");
                socket.setSoTimeout((int) ms);
            }));
            if (!Boolean.TRUE.equals(body.opt("ok"))) throw new IOException("Daemon refused pairing request");
            String address = optionalString(body, "address");
            if (!address.isEmpty() && !PairingWire.validAddress(address)) throw new IOException("Invalid LAN address");
            boolean paired = requiredBoolean(body, "paired");
            boolean connected = requiredBoolean(body, "connected");
            if (connected && !paired) throw new IOException("Invalid pairing state");
            String label = paired ? PairingWire.safeLabel(optionalString(body, "label")) : "";
            String token = optionalString(body, "token");
            PairingWire.External external = PairingWire.External.parse(optionalString(body, "external"));
            String marker = optionalString(body, "external_marker");
            if (external == PairingWire.External.OFF && (!paired || !marker.matches("[0-9a-f]{32}"))) {
                external = PairingWire.External.UNAVAILABLE;
            }
            boolean legacy = body.has("external_legacy") && requiredBoolean(body, "external_legacy");
            if (command == PairingWire.Command.ISSUE) {
                Object expiry = body.opt("ttl_seconds");
                int ttl = expiry instanceof Integer ? (Integer) expiry : 0;
                if (!PairingWire.validToken(token, address, ttl)) throw new IOException("Invalid pairing token");
                return new Reply(address, paired, connected, label, token, ttl, external, legacy, marker);
            }
            if (!token.isEmpty()) throw new IOException("Unexpected pairing token");
            if ((command == PairingWire.Command.EXTERNAL_ON && external != PairingWire.External.ON)
                    || (command == PairingWire.Command.EXTERNAL_OFF && external != PairingWire.External.OFF
                        && external != PairingWire.External.UNAVAILABLE)) {
                throw new IOException("Local authorization change could not be verified");
            }
            return new Reply(address, paired, connected, label, "", 0, external, legacy, marker);
        } catch (JSONException ex) {
            throw new IOException("Malformed pairing response");
        }
    }

    private static String optionalString(JSONObject body, String key) throws IOException {
        Object value = body.opt(key);
        if (value == null) return "";
        if (value instanceof String) return (String) value;
        throw new IOException("Invalid pairing field");
    }

    private static boolean requiredBoolean(JSONObject body, String key) throws IOException {
        Object value = body.opt(key);
        if (value instanceof Boolean) return (Boolean) value;
        throw new IOException("Missing pairing state");
    }
}
