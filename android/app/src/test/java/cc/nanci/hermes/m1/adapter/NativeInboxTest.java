package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.Set;
import org.junit.Test;

public final class NativeInboxTest {
    private static final String SELF = "wxid_me";
    private static final String FRIEND = "wxid_a";
    private static final String ROOM = "3321@chatroom";
    private static final Set<String> ALLOWED = Set.of(FRIEND);

    private static NativeInbox.Header header(String chat, long type, String sender) {
        return new NativeInbox.Header(1, 100, chat, type, sender);
    }

    private static byte[] mention(String list) {
        byte[] data = ("<msgsource><atuserlist>" + list + "</atuserlist></msgsource>")
                .getBytes(StandardCharsets.UTF_8);
        return ByteBuffer.allocate(data.length + 10).put((byte) '{').putShort((short) 0)
                .putInt(0).putShort((short) data.length).put(data).put((byte) '}').array();
    }

    @Test public void privateIdentityIgnoresTheMessageBodyAndMentions() {
        NativeInbox.Header h = header(FRIEND, 1, "someone_else");
        assertTrue(h.allowed(SELF, ALLOWED));
        assertEquals(FRIEND, h.sender);
        assertEquals("", h.prefix());
        assertEquals("someone_else:\nhello", h.body("someone_else:\nhello"));
        assertEquals(Set.of(), h.recipients(SELF, mention(SELF)));
        assertFalse(header("stranger", 1, FRIEND).allowed(SELF, ALLOWED));
    }

    @Test public void untrustedPrivateRoomAndOutgoingRecordsAreFiltered() {
        for (String id : new String[]{SELF, "gh_bot", "all", "filehelper", "fmessage",
                "masssendapp", "fake@chatroom2", "fake room", "wxid_a\n"}) {
            assertFalse(header(id, 1, "").allowed(SELF, Set.of(id)));
            assertFalse(header(ROOM, 1, id).allowed(SELF, Set.of(id)));
        }
        assertFalse(header(ROOM, 0, FRIEND).allowed(SELF, ALLOWED));
        assertFalse(header(FRIEND, 0, "").allowed(SELF, ALLOWED));
        assertFalse(header(ROOM, 1, "not_friend").allowed(SELF, ALLOWED));
        assertFalse(header(ROOM, 1, FRIEND).allowed(SELF, Set.of()));
        assertFalse(new NativeInbox.Header(0, 100, FRIEND, 1, "").allowed(SELF, ALLOWED));
        assertFalse(new NativeInbox.Header(1, 0, FRIEND, 1, "").allowed(SELF, ALLOWED));
    }

    @Test public void exactRoomPrefixAndNativeMentionAreBothRequired() {
        NativeInbox.Header h = header(ROOM, 1, FRIEND);
        assertTrue(h.allowed(SELF, ALLOWED));
        assertEquals(FRIEND + ":\n", h.prefix());
        assertEquals("@me hi\n", h.body(FRIEND + ":\n@me hi\n"));
        assertNull(h.body("wxid_a2:\n@me hi"));
        assertNull(h.body("stranger:\n" + FRIEND + ":\n@me hi"));
        assertNull(h.body(" " + FRIEND + ":\n@me hi"));
        assertNull(h.body(FRIEND + ":\r\n@me hi"));
        assertNull(h.recipients(SELF, null));
        for (String list : new String[]{"all", "all," + SELF, SELF + ",ALL", SELF + "2",
                "wxid_ME", SELF + ",gh_00", SELF + ",weixin"}) {
            assertNull(h.recipients(SELF, mention(list)));
        }
        assertEquals(Set.of(SELF, "wxid_b"), h.recipients(SELF, mention("wxid_b," + SELF)));
    }

    @Test public void fixedWindowCarriesOnlyThisOwnersUnaddressedMessages() {
        long now = 500000;
        NativeInbox.Followup w = new NativeInbox.Followup(FRIEND, 120000, "", "", 0);
        NativeInbox.Header start = new NativeInbox.Header(1, 101, ROOM, 1, FRIEND, now, "", false);
        NativeInbox.Header next = new NativeInbox.Header(2, 102, ROOM, 1, FRIEND, now + 50, "", false);
        NativeInbox.Header ownerWithoutWindow = w.candidate(next, now);
        assertTrue(ownerWithoutWindow.owner);
        assertNull(ownerWithoutWindow.recipients(SELF, null));
        w.advance(start, true, "查一下", now);
        NativeInbox.Header h = w.candidate(next, now + 50);
        assertEquals("101", h.followup);
        assertTrue(h.owner);
        assertEquals(Set.of(), h.recipients(SELF, null));
        assertEquals(Set.of(), h.recipients(SELF, mention("")));
        assertEquals(Set.of(SELF), h.recipients(SELF, mention(SELF)));
        assertNull(h.recipients(SELF, mention("other")));
        assertNull(h.recipients(SELF, mention("all")));
        assertNull(h.recipients(SELF, mention("all," + SELF)));
        assertNull(h.recipients(SELF, new byte[]{1, 2, 3}));
        for (long type : new long[]{1, 3, 34, 43, 49, 0x41000031}) {
            NativeInbox.Header owner = new NativeInbox.Header(3, 103, ROOM, type, FRIEND, now + 500, "", false);
            NativeInbox.Header stranger = new NativeInbox.Header(4, 104, ROOM, type, "other", now + 500, "", false);
            NativeInbox.Header otherRoom = new NativeInbox.Header(5, 105, "7@chatroom", type, FRIEND, now + 500, "", false);
            NativeInbox.Header ownerCandidate = w.candidate(owner, now + 500);
            assertTrue(ownerCandidate.owner);
            assertEquals(Set.of(), ownerCandidate.recipients(SELF, null));
            NativeInbox.Header strangerCandidate = w.candidate(stranger, now + 500);
            assertFalse(strangerCandidate.owner);
            assertNull(strangerCandidate.recipients(SELF, null));
            assertNull(w.candidate(otherRoom, now + 500).recipients(SELF, null));
        }
        w.advance(h, false, "继续发吧", now + 50);
        assertNull(w.candidate(next, now + 120000).recipients(SELF, null));
        w.advance(h, false, "/结束跟进", now + 100);
        assertNull(w.candidate(next, now + 150).recipients(SELF, null));
        assertEquals(Set.of(), new NativeInbox.Header(2, 102, ROOM, 3, FRIEND, "101").recipients(SELF, null));
        assertNull(new NativeInbox.Header(2, 102, ROOM, 3, FRIEND, "102").recipients(SELF, null));
    }

    @Test public void metadataOnlyForKnownMediaAndNoUnknownXmlForwarding() {
        assertEquals("image", header(FRIEND, 3, "").kind());
        assertEquals("native_gif", header(FRIEND, 0x100031, "").kind());
        assertEquals("file", header(FRIEND, 0x41000031, "").kind());
        for (long type : new long[]{3, 0x100031, 0x41000031}) {
            assertEquals("", header(FRIEND, type, "").body("<private_xml/>"));
        }
        for (long type : new long[]{47, 49, 10000, -1, (1L << 32) + 1}) {
            assertFalse(header(FRIEND, type, "").allowed(SELF, ALLOWED));
        }
    }

    @Test public void phase2RequiresNativeTypesAndTrustedSenders() {
        assertEquals("voice", header(FRIEND, 34, "").kind());
        assertEquals("video", header(FRIEND, 43, "").kind());
        assertEquals("video", header(FRIEND, 62, "").kind());
        assertEquals("quote", header(FRIEND, 0x31000031, "").kind());
        assertNull(header(FRIEND, 49, "").kind());
        assertNull(header(FRIEND, 0x39000031, "").kind());
        for (long type : new long[]{34, 43, 62, 0x31000031}) {
            NativeInbox.Header h = header(ROOM, type, FRIEND);
            assertTrue(h.allowed(SELF, ALLOWED));
            assertFalse(header(ROOM, type, "other").allowed(SELF, ALLOWED));
            assertFalse(header("other", type, FRIEND).allowed(SELF, ALLOWED));
            assertNull(h.recipients(SELF, null));
            assertNull(h.recipients(SELF, mention("all," + SELF)));
            assertEquals(Set.of(SELF), h.recipients(SELF, mention(SELF)));
            assertEquals("", header(FRIEND, type, "").body("<raw_xml/>"));
        }
    }

    @Test public void nativeMediaPrefixesNeverTurnIntoTextOrASecondSender() {
        assertEquals(FRIEND + ":\n", header(ROOM, 0x31000031, FRIEND).prefix());
        for (long type : new long[]{34, 43, 62}) {
            NativeInbox.Header h = header(ROOM, type, FRIEND);
            assertEquals(FRIEND + ":", h.prefix());
            assertEquals("", h.body(FRIEND + ":\n<msg/>"));
            assertEquals("", h.body(FRIEND + (type == 34 ? ": <msg/>" : ":0:0\n")));
            assertNull(h.body(FRIEND + (type == 34 ? ":0:0\n" : ": <msg/>")));
            assertNull(h.body(FRIEND + "_2:\n<msg/>"));
            assertNull(h.body("other:\n" + FRIEND + ":\n<msg/>"));
            assertNull(h.body("<msg sender='" + FRIEND + "'/>"));
            assertNull(h.body(null));
        }
    }

    @Test public void textBoundedByCodePointAndUnaltered() {
        NativeInbox.Header h = header(FRIEND, 1, "");
        String value = "🪴".repeat(8000);
        assertEquals(value, h.body(value));
        assertNull(h.body(value + "x"));
        assertNull(h.body("  \n\t\u00a0\u0085"));
        assertNull(h.body("invalid\ud800"));
        assertNull(h.body("invalid\0text"));
        assertNull(NativeInbox.checkedText(null));
        assertNull(header(ROOM, 1, FRIEND).body(FRIEND + ":\n"));
    }

    @Test public void initialAndDisabledCheckpointsNeverOpenHistoryOrSkipFirstNewRow() {
        assertTrue(NativeInbox.baselineOnly(-1, ALLOWED));
        assertEquals(27, NativeInbox.baseline(-1, 27));
        assertEquals(0, NativeInbox.baseline(-1, 0));
        assertFalse(NativeInbox.baselineOnly(0, ALLOWED));
        assertTrue(NativeInbox.baselineOnly(27, Set.of()));
        assertEquals(29, NativeInbox.baseline(27, 29));
        assertEquals(27, NativeInbox.baseline(27, 0));
        assertFalse(NativeInbox.baselineOnly(27, ALLOWED));
    }
}
