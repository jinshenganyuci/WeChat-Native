package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;

import java.io.IOException;
import java.util.List;
import org.junit.Test;

public final class NativeFavoriteNoteTest {
    @Test public void plainTextCannotCreateAnHtmlElementOrNoteObject() throws Exception {
        String line = "A & <wx-img src='a'> <ThisisNoteNodeObj> 中文🙂";
        NativeFavoriteNote.Draft d = NativeFavoriteNote.draft(line + "\r\n \t尾 \r结");
        assertEquals(line + "\n \t尾 \n结", d.preview());
        assertEquals(line, d.title());
        assertEquals("<p>A &amp; &lt;wx-img src='a'&gt; &lt;ThisisNoteNodeObj&gt; 中文🙂<br/>"
                + "&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;尾&nbsp;<br/>结</p>", d.html());
    }

    @Test public void enforcesInputSizeAndWellFormedUnicode() throws Exception {
        assertThrows(IOException.class, () -> NativeFavoriteNote.draft(null));
        assertThrows(IOException.class, () -> NativeFavoriteNote.draft(" \r\t\n\u00a0"));
        assertThrows(IOException.class, () -> NativeFavoriteNote.draft("内容" + (char) 0));
        assertThrows(IOException.class, () -> NativeFavoriteNote.draft("内容" + (char) 0xffff));
        assertThrows(IOException.class, () -> NativeFavoriteNote.draft("内容" + (char) 0xd83d));
        assertThrows(IOException.class, () -> NativeFavoriteNote.draft("🙂".repeat(4001)));
        assertEquals(8000, NativeFavoriteNote.draft("🙂".repeat(4000)).plain.length());
    }

    @Test public void previewAndTitleDoNotCutSupplementaryCharacters() throws Exception {
        NativeFavoriteNote.Draft d = NativeFavoriteNote.draft("\n" + "字".repeat(69) + "🙂" + "样".repeat(927) + "🙂尾");
        assertEquals("字".repeat(69), d.title());
        assertEquals(999, d.preview().length());
        assertTrue(d.html().endsWith("🙂尾</p>"));
    }

    public static class Part {
        public int I;
        public String b2, V, M;
        public long R;

        Part(int kind) { I = kind; }
    }

    @Test public void requiresBothNativePartsAndCorrectAttachmentSize() throws Exception {
        Part body = new Part(8);
        body.b2 = "WeNoteHtmlFile";
        body.V = "fake:note.htm";
        body.M = "abcdef0123456789abcdef0123456789";
        body.R = 13;
        Part text = new Part(1);
        assertTrue(NativeFavoriteNote.validParts(Part.class, List.of(body, text), 13));
        assertFalse(NativeFavoriteNote.validParts(Part.class, List.of(text, body), 13));
        assertFalse(NativeFavoriteNote.validParts(Part.class, List.of(body), 13));
        assertFalse(NativeFavoriteNote.validParts(Part.class, List.of(body, text), 14));
        body.M = "missing";
        assertFalse(NativeFavoriteNote.validParts(Part.class, List.of(body, text), 13));
    }
}
