package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;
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

    @Test public void roomAndPersonGrantsAreExactIndependentAndBounded() throws Exception {
        assertEquals(ALLOWED, NativeInbox.grants(1, i -> FRIEND, false));
        assertEquals(Set.of(ROOM), NativeInbox.grants(1, i -> ROOM, true));
        assertEquals(500, NativeInbox.grants(500, i -> i + "@chatroom", true).size());
        assertEquals(500, NativeInbox.grants(500, i -> "wxid_" + i, false).size());
        assertTrue(NativeInbox.grants(0, i -> null, false).isEmpty());
        assertThrows(IOException.class, () -> NativeInbox.grants(501, i -> i + "@chatroom", true));
        assertThrows(IOException.class, () -> NativeInbox.grants(2, i -> ROOM, true));
        assertThrows(IOException.class, () -> NativeInbox.grants(1, i -> ROOM, false));
        for (Object id : new Object[]{FRIEND, null, "*", 123, ROOM + "\n", "@chatroom", "x@chatroom2"}) {
            assertThrows(IOException.class, () -> NativeInbox.grants(1, i -> id, true));
        }
        assertTrue(NativeInbox.baselineOnly(-1, Set.of(), Set.of(ROOM)));
        assertFalse(NativeInbox.baselineOnly(0, Set.of(), Set.of(ROOM)));
        assertTrue(NativeInbox.baselineOnly(24, Set.of(), Set.of()));
    }

    @Test public void groupMembersDoNotAcquirePersonalOrCrossRoomAdmission() throws Exception {
        String stranger = "wxid_stranger";
        Map<String, Boolean> friends = new HashMap<>();
        for (String member : new String[]{stranger, FRIEND}) {
            NativeInbox.Header h = new NativeInbox.Header(1, 100, ROOM, 1, member, 1, FRIEND, Set.of(ROOM));
            assertTrue(h.admitted(null, SELF, ALLOWED, friends));
            assertTrue(h.roomGrant);
            assertEquals(FRIEND.equals(member), h.owner);
            assertEquals(Set.of(SELF), h.recipients(SELF, mention(SELF)));
            assertNull(h.recipients(SELF, null));
            assertNull(h.body("wxid_forged:\n" + member + ":\n@me hi"));
        }
        assertTrue(friends.isEmpty());
        for (String chat : new String[]{stranger, "other@chatroom", "3321@chatroom2"}) {
            NativeInbox.Header h = new NativeInbox.Header(2, 101, chat, 1, stranger, 2, FRIEND, Set.of(ROOM));
            assertFalse(h.roomGrant);
            assertFalse(h.admitted(null, SELF, ALLOWED, friends));
        }
        // A fresh scan after revocation never inherits the previous room grant.
        NativeInbox.Header next = new NativeInbox.Header(3, 102, ROOM, 1, stranger, 3, FRIEND, Set.of());
        assertFalse(next.admitted(null, SELF, ALLOWED, friends));
        assertFalse(next.admitted(null, SELF, Set.of(stranger), Map.of(stranger, false)));
        assertTrue(next.admitted(null, SELF, Set.of(stranger), Map.of(stranger, true)));
    }

    @Test public void groupGrantCannotExemptStrangersFromNativeMentionsOrSelectSystemRows() throws Exception {
        for (long type : new long[]{1, 3, 34, 43, 47, 49, 62, 0x100031, 0x41000031, NativeInbox.APP_QUOTE}) {
            NativeInbox.Header h = new NativeInbox.Header(1, 100, ROOM, type, "wxid_stranger", 1, FRIEND, Set.of(ROOM));
            assertTrue(h.admitted(null, SELF, Set.of(), Map.of()));
            assertNull(h.recipients(SELF, null));
            assertNull(h.recipients(SELF, null, "candidate"));
            assertNull(h.recipients(SELF, mention("all")));
            assertNull(h.recipients(SELF, mention("other")));
            assertNull(h.recipients(SELF, new byte[]{1, 2}));
            assertEquals(Set.of(SELF), h.recipients(SELF, mention(SELF)));
        }
        for (String id : new String[]{SELF, "gh_bot", "filehelper", null, "", "wxid_a\n", ROOM}) {
            NativeInbox.Header h = new NativeInbox.Header(1, 100, ROOM, 1, id, 1, FRIEND, Set.of(ROOM));
            assertFalse(h.admitted(null, SELF, ALLOWED, Map.of()));
        }
        for (long type : new long[]{0, 10000}) {
            NativeInbox.Header h = new NativeInbox.Header(1, 100, ROOM, type, FRIEND, 1, FRIEND, Set.of(ROOM));
            assertFalse(h.admitted(null, SELF, ALLOWED, Map.of()));
        }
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

    @Test public void ownerMentionOnlyAddressesThatOneMessageInTheBatch() {
        String owner = NativeInbox.verifiedOwner(SELF, ALLOWED, FRIEND);
        assertEquals(FRIEND, owner);
        NativeInbox.Header start = new NativeInbox.Header(1, 101, ROOM, 1, FRIEND, 3000, owner);
        assertTrue(start.owner);
        assertEquals(Set.of(SELF), start.recipients(SELF, mention(SELF)));
        for (long type : new long[]{1, 3, 34, 43, 47, 49, 62, 0x100031, 0x41000031}) {
            NativeInbox.Header next = new NativeInbox.Header(2, 102, ROOM, type, FRIEND, 3001, owner);
            assertTrue(next.owner);
            assertNull(next.recipients(SELF, null));
            assertNull(next.recipients(SELF, mention("")));
            assertNull(next.recipients(SELF, mention("another")));
            assertNull(next.recipients(SELF, mention("all")));
            assertNull(next.recipients(SELF, mention("all," + SELF)));
            assertNull(next.recipients(SELF, new byte[]{1, 2, 3}));
            assertNull(next.recipients(SELF, null, "file"));
            assertEquals(Set.of(SELF), next.recipients(SELF, mention(SELF)));
            assertNull(next.recipients(SELF, null));
        }
        NativeInbox.Header text = new NativeInbox.Header(3, 103, ROOM, 1, FRIEND, 3002, owner);
        assertNull(text.recipients(SELF, null, "quote"));
        assertNull(text.recipients(SELF, null, "candidate"));
        assertEquals(Set.of(SELF), text.recipients(SELF, mention(SELF)));
    }

    @Test public void onlyTheCurrentGrantedOwnerCanPresentAnUnaddressedQuoteForVerification() {
        for (String owner : new String[]{null, "", SELF, "wxid_other", "all", "wxid_a\n"}) {
            assertNull(NativeInbox.verifiedOwner(SELF, ALLOWED, owner));
        }
        assertNull(NativeInbox.verifiedOwner(SELF, Set.of(), FRIEND));
        String owner = NativeInbox.verifiedOwner(SELF, Set.of(FRIEND, "wxid_other"), FRIEND);
        NativeInbox.Header quote = new NativeInbox.Header(1, 101, ROOM, NativeInbox.APP_QUOTE, FRIEND, 0, owner);
        assertEquals(Set.of(), quote.recipients(SELF, null));
        NativeInbox.Header other = new NativeInbox.Header(2, 102, ROOM, NativeInbox.APP_QUOTE, "wxid_other", 0, owner);
        assertFalse(other.owner);
        assertNull(other.recipients(SELF, null));
        assertEquals(Set.of(SELF), other.recipients(SELF, mention(SELF)));
        NativeInbox.Header ordinary = new NativeInbox.Header(3, 103, ROOM, 1, FRIEND, 0, owner);
        assertNull(ordinary.recipients(SELF, null));
        NativeInbox.Header missing = new NativeInbox.Header(4, 104, ROOM, NativeInbox.APP_QUOTE, FRIEND, 0, null);
        assertNull(missing.recipients(SELF, null));
    }

    @Test public void onlyAuthorizedPrivateStickersWaitForALateServerId() {
        for (long type : new long[]{47, 0x100031}) {
            NativeInbox.Header early = new NativeInbox.Header(1, 0, FRIEND, type, null);
            assertFalse(early.candidate(SELF, ALLOWED));
            assertTrue(early.waitingForServer(SELF, ALLOWED));
            assertFalse(early.waitingForServer(SELF, Set.of()));
            assertFalse(new NativeInbox.Header(1, 0, ROOM, type, FRIEND).waitingForServer(SELF, ALLOWED));
            NativeInbox.Header ready = header(FRIEND, type, null);
            assertFalse(ready.waitingForServer(SELF, ALLOWED));
            assertTrue(ready.candidate(SELF, ALLOWED));
            assertEquals("native_gif", ready.kind());
        }
    }

    @Test public void metadataOnlyForKnownMediaAndNoUnknownXmlForwarding() {
        assertEquals("image", header(FRIEND, 3, "").kind());
        assertEquals("native_gif", header(FRIEND, 0x100031, "").kind());
        assertEquals("native_gif", header(FRIEND, 47, "").kind());
        assertTrue(header(FRIEND, 47, "").allowed(SELF, ALLOWED));
        assertEquals("file", header(FRIEND, 0x41000031, "").kind());
        for (long type : new long[]{3, 47, 0x100031, 0x41000031}) {
            assertEquals("", header(FRIEND, type, "").body("<private_xml/>"));
        }
        for (long type : new long[]{49, 10000, -1, (1L << 32) + 1}) {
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
