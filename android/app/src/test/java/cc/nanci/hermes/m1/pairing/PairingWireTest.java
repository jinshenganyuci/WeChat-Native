package cc.nanci.hermes.m1.pairing;

import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

public final class PairingWireTest {
    @Test public void externalConsentIsOptionalAndUsesFixedLocalCommands() throws IOException {
        assertEquals(PairingWire.External.UNSUPPORTED, PairingWire.External.parse(""));
        assertEquals(PairingWire.External.ON, PairingWire.External.parse("on"));
        assertEquals(PairingWire.External.OFF, PairingWire.External.parse("off"));
        assertEquals(PairingWire.External.INACTIVE, PairingWire.External.parse("inactive"));
        assertEquals(PairingWire.External.BLOCKED, PairingWire.External.parse("blocked"));
        assertEquals(PairingWire.External.UNAVAILABLE, PairingWire.External.parse("unavailable"));
        assertThrows(IOException.class, () -> PairingWire.External.parse("true"));
        String marker = "ac".repeat(16);
        assertEquals("external_on " + marker + "\n",
                new String(PairingWire.Command.EXTERNAL_ON.request(marker), StandardCharsets.US_ASCII));
        assertEquals("external_off\n", new String(PairingWire.Command.EXTERNAL_OFF.request(""), StandardCharsets.US_ASCII));
        assertEquals("status\n", new String(PairingWire.Command.STATUS.request(""), StandardCharsets.US_ASCII));
        assertThrows(IOException.class, () -> PairingWire.Command.EXTERNAL_ON.request(""));
        assertThrows(IOException.class, () -> PairingWire.Command.EXTERNAL_ON.request(marker + "\nstatus"));
        assertThrows(IOException.class, () -> PairingWire.Command.EXTERNAL_OFF.request(marker));
    }

    @Test public void acceptsOnlyCanonicalPrivateLanSocketAddresses() {
        for (String address : new String[] {"10.10.0.9:3090", "172.16.0.1:1", "172.31.0.5:65535", "192.168.1.5:38445"}) {
            assertTrue(PairingWire.validAddress(address));
        }
        for (String address : new String[] {"", "http://192.168.1.5:38445", "127.0.0.1:1", "172.32.0.1:1",
                "172.15.0.1:1", "192.168.1.5:0001", "192.168.1.5:65536", "192.168.1.256:1",
                "192.168.1.5:1/path", "192.168.001.5:1", "192.168.1.5", "[::1]:1", "10.1.1.1:0"}) {
            assertFalse(PairingWire.validAddress(address));
        }
    }

    @Test public void issueResponsePortMatchesAndLifetimeIsFiveMinutesAtMost() {
        String sample = "WN1.38445." + "A".repeat(43) + "." + "B".repeat(42) + "A";
        assertTrue(PairingWire.validToken(sample, "192.168.1.5:38445", 300));
        assertFalse(PairingWire.validToken(sample, "192.168.1.5:38443", 300));
        assertFalse(PairingWire.validToken(sample, "192.168.1.5:38445", 0));
        assertFalse(PairingWire.validToken(sample, "192.168.1.5:38445", 301));
        assertFalse(PairingWire.validToken(sample + "=", "192.168.1.5:38445", 300));
        assertFalse(PairingWire.validToken(" " + sample, "192.168.1.5:38445", 300));
        assertFalse(PairingWire.validToken(sample.substring(0, sample.length() - 1) + "B", "192.168.1.5:38445", 300));
    }

    @Test public void requiresSingleBoundedNewlineTerminatedUtf8Frame() throws IOException {
        assertEquals("状态", read("状态\n".getBytes(StandardCharsets.UTF_8)));
        for (byte[] value : new byte[][] { "partial".getBytes(StandardCharsets.US_ASCII),
                new byte[] { 'x', 0, '\n' }, new byte[] { (byte) 0xC0, '\n' } }) {
            assertThrows(IOException.class, () -> read(value));
        }
        byte[] longFrame = new byte[2050];
        Arrays.fill(longFrame, (byte) 'x');
        longFrame[longFrame.length - 1] = '\n';
        assertThrows(IOException.class, () -> read(longFrame));
        AtomicInteger checks = new AtomicInteger();
        assertThrows(IOException.class, () -> PairingWire.readLine(new ByteArrayInputStream(longFrame), () -> {
            if (checks.getAndIncrement() == 4) throw new IOException("deadline");
        }));
        assertEquals(5, checks.get());
    }

    @Test public void untrustedLabelsDoNotReachTheScreen() {
        assertEquals("Hermes 助手", PairingWire.safeLabel(" Hermes 助手 "));
        for (String value : new String[] {"WN1.abc", "h\u200fermes", "<html>", "", "a".repeat(35)}) {
            assertEquals("Hermes", PairingWire.safeLabel(value));
        }
    }

    private static String read(byte[] reply) throws IOException {
        return PairingWire.readLine(new ByteArrayInputStream(reply), () -> {});
    }
}
