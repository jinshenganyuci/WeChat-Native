package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.*;

import org.junit.Test;

public class NativeTargetTest {
    private static final String FRIEND = "wxid_Friend-3";
    private static final String ROOM = "12345@chatroom";

    @Test public void acceptsOnlyExactIndividualAndRoomSyntax() {
        assertTrue(NativeTarget.person(FRIEND));
        assertFalse(NativeTarget.room(FRIEND));
        assertTrue(NativeTarget.room(ROOM));
        assertFalse(NativeTarget.person(ROOM));
        assertTrue(NativeTarget.valid("x".repeat(128)));
        assertTrue(NativeTarget.valid("x".repeat(128) + "@chatroom"));
        for (String id : new String[] {null, "", "@chatroom", "x@Chatroom", "x@@chatroom",
                "x@chatroom@chatroom", "alice@openim", "wxid_A,wxid_B", "wxid_A\n", " wxid_A",
                "0@chatroom ", "0@chatroom\n", "a\u0000z", "a.b", "../", "x".repeat(129),
                "x".repeat(129) + "@chatroom", "好友", "好友@chatroom"}) {
            assertFalse(id, NativeTarget.valid(id));
        }
    }

    @Test public void fileHelperIsAnExplicitExceptionAndNotAFriend() {
        assertTrue(NativeTarget.valid("filehelper"));
        assertFalse(NativeTarget.person("filehelper"));
        for (String id : new String[] {"FileHelper", "gH_service", "ALL", "weixin", "fmessage",
                "newsapp", "notification_messages", "brandSessionHolder", "medianote",
                "floatbottle", "weixinreminder", "qqmail", "weibo", "message_fold"}) {
            assertFalse(id, NativeTarget.valid(id));
        }
    }

    @Test public void receiptCannotCrossConversationsDirectionsOrLocalIds() {
        assertTrue(NativeTarget.outgoing(FRIEND, 50, FRIEND, 50, 1));
        assertTrue(NativeTarget.outgoing(ROOM, 50, ROOM, 50, 1));
        assertFalse(NativeTarget.outgoing(ROOM, 50, FRIEND, 50, 1));
        assertFalse(NativeTarget.outgoing(FRIEND, 50, ROOM, 50, 1));
        assertFalse(NativeTarget.outgoing(FRIEND, 50, "wxid_friend-3", 50, 1));
        assertFalse(NativeTarget.outgoing(ROOM, 50, null, 50, 1));
        assertFalse(NativeTarget.outgoing(ROOM, 50, "filehelper", 50, 1));
        assertFalse(NativeTarget.outgoing(ROOM, 50, ROOM, 51, 1));
        assertFalse(NativeTarget.outgoing(ROOM, 50, ROOM, 50, 0));
        assertFalse(NativeTarget.outgoing(ROOM, 0, ROOM, 0, 1));
    }

    @Test public void auxiliaryEvidenceHasOnlyTheLegacyUnscopedException() {
        for (boolean scoped : new boolean[] {false, true}) {
            assertTrue(NativeTarget.media(ROOM, ROOM, scoped));
            assertTrue(NativeTarget.media(FRIEND, FRIEND, scoped));
            assertFalse(NativeTarget.media(FRIEND, ROOM, scoped));
            assertFalse(NativeTarget.media("filehelper", FRIEND, scoped));
            for (String missing : new String[] {null, ""}) {
                assertFalse(NativeTarget.media(ROOM, missing, scoped));
                assertFalse(NativeTarget.media(FRIEND, missing, scoped));
                assertEquals(!scoped, NativeTarget.media("filehelper", missing, scoped));
            }
        }
    }
}
