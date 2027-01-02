package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;
import org.junit.Test;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;

public final class ReceiptInspectionTest {
    @Test public void boundToExactIncomingOwnerReceipt() throws Exception {
        String token = NativeReceipt.hex(MessageDigest.getInstance("SHA-256")
                .digest("12\n34\nfixture".getBytes(StandardCharsets.UTF_8)));
        assertTrue(ReceiptInspection.matches(12,34,"fixture",token));
        assertFalse(ReceiptInspection.matches(12,35,"fixture",token));
        assertFalse(ReceiptInspection.matches(13,34,"fixture",token));
        assertFalse(ReceiptInspection.matches(12,34,"other",token));
        assertFalse(ReceiptInspection.matches(12,34,"12@chatroom",token));
        assertEquals("message",CurrentStore.table(ReceiptInspection.HEADER));
        assertTrue(ReceiptInspection.HEADER.contains("isSend=0 AND talker=?"));
    }

    @Test public void doesNotPrintExceptionDetails() {
        StringBuilder out=new StringBuilder();
        ReceiptInspection.failure(out,new IllegalArgumentException("private test filename"));
        assertFalse(out.toString().contains("private"));
    }
}
