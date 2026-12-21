package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;
import org.junit.Test;

public final class IncomingTranscriptTest {
    @Test public void onlyNegotiatedInboundVoiceIsAdmitted() {
        assertFalse(NativeInbox.supported("voice", false, false));
        assertFalse(NativeInbox.supported("voice", false, true));
        assertFalse(NativeInbox.supported("voice", true, false));
        assertTrue(NativeInbox.supported("voice", true, true));
        assertFalse(NativeJob.supported("voice", true));
        assertTrue(NativeInbox.supported("file", false, false));
        assertTrue(NativeInbox.supported("video", true, false));
        assertTrue(NativeInbox.supported("quote", true, false));
    }

    @Test public void validTranscriptsKeepPlainTextAndBoundTheCodePoints() throws Exception {
        assertNull(IncomingMedia.validateTranscript(null));
        assertEquals("中文语音，好的。😀", IncomingMedia.validateTranscript("中文语音，好的。😀"));
        String max = "😀".repeat(8000);
        assertEquals(max, IncomingMedia.validateTranscript(max));
        for (String bad : new String[]{"", "   \u00a0　", "中文\n语音", "中文\0语音", "\u007f", "X\u0085",
                "中文\t语音", "bad\ud800", "bad\udc00", max + "多"}) {
            IncomingMedia.Missing e = assertThrows(IncomingMedia.Missing.class,
                    () -> IncomingMedia.validateTranscript(bad));
            assertEquals("unavailable", e.state);
        }
    }

    @Test public void fetchRequiresExactPositiveLocalAndServerIds() throws Exception {
        assertEquals(1L, IncomingMedia.localId(1));
        assertEquals(Long.MAX_VALUE, IncomingMedia.localId(Long.MAX_VALUE));
        for (Object bad : new Object[]{null, "1", 0, -1L, 1.0, true}) {
            assertThrows(IncomingMedia.Missing.class, () -> IncomingMedia.localId(bad));
        }
        assertEquals(1L, IncomingMedia.messageId("1"));
        assertEquals(Long.MAX_VALUE, IncomingMedia.messageId("9223372036854775807"));
        for (Object bad : new Object[]{null, 1L, "0", "01", "-1", "+1", "1.0", "1e7", " 1", "1\n",
                "１", "9223372036854775808"}) {
            assertThrows(IncomingMedia.Missing.class, () -> IncomingMedia.messageId(bad));
        }
    }
}
