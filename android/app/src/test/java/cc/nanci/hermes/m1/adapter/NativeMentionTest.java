package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import org.junit.Test;

public final class NativeMentionTest {
    private static final String ROOM = "123@chatroom";
    private static final String SELF = "wxid_clone";
    private static final String MEMBER = "wxid_fixture";
    private static final String OTHER = "wxid_another";
    private static final String TEXT = "@小梨🌿\u2005请检查。\n第二行。";
    private static final String PAIR = "@小梨🌿\u2005@阿明\u2005";
    private static final String UPDATE = PAIR + "TG 频道更新已整理。";
    private static final List<String> IDS = List.of(MEMBER, OTHER);

    private static NativeMention single(String text) throws IOException {
        return NativeMention.parse("mention", ROOM, SELF, text, MEMBER, null, false);
    }

    private static NativeMention batch(String text, List<?> ids) throws IOException {
        return NativeMention.parse("mention", ROOM, SELF, text, null, ids, true);
    }

    private static String source(String ids) {
        return "<msgsource><atuserlist><![CDATA[" + ids
                + "]]></atuserlist><alnode><cf>1</cf></alnode></msgsource>";
    }

    @Test public void mentionIsAnIndependentNegotiatedNonMediaKind() {
        assertFalse(NativeJob.supported("mention", true));
        assertFalse(NativeJob.supported("mention", true, false));
        assertFalse(NativeJob.supported("mention", false, true));
        assertTrue(NativeJob.supported("mention", true, true));
        assertTrue(NativeJob.supported("text", false, false));
        assertFalse(NativeJob.needsFile("mention", false));
        assertFalse(NativeJob.needsFile("mention", true));
        assertThrows(IOException.class, () -> NativeJob.quoteId("mention", ROOM, "1"));
        NativeJob.MediaRoute route = new NativeJob.MediaRoute("mention");
        assertFalse(route.useFile());
        assertFalse(route.matches("text", true));
    }

    @Test public void memberIdMustBeAnExactNonSelfPersonInAGroup() throws Exception {
        assertTrue(single(TEXT).matches(SELF, ROOM, TEXT));
        assertNull(NativeMention.parse("text", ROOM, SELF, TEXT, null, null, true));
        for (Object invalid : new Object[]{null, 3, true, new String[]{MEMBER}, SELF, "wxid_fixture,wxid_other",
                "notify@all", "ALL", "Everyone", "gh_example", "filehelper", "officialaccounts", " with-space "}) {
            assertThrows(IOException.class, () -> NativeMention.parse("mention", ROOM, SELF, TEXT, invalid, null, true));
            assertThrows(IOException.class, () -> batch(UPDATE, Arrays.asList(MEMBER, invalid)));
        }
        for (String target : new String[]{"", "filehelper", "wxid_fixture", "123@chatroom@chatroom"}) {
            assertThrows(IOException.class, () -> NativeMention.parse("mention", target, SELF, TEXT, MEMBER, null, true));
            assertThrows(IOException.class, () -> NativeMention.parse("mention", target, SELF, UPDATE, null, IDS, true));
        }
        assertThrows(IOException.class, () -> NativeMention.parse("text", ROOM, SELF, TEXT, MEMBER, null, true));
        assertThrows(IOException.class, () -> NativeMention.parse("file", ROOM, SELF, UPDATE, null, IDS, true));
    }

    @Test public void bodyAndLabelMustMatchTheNativeWireShape() throws Exception {
        assertNotNull(single(TEXT));
        assertNotNull(single("@" + MEMBER + "\u2005正文"));
        assertNotNull(single("@A\u2005" + "🌿".repeat(7997)));
        assertNotNull(single("@梨\u2005"));
        assertNotNull(single("@梨\u2005 \t\r\n\u00a0"));
        assertNotNull(batch(PAIR, IDS));
        for (String invalid : new String[]{"", "@只像提及 文本",
                "@ 梨\u2005正文", "@梨\u00a0\u2005正文", "@梨\u2028名\u2005正文", "@梨\u200d名\u2005正文",
                "@梨\u2005正文\u0000", "@梨\u2005x\ud800", "@梨\u2005正文\u2005更多", "@@梨\u2005正文",
                "@所有人\u2005正文", "@全体成员\u2005正文", "@ALL\u2005正文", "@EveryOne\u2005正文",
                "@" + "梨".repeat(129) + "\u2005正文", "@A\u2005" + "🌿".repeat(7998)}) {
            assertThrows(IOException.class, () -> single(invalid));
            assertThrows(IOException.class, () -> batch("@明\u2005" + invalid, IDS));
        }
    }

    @Test public void orderedBatchRequiresNegotiationAndOneLabelPerDistinctId() {
        assertThrows(IOException.class, () -> NativeMention.parse("mention", ROOM, SELF, UPDATE, null, IDS, false));
        assertThrows(IOException.class, () -> NativeMention.parse("mention", ROOM, SELF, UPDATE, MEMBER, IDS, true));
        assertThrows(IOException.class, () -> single(UPDATE));
        assertThrows(IOException.class, () -> batch(UPDATE, List.of()));
        assertThrows(IOException.class, () -> batch(TEXT, List.of(MEMBER)));
        assertThrows(IOException.class, () -> batch(UPDATE, List.of(MEMBER, MEMBER)));
        assertThrows(IOException.class, () -> batch(TEXT, IDS));
        assertThrows(IOException.class, () -> batch(UPDATE, List.of(MEMBER, OTHER, "wxid_third")));
        assertThrows(IOException.class, () -> batch(PAIR + "@额外\u2005正文", IDS));
    }

    @Test public void permitMustMatchEveryMemberInOrderAndTheOriginalConversation() throws Exception {
        List<String> received = new ArrayList<>(IDS);
        NativeMention action = batch(UPDATE, received);
        received.clear();
        assertTrue(action.matchesPermit(batch(UPDATE, IDS)));
        assertFalse(action.matchesPermit(null));
        assertFalse(action.matchesPermit(single(TEXT)));
        assertFalse(action.matchesPermit(batch(UPDATE, List.of(OTHER, MEMBER))));
        assertFalse(action.matchesPermit(batch(UPDATE, List.of(MEMBER, "wxid_third"))));
        assertFalse(action.matchesPermit(batch(PAIR, IDS)));
        assertFalse(action.matchesPermit(NativeMention.parse("mention", "456@chatroom", SELF, UPDATE, null, IDS, true)));
        assertFalse(action.matchesPermit(NativeMention.parse("mention", ROOM, "wxid_other_login", UPDATE, null, IDS, true)));
    }

    @Test public void metadataAndReceiptCarryTheSingleMember() throws Exception {
        NativeMention mention = single(TEXT);
        assertEquals(Map.of("atuserlist", "<![CDATA[wxid_fixture]]>"), mention.metadata());
        assertTrue(mention.matchesSource(source(MEMBER)));
        assertFalse(mention.matchesSource(TEXT));
        assertFalse(mention.matchesSource(source(MEMBER + ",wxid_other")));
        assertFalse(mention.matchesSource(source(MEMBER + "," + MEMBER)));
        assertFalse(mention.matchesSource(source(MEMBER + "_suffix")));
        assertFalse(mention.matchesSource(source("notify@all")));
    }

    @Test public void oneNativeRowMustProveEveryRecipientInOrder() throws Exception {
        NativeMention mention = batch(UPDATE, IDS);
        assertEquals(Map.of("atuserlist", "<![CDATA[wxid_fixture,wxid_another]]>"), mention.metadata());
        assertTrue(mention.matchesSource(source(MEMBER + "," + OTHER)));
        assertFalse(mention.matchesSource(UPDATE));
        for (String mismatch : List.of(MEMBER, OTHER, OTHER + "," + MEMBER, MEMBER + "," + OTHER + "," + OTHER,
                MEMBER + "," + OTHER + ",wxid_third", MEMBER + ",notify@all", MEMBER + ",wxid_another_x")) {
            assertFalse(mention.matchesSource(source(mismatch)));
        }
    }

    @Test public void maximumBatchCanRoundTripLongIdsThroughAnOutboundStringSource() throws Exception {
        List<String> ids = new ArrayList<>();
        for (int i = 0; i < 512; ++i) ids.add("a".repeat(72) + i);
        NativeMention mention = batch("@名\u2005".repeat(512), ids);
        assertTrue(mention.matchesSource(source(String.join(",", ids))));
        ids.add("wxid_last");
        assertThrows(IOException.class, () -> batch("@名\u2005".repeat(513), ids));
    }
}
