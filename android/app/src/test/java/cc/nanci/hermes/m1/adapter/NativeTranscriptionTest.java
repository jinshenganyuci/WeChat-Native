package cc.nanci.hermes.m1.adapter;

import org.junit.Test;
import static org.junit.Assert.*;

public class NativeTranscriptionTest {
    public static final class Saved {
        public long field_msgId = 77;
        public String field_cmsgId = "amr_fixture", field_content = "今天天气不错。";
    }
    public static final class Request {
        public String a,b,g;
        public int c = -1,d,f,h;
        public Runnable e;
        public long i;
    }
    public static final class Voice {
        public String b = "amr_fixture", c = "wxid_sender", x = c, n = c;
        public long e = 91, m = 77;
        public int i = 99, h = 12;
    }
    private final NativeInbox.Header dm = new NativeInbox.Header(77,91,"wxid_sender",34,"");

    @Test public void acceptsOnlyBoundFinalText() throws Exception {
        Saved saved = new Saved();
        assertNull(NativeTranscription.completed(null, 77, "amr_fixture"));
        assertEquals(saved.field_content, NativeTranscription.completed(saved, 77, "amr_fixture"));
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.completed(saved, 78, "amr_fixture"));
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.completed(saved, 77, "amr_other"));
        saved.field_content = "";
        assertNull(NativeTranscription.completed(saved, 77, "amr_fixture"));
        saved.field_content = "invalid\ncontrol";
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.completed(saved,77,"amr_fixture"));
    }

    @Test public void emptyCursorReturnsAnUnpopulatedRecordIn3240() throws Exception {
        Saved saved = new Saved();
        saved.field_msgId = 0;
        saved.field_cmsgId = saved.field_content = null;
        assertNull(NativeTranscription.completed(saved, 77, "amr_fixture"));
        saved.field_cmsgId = saved.field_content = "";
        assertNull(NativeTranscription.completed(saved, 77, "amr_fixture"));
        saved.field_content = "unbound";
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.completed(saved, 77, "amr_fixture"));
    }

    @Test public void noPartialDownloadsOrCrossMessageLookup() throws Exception {
        Voice voice = new Voice();
        assertTrue(NativeTranscription.ready(voice, dm, voice.b));
        voice.i = 6;
        voice.n = null;
        voice.m = 0;
        assertFalse(NativeTranscription.ready(voice, dm, voice.b));
        voice.i = 99;
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.ready(voice, dm, voice.b));
        voice.n = voice.c;
        voice.m = 77;
        voice.h = 0;
        assertFalse(NativeTranscription.ready(voice, dm, voice.b));
        voice.h = 12;
        voice.e++;
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.ready(voice, dm, voice.b));
        voice.e--;
        voice.n = "wxid_other";
        assertThrows(IncomingMedia.Missing.class, () -> NativeTranscription.ready(voice, dm, voice.b));
    }

    @Test public void startAndPersistWithoutChatUi() throws Exception {
        Request request = new Request();
        NativeTranscription.configure(request, dm, "amr_fixture");
        assertEquals("amr_fixture", request.a);
        assertEquals("77", request.b);
        assertEquals(0, request.c);
        assertEquals(1, request.d);
        assertEquals(1, request.f);
        assertEquals(dm.chat, request.g);
        request.e.run();
    }
}
