package cc.nanci.hermes.m1.adapter;

import android.app.Application;
import android.os.Looper;
import android.os.Process;
import cc.nanci.hermes.m1.ClonePolicy;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedList;
import java.util.List;
import java.util.regex.Pattern;

/** Build a native editable note for 8.0.81/3240. The caller owns deduplication and submission. */
final class NativeFavoriteNote {
    private static final int NOTE_TYPE = 18;
    private static final int NOTE_SOURCE_TYPE = 6;
    private static final int TEXT_LIMIT = 4000;
    private static final Pattern MD5 = Pattern.compile("[0-9a-fA-F]{32}");

    private NativeFavoriteNote() {}

    static Object prepare(CurrentStore.Login login, String sourceId, String text) throws Exception {
        if (Process.myUid() != 99910355 || !ClonePolicy.PACKAGE.equals(Application.getProcessName())
                || Looper.myLooper() == Looper.getMainLooper() || Thread.currentThread().isInterrupted()
                || sourceId == null || !sourceId.matches("[A-Za-z0-9_.:~-]{1,192}") || !login.valid()) {
            throw unavailable();
        }
        Draft draft = draft(text);
        ClassLoader loader = login.loader;
        Class<?> manager = loader.loadClass("qc5.d");
        Class<?> editorText = loader.loadClass("mc5.i");
        Class<?> proto = loader.loadClass("ci5.ws0");
        Class<?> attachment = loader.loadClass("ci5.xr0");
        Class<?> source = loader.loadClass("ci5.it0");
        Class<?> itemType = loader.loadClass("xg2.y3");

        // Native note parsing creates mc5.i through its DEX bytecode. No editor or shared list is used.
        List<Object> editorParts = new ArrayList<>(1);
        loader.loadClass("lc5.s").getMethod("b", Object.class, String.class, List.class, boolean.class)
                .invoke(null, editorParts, "", List.of(draft.fragment), true);
        if (editorParts.size() != 1 || !editorText.isInstance(editorParts.get(0))
                || !draft.fragment.equals(editorText.getField("t").get(editorParts.get(0)))) throw unavailable();
        Object note = manager.getConstructor().newInstance();
        manager.getField("a").set(note, editorParts);
        manager.getField("c").set(note, attachment.getConstructor().newInstance());

        // NoteDataManager creates one account-local VFS attachment with native lengths and hashes.
        // Its p() variant logs HTML, so pass the fixed one-paragraph envelope directly to n().
        if (Thread.currentThread().isInterrupted() || !login.valid()) throw unavailable();
        Object generated = manager.getMethod("n", String.class).invoke(note, draft.html());
        if (!proto.isInstance(generated) || !(proto.getField("f").get(generated) instanceof LinkedList<?> parts)
                || !validParts(attachment, parts, draft.html().getBytes(StandardCharsets.UTF_8).length)
                || Thread.currentThread().isInterrupted() || !login.valid()) throw unavailable();

        // The native text preview keeps encoded HTML entities. Save the original plain preview.
        attachment.getMethod("m0", String.class).invoke(parts.get(1), draft.preview());
        // -1L is WeNote's new note branch. It builds a record without posting it to Favorites.
        Object item = loader.loadClass("com.tencent.mm.plugin.fav.ui.b6")
                .getMethod("a", LinkedList.class, long.class).invoke(null, parts, -1L);
        if (!itemType.isInstance(item) || itemType.getField("field_type").getInt(item) != NOTE_TYPE
                || itemType.getField("field_sourceType").getInt(item) != NOTE_SOURCE_TYPE
                || !login.user.equals(itemType.getField("field_fromUser").get(item))
                || !login.user.equals(itemType.getField("field_toUser").get(item))) throw unavailable();
        Object built = itemType.getField("field_favProto").get(item);
        if (!proto.isInstance(built) || !parts.equals(proto.getField("f").get(built))) throw unavailable();
        Object origin = proto.getField("d").get(built);
        if (!source.isInstance(origin) || source.getField("d").getInt(origin) != NOTE_SOURCE_TYPE
                || !login.user.equals(source.getField("f").get(origin))
                || !login.user.equals(source.getField("h").get(origin))) throw unavailable();
        proto.getMethod("p", String.class).invoke(built, draft.title());
        source.getMethod("j", String.class).invoke(origin, sourceId);
        itemType.getField("field_sourceId").set(item, sourceId);
        if (!sourceId.equals(source.getField("m").get(origin))
                || !sourceId.equals(itemType.getField("field_sourceId").get(item))
                || Thread.currentThread().isInterrupted() || !login.valid()) throw unavailable();
        return item;
    }

    static boolean validParts(Class<?> attachment, List<?> parts, int bytes) throws ReflectiveOperationException {
        if (parts.size() != 2 || bytes <= 0 || !attachment.isInstance(parts.get(0))
                || !attachment.isInstance(parts.get(1))) return false;
        Object html = parts.get(0), text = parts.get(1);
        return attachment.getField("I").getInt(html) == 8 && attachment.getField("I").getInt(text) == 1
                && "WeNoteHtmlFile".equals(attachment.getField("b2").get(html))
                && attachment.getField("V").get(html) instanceof String path && !path.isBlank()
                && attachment.getField("R").getLong(html) == bytes
                && attachment.getField("M").get(html) instanceof String digest && MD5.matcher(digest).matches();
    }

    static Draft draft(String text) throws IOException {
        if (text == null || text.length() > TEXT_LIMIT * 2) throw unavailable();
        String plain = text.replace("\r\n", "\n").replace('\r', '\n');
        if (plain.codePointCount(0, plain.length()) > TEXT_LIMIT || plain.codePoints().allMatch(NativeFavoriteNote::space)) {
            throw unavailable();
        }
        StringBuilder fragment = new StringBuilder(plain.length());
        for (int i = 0; i < plain.length(); ) {
            int cp = plain.codePointAt(i);
            i += Character.charCount(cp);
            switch (cp) {
                case '&' -> fragment.append("&amp;");
                case '<' -> fragment.append("&lt;");
                case '>' -> fragment.append("&gt;");
                case '\n' -> fragment.append("<br/>");
                case '\t' -> fragment.append("&nbsp;&nbsp;&nbsp;&nbsp;");
                case ' ' -> {
                    if (i == 1 || i == plain.length() || plain.charAt(i - 2) == '\n'
                            || plain.charAt(i) == '\n' || plain.charAt(i) == ' ') fragment.append("&nbsp;");
                    else fragment.append(' ');
                }
                default -> {
                    if (Character.isISOControl(cp) || (cp >= 0xd800 && cp <= 0xdfff)
                            || cp == 0xfffe || cp == 0xffff) throw unavailable();
                    fragment.appendCodePoint(cp);
                }
            }
        }
        return new Draft(plain, fragment.toString());
    }

    private static boolean space(int scalar) {
        return Character.isWhitespace(scalar) || Character.isSpaceChar(scalar);
    }

    private static int safePrefix(String value, int units) {
        if (value.length() <= units) return value.length();
        return Character.isHighSurrogate(value.charAt(units - 1)) ? units - 1 : units;
    }

    static final class Draft {
        final String plain, fragment;

        Draft(String plain, String fragment) {
            this.plain = plain;
            this.fragment = fragment;
        }

        String html() { return "<p>" + fragment + "</p>"; }

        String preview() { return plain.substring(0, safePrefix(plain, 1000)); }

        String title() {
            for (String line : plain.split("\n", -1)) {
                int start = 0;
                while (start < line.length() && space(line.codePointAt(start))) start += Character.charCount(line.codePointAt(start));
                if (start == line.length()) continue;
                String shortLine = line.substring(start).replace('\t', ' ');
                return shortLine.substring(0, safePrefix(shortLine, 70)).stripTrailing();
            }
            return "";
        }
    }

    private static IOException unavailable() { return new IOException("favorite_note_unavailable"); }
}
