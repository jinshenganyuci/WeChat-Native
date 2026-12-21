package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import java.io.IOException;
import java.util.HashMap;
import java.util.Map;
import org.junit.Test;

public final class NativeMentionTest {
    private static final String ROOM = "123@chatroom";
    private static final String SELF = "wxid_clone";
    private static final String MEMBER = "wxid_fixture";
    private static final String TEXT = "@小梨🌿\u2005请检查。\n第二行。";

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
        assertEquals(MEMBER, NativeJob.mentionMemberId("mention", ROOM, SELF, TEXT, MEMBER));
        assertEquals("", NativeJob.mentionMemberId("text", ROOM, SELF, TEXT, null));
        for (Object invalid : new Object[]{null, 3, true, new String[]{MEMBER}, SELF, "wxid_fixture,wxid_other",
                "notify@all", "ALL", "gh_example", "filehelper", "officialaccounts", " with-space "}) {
            assertThrows(IOException.class, () -> NativeJob.mentionMemberId("mention", ROOM, SELF, TEXT, invalid));
        }
        for (String target : new String[]{"", "filehelper", "wxid_fixture", "123@chatroom@chatroom"}) {
            assertThrows(IOException.class, () -> NativeJob.mentionMemberId("mention", target, SELF, TEXT, MEMBER));
        }
        assertThrows(IOException.class, () -> NativeJob.mentionMemberId("text", ROOM, SELF, TEXT, MEMBER));
    }

    @Test public void bodyAndLabelMustMatchTheNativeWireShape() throws Exception {
        assertEquals("小梨🌿", NativeMention.label(TEXT));
        assertEquals(MEMBER, NativeMention.label("@" + MEMBER + "\u2005正文"));
        assertEquals("A", NativeMention.label("@A\u2005" + "🌿".repeat(7997)));
        for (String invalid : new String[]{"", "@只像提及 文本", "@梨\u2005", "@梨\u2005 \t\r\n\u00a0",
                "@ 梨\u2005正文", "@梨\u00a0\u2005正文", "@梨\u2028名\u2005正文", "@梨\u200d名\u2005正文",
                "@梨\u2005正文\u0000", "@梨\u2005x\ud800", "@梨\u2005正文\u2005更多", "@@梨\u2005正文",
                "@所有人\u2005正文", "@全体成员\u2005正文", "@ALL\u2005正文", "@EveryOne\u2005正文",
                "@" + "梨".repeat(129) + "\u2005正文", "@A\u2005" + "🌿".repeat(7998)}) {
            assertThrows(IOException.class, () -> NativeMention.label(invalid));
        }
        assertTrue(NativeMention.matchesLabel("小梨🌿", MEMBER, "小梨🌿"));
        assertTrue(NativeMention.matchesLabel(MEMBER, MEMBER, ""));
        assertFalse(NativeMention.matchesLabel("分身私人备注", MEMBER, "小梨🌿"));
    }

    @Test public void metadataAndReceiptCarryTheSingleMember() {
        HashMap<String, String> map = NativeMention.metadata(MEMBER);
        assertEquals(Map.of("atuserlist", "<![CDATA[wxid_fixture]]>"), map);
        assertThrows(IllegalArgumentException.class, () -> NativeMention.metadata("notify@all"));
        String prefix = "<msgsource><atuserlist><![CDATA[";
        String suffix = "]]></atuserlist><alnode><cf>1</cf></alnode></msgsource>";
        assertTrue(NativeMention.matchesSource(prefix + MEMBER + suffix, MEMBER));
        assertFalse(NativeMention.matchesSource(TEXT, MEMBER));
        assertFalse(NativeMention.matchesSource(prefix + MEMBER + ",wxid_other" + suffix, MEMBER));
        assertFalse(NativeMention.matchesSource(prefix + MEMBER + "_suffix" + suffix, MEMBER));
        assertFalse(NativeMention.matchesSource(prefix + "notify@all" + suffix, MEMBER));
    }
}
