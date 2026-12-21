package cc.nanci.hermes.m1.pairing;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Bounded, small local pairing protocol. It never accepts arbitrary commands. */
final class PairingWire {
    enum Command {
        STATUS("status"), ISSUE("issue"), REVOKE("revoke"),
        EXTERNAL_ON("external_on"), EXTERNAL_OFF("external_off");

        private final String name;

        Command(String name) {
            this.name = name;
        }

        byte[] request(String marker) throws IOException {
            if (this == EXTERNAL_ON) {
                if (!marker.matches("[0-9a-f]{32}")) throw new IOException("Missing local approval marker");
                return (name + " " + marker + "\n").getBytes(StandardCharsets.US_ASCII);
            }
            if (!marker.isEmpty()) throw new IOException("Unexpected local approval marker");
            return (name + "\n").getBytes(StandardCharsets.US_ASCII);
        }
    }

    enum External {
        UNSUPPORTED, UNAVAILABLE, OFF, ON, INACTIVE, BLOCKED;

        static External parse(String value) throws IOException {
            switch (value) {
                case "": return UNSUPPORTED;
                case "unavailable": return UNAVAILABLE;
                case "off": return OFF;
                case "on": return ON;
                case "inactive": return INACTIVE;
                case "blocked": return BLOCKED;
                default: throw new IOException("Invalid local authorization state");
            }
        }
    }

    private static final int MAX_REPLY = 2048;
    private static final Pattern ADDRESS = Pattern.compile(
            "([0-9]{1,3})\\.([0-9]{1,3})\\.([0-9]{1,3})\\.([0-9]{1,3}):([1-9][0-9]{0,4})");
    private static final String BASE64URL_32 = "[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]";
    private static final Pattern TOKEN = Pattern.compile(
            "WN1\\.([1-9][0-9]{0,4})\\." + BASE64URL_32 + "\\." + BASE64URL_32);

    private PairingWire() {}

    interface Deadline {
        void apply() throws IOException;
    }

    static String readLine(InputStream input, Deadline limit) throws IOException {
        ByteArrayOutputStream line = new ByteArrayOutputStream(256);
        while (line.size() <= MAX_REPLY) {
            limit.apply();
            int b = input.read();
            if (b == '\n') {
                return StandardCharsets.UTF_8.newDecoder()
                        .onMalformedInput(CodingErrorAction.REPORT)
                        .onUnmappableCharacter(CodingErrorAction.REPORT)
                        .decode(ByteBuffer.wrap(line.toByteArray())).toString();
            }
            if (b < 0x20 || b == 0x7f) break;
            line.write(b);
        }
        throw new IOException("Invalid pairing response");
    }

    static boolean validAddress(String value) {
        Matcher m = ADDRESS.matcher(value);
        if (!m.matches() || Integer.parseInt(m.group(5)) > 65535) return false;
        for (int part = 1; part <= 4; part++) {
            String raw = m.group(part);
            if (Integer.parseInt(raw) > 255 || (raw.length() > 1 && raw.charAt(0) == '0')) return false;
        }
        int first = Integer.parseInt(m.group(1)), second = Integer.parseInt(m.group(2));
        return first == 10 || (first == 172 && second >= 16 && second <= 31)
                || (first == 192 && second == 168);
    }

    static boolean validToken(String value, String address, int ttl) {
        if (!validAddress(address) || ttl <= 0 || ttl > 300) return false;
        Matcher m = TOKEN.matcher(value);
        return m.matches() && m.group(1).equals(address.substring(address.indexOf(':') + 1));
    }

    static String safeLabel(String value) {
        // Do not display an arbitrary value from IPC in the binding summary.
        if (value.length() > 32 || value.startsWith("WN1") || !value.matches("[\\p{L}\\p{N} ._\\-]+")) {
            return "Hermes";
        }
        return value.trim().isEmpty() ? "Hermes" : value.trim();
    }
}
