package cc.nanci.hermes.m1.mention;

import java.io.IOException;
import java.io.StringReader;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.LinkedHashSet;
import java.util.Set;
import java.util.regex.Pattern;
import javax.xml.parsers.ParserConfigurationException;
import javax.xml.parsers.SAXParserFactory;
import org.xml.sax.Attributes;
import org.xml.sax.InputSource;
import org.xml.sax.SAXException;
import org.xml.sax.SAXParseException;
import org.xml.sax.XMLReader;
import org.xml.sax.helpers.DefaultHandler;

/** Parses explicit recipients from the native inbound group message source. */
public final class InboundGroupMention {
    private static final int MAX_LV_BYTES = 1024 * 1024;
    private static final int MAX_XML_CHARS = Short.MAX_VALUE;
    private static final int MAX_XML_DEPTH = 16;
    private static final int MAX_XML_ELEMENTS = 256;
    public static final int MAX_RECIPIENTS = 512;
    private static final String ROOT = "msgsource";
    private static final String RECIPIENT_TAG = "atuserlist";
    private static final Pattern ACCOUNT_ID = Pattern.compile("[A-Za-z0-9_-]{1,128}");
    private static final Pattern GROUP_ID = Pattern.compile("[A-Za-z0-9_-]{1,128}@chatroom");
    private static final Pattern XML_NAME = Pattern.compile("[A-Za-z_][A-Za-z0-9_.-]{0,63}");

    public enum Direction {
        INBOUND, OUTBOUND, UNKNOWN
    }

    private InboundGroupMention() {}

    /**
     * Uses account, chat, sender, direction, and extra buffer from a trusted adapter event.
     * Expected IDs and approved senders come from the policy for that account and group.
     */
    public static boolean isAuthorizedMention(Direction direction, String actualAccount,
            String actualGroup, String actualSender, byte[] lvBuffer, String expectedAccount,
            String expectedGroup, Set<String> approvedSenderIds) {
        return direction == Direction.INBOUND
                && isRecipientId(expectedAccount) && expectedAccount.equals(actualAccount)
                && expectedGroup != null && GROUP_ID.matcher(expectedGroup).matches()
                && expectedGroup.equals(actualGroup)
                && isRecipientId(actualSender) && !actualSender.equals(actualAccount)
                && approvedSenderIds != null && approvedSenderIds.contains(actualSender)
                && readNativeRecipients(lvBuffer).contains(expectedAccount);
    }

    /** Returns immutable exact IDs, or the empty set if the native evidence is absent or invalid. */
    public static Set<String> readNativeRecipients(byte[] lvBuffer) {
        String source = sourceText(lvBuffer);
        return source == null ? Collections.emptySet() : parseNativeSource(source);
    }

    /** Distinguish unaddressed messages from invalid metadata, @all or mentions of someone else. */
    public static boolean isUnaddressed(byte[] lvBuffer) {
        if (lvBuffer == null || lvBuffer.length == 0) return true;
        String source = sourceText(lvBuffer);
        if (source == null) return false;
        if (source.isEmpty()) return true;
        SourceHandler parsed = sourceHandler(source, MAX_XML_CHARS);
        return parsed != null && parsed.closed && (!parsed.found || parsed.value.toString().trim().isEmpty());
    }

    private static String sourceText(byte[] lvBuffer) {
        if (lvBuffer == null || lvBuffer.length < 10 || lvBuffer.length > MAX_LV_BYTES
                || lvBuffer[0] != '{' || lvBuffer[lvBuffer.length - 1] != '}') {
            return null;
        }
        // Verified LVBuffer prefix: '{', signed BE short and string, BE int, signed BE short
        // and msgSource UTF-8. The final '}' delimits the buffer after any later fields.
        ByteBuffer fields = ByteBuffer.wrap(lvBuffer, 1, lvBuffer.length - 2).slice();
        int reservedBytes = fields.getShort();
        if (reservedBytes < 0 || reservedBytes > fields.remaining() - 6) {
            return null;
        }
        fields.position(fields.position() + reservedBytes);
        fields.getInt();
        int sourceBytes = fields.getShort();
        if (sourceBytes < 0 || sourceBytes > fields.remaining()) {
            return null;
        }
        fields.limit(fields.position() + sourceBytes);
        try {
            return StandardCharsets.UTF_8.newDecoder().decode(fields).toString();
        } catch (CharacterCodingException malformed) {
            return null;
        }
    }

    static Set<String> parseNativeSource(String source) {
        // Inbound eligibility is set membership. Keep the wire order and repetitions for receipts.
        return Collections.unmodifiableSet(new LinkedHashSet<>(parseOrdered(source, MAX_XML_CHARS)));
    }

    /** The stored outbound source is a String, not a signed-length LVBuffer field. */
    public static boolean hasExactNativeRecipients(String source, List<String> expected) {
        return expected != null && !expected.isEmpty() && expected.size() <= MAX_RECIPIENTS
                && new LinkedHashSet<>(expected).size() == expected.size()
                && expected.equals(parseOrdered(source, 128 * 1024));
    }

    private static List<String> parseOrdered(String source, int maxChars) {
        SourceHandler handler = sourceHandler(source, maxChars);
        return handler != null && handler.found && handler.closed ? parseRecipients(handler.value.toString())
                : Collections.emptyList();
    }

    private static SourceHandler sourceHandler(String source, int maxChars) {
        if (source == null || source.isEmpty() || source.length() > maxChars
                || !containsOnlySupportedMarkup(source)) {
            return null;
        }
        try {
            SAXParserFactory factory = SAXParserFactory.newInstance();
            factory.setNamespaceAware(false);
            factory.setValidating(false);
            XMLReader reader = factory.newSAXParser().getXMLReader();
            SourceHandler handler = new SourceHandler();
            reader.setContentHandler(handler);
            reader.setErrorHandler(handler);
            reader.setEntityResolver((publicId, systemId) -> {
                throw new SAXException("External entities are forbidden");
            });
            reader.parse(new InputSource(new StringReader(source)));
            return handler;
        } catch (ParserConfigurationException | SAXException | IOException malformed) {
            return null;
        }
    }

    private static boolean containsOnlySupportedMarkup(String source) {
        // Preflight before instantiating a parser. The supported format has no DTD, character
        // references, declarations, comments, or processing instructions. CDATA is allowed.
        if (source.indexOf('&') >= 0) return false;
        for (int i = 0; i + 1 < source.length(); i++) {
            if (source.charAt(i) != '<') continue;
            char next = source.charAt(i + 1);
            if (next == '?') return false;
            if (next != '!') continue;
            if (!source.startsWith("<![CDATA[", i)) return false;
            int end = source.indexOf("]]>", i + 9);
            if (end < 0) return false;
            i = end + 2;
        }
        return true;
    }

    private static List<String> parseRecipients(String value) {
        List<String> result = new ArrayList<>();
        int start = 0;
        for (int count = 1; count <= MAX_RECIPIENTS; count++) {
            int comma = value.indexOf(',', start);
            int end = comma >= 0 ? comma : value.length();
            while (start < end && isXmlWhitespace(value.charAt(start))) start++;
            while (end > start && isXmlWhitespace(value.charAt(end - 1))) end--;
            if (end - start > 128) return Collections.emptyList();
            String id = value.substring(start, end);
            if (!isRecipientId(id)) return Collections.emptyList();
            result.add(id);
            if (comma < 0) return result;
            start = comma + 1;
        }
        return Collections.emptyList();
    }

    private static boolean isRecipientId(String value) {
        return value != null && ACCOUNT_ID.matcher(value).matches() && !"all".equalsIgnoreCase(value);
    }

    private static boolean isXmlWhitespace(char c) {
        return c == ' ' || c == '\t' || c == '\n' || c == '\r';
    }

    private static final class SourceHandler extends DefaultHandler {
        private int depth;
        private int elements;
        private boolean found;
        private boolean closed;
        private boolean readingRecipients;
        private final StringBuilder value = new StringBuilder();

        @Override public void startElement(String uri, String localName, String name,
                Attributes attributes) throws SAXException {
            if (++depth > MAX_XML_DEPTH || ++elements > MAX_XML_ELEMENTS || closed
                    || readingRecipients || !XML_NAME.matcher(name).matches()) {
                throw new SAXException("Invalid message source structure");
            }
            if (depth == 1 && (!ROOT.equals(name) || attributes.getLength() != 0)) {
                throw new SAXException("Invalid message source root");
            }
            if (depth > 1 && ROOT.equals(name)) {
                throw new SAXException("Nested message source");
            }
            for (int i = 0; i < attributes.getLength(); i++) {
                String attribute = attributes.getQName(i);
                if (!XML_NAME.matcher(attribute).matches() || "xmlns".equals(attribute)) {
                    throw new SAXException("Namespaced message source attribute");
                }
            }
            if (RECIPIENT_TAG.equals(name)) {
                if (depth != 2 || found || attributes.getLength() != 0) {
                    throw new SAXException("Invalid recipient element");
                }
                found = true;
                readingRecipients = true;
            }
        }

        @Override public void characters(char[] ch, int start, int length) throws SAXException {
            if (readingRecipients) {
                value.append(ch, start, length);
            } else if (depth <= 1) {
                for (int i = start; i < start + length; i++) {
                    if (!isXmlWhitespace(ch[i])) throw new SAXException("Unexpected source text");
                }
            }
        }

        @Override public void endElement(String uri, String localName, String name) {
            if (depth == 1) closed = true;
            if (readingRecipients) readingRecipients = false;
            depth--;
        }

        @Override public void error(SAXParseException problem) throws SAXException {
            throw problem;
        }

        @Override public void fatalError(SAXParseException problem) throws SAXException {
            throw problem;
        }
    }
}
