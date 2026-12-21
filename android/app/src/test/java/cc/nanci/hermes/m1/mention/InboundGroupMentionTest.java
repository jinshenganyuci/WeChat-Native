package cc.nanci.hermes.m1.mention;

import static cc.nanci.hermes.m1.mention.InboundGroupMention.Direction.INBOUND;
import static cc.nanci.hermes.m1.mention.InboundGroupMention.Direction.OUTBOUND;
import static cc.nanci.hermes.m1.mention.InboundGroupMention.Direction.UNKNOWN;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.Set;
import org.junit.Test;

public class InboundGroupMentionTest {
    private static final String BOT = "wxid_bot";
    private static final String ADMIN = "wxid_admin";
    private static final String MEMBER = "wxid_member";
    private static final String GROUP = "12345@chatroom";
    private static final Set<String> ADMINS = Collections.singleton(ADMIN);

    @Test public void readsDirectNativeCdataAlongsideOtherFields() {
        String source = "\n<msgsource><sec_node><kind>1</kind></sec_node>"
                + "<atuserlist><![CDATA[wxid_bot, wxid_member,wxid_bot]]></atuserlist>"
                + "<silence>0</silence></msgsource>\t";
        byte[] buffer = frame("reserved", source, new byte[] {0, '}', 123});
        Set<String> recipients = InboundGroupMention.readNativeRecipients(buffer);
        assertEquals(new LinkedHashSet<>(Arrays.asList(BOT, MEMBER)), recipients);
        try {
            recipients.add(ADMIN);
            fail("Native recipient evidence must be immutable");
        } catch (UnsupportedOperationException expected) {
            // Immutable return value.
        }
        assertEquals(Collections.singleton(BOT),
                InboundGroupMention.readNativeRecipients(frame("", messageSource(BOT))));
    }

    @Test public void parsesOnlyFieldThreeWithValidFramingAndUtf8() {
        assertEmpty(frame(messageSource(BOT), ""));
        assertEmpty(frame("", "", messageSource(BOT).getBytes(StandardCharsets.UTF_8)));
        assertEmpty(frame("", "@机器人 你好"));
        assertEmpty(frame("", "<msgsource><text><![CDATA[<atuserlist>wxid_bot</atuserlist>]]>"
                + "</text></msgsource>"));
        assertEmpty(null);
        byte[] valid = frame("é", messageSource(BOT));
        for (int length = 0; length < valid.length; length++) {
            assertEmpty(Arrays.copyOf(valid, length));
        }
        byte[] invalidReservedLength = Arrays.copyOf(valid, valid.length);
        invalidReservedLength[1] = (byte) 0xff;
        assertEmpty(invalidReservedLength);
        byte[] invalidSourceLength = Arrays.copyOf(valid, valid.length);
        invalidSourceLength[7 + "é".getBytes(StandardCharsets.UTF_8).length] = 0x7f;
        assertEmpty(invalidSourceLength);
        byte[] invalidUtf8 = frame("", messageSource(BOT));
        invalidUtf8[9] = (byte) 0xc0;
        assertEmpty(invalidUtf8);
        byte[] invalidEnd = Arrays.copyOf(valid, valid.length);
        invalidEnd[invalidEnd.length - 1] = 0;
        assertEmpty(invalidEnd);
    }

    @Test public void rejectsNestedDuplicateAndNamespacedRecipients() {
        for (String source : Arrays.asList(
                "<wrong><atuserlist>wxid_bot</atuserlist></wrong>",
                "<msgsource><text><atuserlist>wxid_bot</atuserlist></text></msgsource>",
                "<msgsource><atuserlist>wxid_bot</atuserlist><extra><atuserlist>wxid_other"
                        + "</atuserlist></extra></msgsource>",
                "<msgsource><atuserlist>wxid_bot</atuserlist><atuserlist>wxid_bot</atuserlist></msgsource>",
                "<msgsource><atuserlist><b>wxid_bot</b></atuserlist></msgsource>",
                "<msgsource><atuserlist value='wxid_other'>wxid_bot</atuserlist></msgsource>",
                "<msgsource xmlns='urn:example'><atuserlist>wxid_bot</atuserlist></msgsource>",
                "<msgsource><x:atuserlist>wxid_bot</x:atuserlist></msgsource>",
                "<msgsource><msgsource/><atuserlist>wxid_bot</atuserlist></msgsource>",
                "<msgsource>wxid_member<atuserlist>wxid_bot</atuserlist></msgsource>",
                messageSource(BOT) + "<msgsource/>",
                "<msgsource><atuserlist>wxid_bot</atuserlist>")) {
            assertTrue(source, InboundGroupMention.parseNativeSource(source).isEmpty());
        }
    }

    @Test public void rejectsEntitiesAndUnsupportedXmlMarkup() {
        for (String source : Arrays.asList(
                "<!DOCTYPE msgsource [<!ENTITY bot 'wxid_bot'>]>" + messageSource("&bot;"),
                "<!DOCTYPE msgsource SYSTEM 'invalid:synthetic-entity'>" + messageSource(BOT),
                messageSource("wxid_&#98;ot"),
                messageSource("wxid_bot&amp;"),
                "<?xml version='1.0'?>" + messageSource(BOT),
                messageSource(BOT) + "<?synthetic x?>",
                messageSource("wxid_<!-- fake -->bot"),
                messageSource("<![CDATA[wxid_bot"))) {
            assertTrue(source, InboundGroupMention.parseNativeSource(source).isEmpty());
        }
    }

    @Test public void rejectsBroadcastsAndInvalidTokensWithoutSalvagingPartialLists() {
        for (String list : Arrays.asList("", " ", "all", "ALL", "notify@all", "@所有人",
                "＠机器人", "wxid_bot,notify@all", "all,wxid_bot", ",wxid_bot", "wxid_bot,",
                "wxid_bot,,wxid_friend", "wxid bot", "机器人,wxid_bot", "wxid_bot\u00a0",
                "<![CDATA[<atuserlist>wxid_bot</atuserlist>]]>")) {
            assertTrue(list, InboundGroupMention.parseNativeSource(messageSource(list)).isEmpty());
        }
    }

    @Test public void capsPayloadDepthElementCountAndRecipientCount() {
        byte[] valid = frame("", messageSource(BOT));
        byte[] maxBuffer = Arrays.copyOf(valid, 1024 * 1024);
        maxBuffer[maxBuffer.length - 1] = '}';
        assertEquals(Collections.singleton(BOT), InboundGroupMention.readNativeRecipients(maxBuffer));
        byte[] tooLarge = Arrays.copyOf(maxBuffer, maxBuffer.length + 1);
        tooLarge[tooLarge.length - 1] = '}';
        assertEmpty(tooLarge);
        String nativeSource = messageSource(BOT);
        char[] prefix = new char[Short.MAX_VALUE - nativeSource.length()];
        Arrays.fill(prefix, ' ');
        String maxSource = new String(prefix) + nativeSource;
        assertEquals(Collections.singleton(BOT), InboundGroupMention.readNativeRecipients(frame("", maxSource)));
        assertTrue(InboundGroupMention.parseNativeSource(" " + maxSource).isEmpty());
        StringBuilder deep = new StringBuilder("<msgsource><atuserlist>wxid_bot</atuserlist>");
        for (int i = 0; i < 16; i++) deep.append("<x>");
        for (int i = 0; i < 16; i++) deep.append("</x>");
        assertEmpty(frame("", deep.append("</msgsource>").toString()));
        StringBuilder elements = new StringBuilder("<msgsource><atuserlist>wxid_bot</atuserlist>");
        for (int i = 0; i < 255; i++) elements.append("<x/>");
        assertEmpty(frame("", elements.append("</msgsource>").toString()));
        StringBuilder recipients = new StringBuilder(BOT);
        for (int i = 1; i < 512; i++) recipients.append(',').append(BOT);
        assertEquals(Collections.singleton(BOT), InboundGroupMention.readNativeRecipients(
                frame("", messageSource(recipients.toString()))));
        assertEmpty(frame("", messageSource(recipients.append(',').append(BOT).toString())));
        char[] oversizedAccountId = new char[129];
        Arrays.fill(oversizedAccountId, 'a');
        assertEmpty(frame("", messageSource(new String(oversizedAccountId))));
    }

    @Test public void requiresTrustedInboundAccountGroupAdministratorAndExactRecipient() {
        byte[] valid = frame("", messageSource("wxid_other," + BOT));
        assertTrue(authorized(INBOUND, BOT, GROUP, ADMIN, valid, ADMINS));
        assertFalse(authorized(OUTBOUND, BOT, GROUP, ADMIN, valid, ADMINS));
        assertFalse(authorized(UNKNOWN, BOT, GROUP, ADMIN, valid, ADMINS));
        assertFalse(authorized(null, BOT, GROUP, ADMIN, valid, ADMINS));
        assertFalse(authorized(INBOUND, "wxid_other", GROUP, ADMIN, valid, ADMINS));
        assertFalse(authorized(INBOUND, BOT, "999@chatroom", ADMIN, valid, ADMINS));
        assertFalse(authorized(INBOUND, BOT, "filehelper", ADMIN, valid, ADMINS));
        assertFalse(authorized(INBOUND, BOT, GROUP, MEMBER, valid, ADMINS));
        assertFalse(authorized(INBOUND, BOT, GROUP, BOT, valid, Collections.singleton(BOT)));
        assertFalse(authorized(INBOUND, BOT, GROUP, ADMIN, valid, null));
        assertFalse(authorized(INBOUND, BOT, GROUP, ADMIN, frame("@name", ""), ADMINS));
        assertFalse(authorized(INBOUND, BOT, GROUP, ADMIN, frame("", messageSource("wxid_BOT")), ADMINS));
        assertFalse(authorized(INBOUND, BOT, GROUP, ADMIN, frame("", messageSource("wxid_bot2")), ADMINS));
        assertFalse(InboundGroupMention.isAuthorizedMention(INBOUND, BOT, "filehelper", ADMIN,
                valid, BOT, "filehelper", ADMINS));
    }

    private static boolean authorized(InboundGroupMention.Direction direction, String account,
            String group, String sender, byte[] buffer, Set<String> admins) {
        return InboundGroupMention.isAuthorizedMention(direction, account, group, sender,
                buffer, BOT, GROUP, admins);
    }

    private static void assertEmpty(byte[] buffer) {
        assertTrue(InboundGroupMention.readNativeRecipients(buffer).isEmpty());
    }

    private static String messageSource(String contents) {
        return "<msgsource><atuserlist>" + contents + "</atuserlist></msgsource>";
    }

    private static byte[] frame(String first, String source) {
        return frame(first, source, new byte[0]);
    }

    private static byte[] frame(String first, String source, byte[] tail) {
        byte[] reserved = first.getBytes(StandardCharsets.UTF_8);
        byte[] xml = source.getBytes(StandardCharsets.UTF_8);
        return ByteBuffer.allocate(10 + reserved.length + xml.length + tail.length)
                .put((byte) '{').putShort((short) reserved.length).put(reserved).putInt(7)
                .putShort((short) xml.length).put(xml).put(tail).put((byte) '}').array();
    }
}
