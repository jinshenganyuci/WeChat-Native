package cc.nanci.hermes.m1;

import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Base64;
import javax.net.ssl.X509TrustManager;
import org.junit.Test;

public final class HookChannelTest {
    @Test public void binarySuffixOnlyForExactBoundedMediaFrames() {
        int max = 96 * 1024;
        byte[] block = new byte[max + 1];
        assertTrue(HookChannel.validSuffix(false, 0, null, 0));
        assertTrue(HookChannel.validSuffix(true, max, block, max));
        assertTrue(HookChannel.validSuffix(true, 1, block, 1));
        assertFalse(HookChannel.validSuffix(true, max+1, block, max+1));
        assertFalse(HookChannel.validSuffix(true, 0, block, 0));
        assertFalse(HookChannel.validSuffix(true, 9, block, 8));
        assertFalse(HookChannel.validSuffix(true, 4, new byte[2], 4));
        assertFalse(HookChannel.validSuffix(false, 1, block, 1));
        assertFalse(HookChannel.validSuffix(true, 1, null, 1));
    }

    // Synthetic EC leaf with a placeholder signature. This fixture exercises the trust
    // manager in isolation, never a TLS connection or a system trust store.
    private static final String LEAF_DER =
            "MIHrMIHRoAMCAQICAQEwCgYIKoZIzj0EAwIwFTETMBEGA1UEAwwKdGVzdC5sb2NhbDAgFw0x"
            + "MDAxMDEwMDAwMDBaGA8yMDk5MTIzMTIzNTk1OVowFTETMBEGA1UEAwwKdGVzdC5sb2NhbDBZ"
            + "MBMGByqGSM49AgEGCCqGSM49AwEHA0IABGsX0fLhLEJH+Lzm5WOkQPJ3A32BLeszoPShOUXY"
            + "mMKWT+NC4v4af5uO5+tKfA+eFivOM1drMV7Oy7ZAaDe/UfWjEDAOMAwGA1UdEwEB/wQCMAAw"
            + "CgYIKoZIzj0EAwIDCQAwBgIBAQIBAQ==";

    @Test public void acceptsOnlyTheExactPinnedLeaf() throws Exception {
        X509Certificate leaf = leaf("20991231235959Z");
        X509TrustManager trust = new HookChannel.PinnedTrustManager(pin(leaf));
        trust.checkServerTrusted(new X509Certificate[] {leaf}, "EC");

        // Same public key, different DER encoding due to a changed expiration date.
        X509Certificate other = leaf("20981231235959Z");
        assertThrows(CertificateException.class,
                () -> trust.checkServerTrusted(new X509Certificate[] {other}, "EC"));
    }

    @Test public void refusesExpiredLeafEvenWithMatchingPin() throws Exception {
        X509Certificate expired = leaf("20191231235959Z");
        X509TrustManager trust = new HookChannel.PinnedTrustManager(pin(expired));
        assertThrows(CertificateException.class,
                () -> trust.checkServerTrusted(new X509Certificate[] {expired}, "EC"));
    }

    @Test public void refusesMissingOrAdditionalServerCertificates() throws Exception {
        X509Certificate leaf = leaf("20991231235959Z");
        X509TrustManager trust = new HookChannel.PinnedTrustManager(pin(leaf));
        assertThrows(CertificateException.class,
                () -> trust.checkServerTrusted(new X509Certificate[0], "EC"));
        assertThrows(CertificateException.class,
                () -> trust.checkServerTrusted(new X509Certificate[] {leaf, leaf}, "EC"));
    }

    @Test public void refusesPinnedCertificateInClientRole() throws Exception {
        X509Certificate leaf = leaf("20991231235959Z");
        X509TrustManager trust = new HookChannel.PinnedTrustManager(pin(leaf));
        assertThrows(CertificateException.class,
                () -> trust.checkClientTrusted(new X509Certificate[] {leaf}, "EC"));
    }

    @Test public void rejectsInvalidCredentialSizesBeforeConnecting() {
        for (byte[] invalid : new byte[][] {null, new byte[0], new byte[31], new byte[33]}) {
            assertThrows(IllegalArgumentException.class,
                    () -> new HookChannel(invalid, new byte[32]));
            assertThrows(IllegalArgumentException.class,
                    () -> new HookChannel(new byte[32], invalid));
        }
    }

    private static X509Certificate leaf(String notAfter) throws CertificateException {
        byte[] der = Base64.getDecoder().decode(LEAF_DER);
        // The GeneralizedTime value starts at byte 68, after its tag and length.
        byte[] date = notAfter.getBytes(StandardCharsets.US_ASCII);
        System.arraycopy(date, 0, der, 68, date.length);
        return (X509Certificate) CertificateFactory.getInstance("X.509")
                .generateCertificate(new ByteArrayInputStream(der));
    }

    private static byte[] pin(X509Certificate leaf) throws Exception {
        return MessageDigest.getInstance("SHA-256").digest(leaf.getEncoded());
    }
}
