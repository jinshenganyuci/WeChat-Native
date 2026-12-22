package cc.nanci.hermes.m1.adapter;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.SortedSet;
import org.junit.Test;

import static org.junit.Assert.*;

public class NativeDirectoryTest {
    @Test public void identityIsNotANicknameOrAServiceAccount() throws Exception {
        assertTrue(NativeDirectory.personal("wxid_friend", "me"));
        assertFalse(NativeDirectory.personal("wxid_friend", ""));
        assertFalse(NativeDirectory.personal("wxid_friend", null));
        for (String id : new String[]{null, "", "me", "123@chatroom", "gh_public", "weixin",
                "helper_entry", "filehelper", "newsapp", "notifymessage", "wxid_friend\n", "wxid_A;wxid_B"}) {
            assertFalse(NativeDirectory.personal(id, "me"));
            assertFalse(NativeDirectory.friend(null, "me", id));
        }
    }

    @Test public void rosterIsSortedByIdAndRequiresThisAccountsMembership() throws Exception {
        SortedSet<String> ids = NativeDirectory.memberIds("wxid_z;self;wxid_b;wxid_A;", "self");
        assertEquals(Arrays.asList("wxid_A", "wxid_b", "wxid_z"), new ArrayList<>(ids));
        assertEquals(Arrays.asList("wxid_b", "wxid_z"), new ArrayList<>(ids.tailSet("wxid_b")));
        for (String malformed : new String[]{null, "", "wxid_a;wxid_b", "self2;wxid_b", "self;bob;bob",
                "self;;bob", "self;nickname,alice", "self;wxid_A\0", "self;gh_service", "self;1@chatroom",
                "self;alice;self;", "self;" + "A".repeat(129)}) {
            assertThrows(IOException.class, () -> NativeDirectory.memberIds(malformed, "self"));
        }
    }

    @Test public void nativeMentionRequiresEveryCurrentMemberAndTheirPublicLabel() throws Exception {
        List<String> ids = List.of("wxid_z", "wxid_b");
        SortedSet<String> roster = NativeDirectory.memberIds("wxid_b;self;wxid_z;", "self");
        Map<String, String> names = Map.of("wxid_b", "小梨", "wxid_z", "小明");
        List<String> labels = List.of("小明", "小梨");
        assertTrue(NativeDirectory.matchesMembers(roster, ids, labels, names));
        assertTrue(NativeDirectory.matchesMembers(roster, ids, ids, Map.of()));
        assertFalse(NativeDirectory.matchesMembers(roster, ids, List.of("小梨", "小明"), names));
        assertFalse(NativeDirectory.matchesMembers(roster, ids, List.of("私人备注", "小梨"), names));
        assertFalse(NativeDirectory.matchesMembers(roster, ids, labels, Map.of("wxid_z", "小明")));
        roster.remove("wxid_b");
        assertFalse(NativeDirectory.matchesMembers(roster, ids, labels, names));
        assertFalse(NativeDirectory.matchesMembers(roster, ids, ids, Map.of()));
    }

    @Test public void lookupUsesLiteralSubstringAndStableDisplayPriority() {
        NativeDirectory.Card rich = new NativeDirectory.Card("wxid_X", "昵称🚀", "指定备注", "Alias", true);
        for (String q : new String[]{"", "aliAS", "昵称", "wxid_x", "备注"}) assertTrue(rich.matches(q));
        assertFalse(rich.matches("%"));
        assertFalse(rich.matches("' OR 1=1"));
        assertEquals("指定备注", rich.display());
        assertEquals("昵称", new NativeDirectory.Card("x", "昵称", " ", "", false).display());
        assertEquals("wxid_X", new NativeDirectory.Card("wxid_X", "", "", "Alias", false).display());
    }

    private static byte[] member(String id, String name) throws Exception {
        byte[] user = id.getBytes(StandardCharsets.UTF_8);
        byte[] label = name.getBytes(StandardCharsets.UTF_8);
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        out.write(10);
        out.write(6 + user.length + label.length);
        out.write(10);
        out.write(user.length);
        out.write(user);
        out.write(24);
        out.write(1);
        out.write(18);
        out.write(label.length);
        out.write(label);
        return out.toByteArray();
    }

    private static byte[] concat(byte[]... values) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (byte[] value : values) out.write(value);
        return out.toByteArray();
    }

    @Test public void roomNameSearchAndMentionsUseMemberIdAndNoPrivateRemarks() throws Exception {
        SortedSet<String> roster = NativeDirectory.memberIds("wxid_z;self;wxid_a;", "self");
        byte[] data = concat(member("self", "分身"), member("wxid_z", "星河管理员"),
                new byte[]{16, 1}, member("wxid_a", "北斗🚀"));
        Map<String, String> names = RoomDisplayNames.decode(data, roster, "self");
        assertEquals(Map.of("wxid_z", "星河管理员", "wxid_a", "北斗🚀"), names);
        NativeDirectory.Card card = new NativeDirectory.Card("wxid_z", "小赵", "私人备注", "alias", true);
        assertTrue(card.matches("管理员", names.get(card.id)));
        assertTrue(card.matches("私人备注", names.get(card.id)));
        assertEquals("星河管理员", card.publicName(names.get(card.id)));
        assertEquals("小赵", card.publicName(""));
        List<String> ids = List.of("wxid_z", "wxid_a");
        Map<String, String> nicknames = Map.of("wxid_z", "小赵");
        assertTrue(NativeDirectory.matchesMembers(roster, ids, List.of("星河管理员", "北斗🚀"), nicknames, names));
        assertTrue(NativeDirectory.matchesMembers(roster, ids, List.of("小赵", "北斗🚀"), nicknames, names));
        for (String mismatch : List.of("私人备注", "北斗🚀", "过期名片")) {
            assertFalse(NativeDirectory.matchesMembers(roster, ids, List.of(mismatch, "北斗🚀"), nicknames, names));
        }
        roster.remove("wxid_z");
        assertFalse(NativeDirectory.matchesMembers(roster, ids, List.of("星河管理员", "北斗🚀"), nicknames, names));
    }

    @Test public void invalidRoomDataCannotAssignANameByPositionOrLeakPartialRecords() throws Exception {
        SortedSet<String> roster = NativeDirectory.memberIds("wxid_z;self;wxid_a;", "self");
        byte[] valid = member("wxid_a", "测试");
        for (byte[] invalid : new byte[][]{null, {}, new byte[RoomDisplayNames.MAX_BYTES + 1],
                concat(valid, member("stale", "不在本群")), concat(valid, valid),
                concat(valid, new byte[]{10, 1, 0}), concat(valid, new byte[]{10, (byte) 255}),
                Arrays.copyOf(valid, valid.length - 1), concat(valid, new byte[]{10, 3, 10, 1, (byte) 0xff})}) {
            assertTrue(RoomDisplayNames.decode(invalid, roster, "self").isEmpty());
        }
    }

    @Test public void invalidPageIsRejectedBeforeAccessingHost() {
        for (int n : new int[]{-1, 0, 201}) {
            assertThrows(IOException.class, () -> NativeDirectory.query(null, "self", "", "", "", n));
        }
        assertThrows(IOException.class, () -> NativeDirectory.query(null, "self", "none", "", "", 1));
        assertThrows(IOException.class, () -> NativeDirectory.query(null, "self", "", "", "a,b", 1));
        assertThrows(IOException.class, () -> NativeDirectory.query(null, "self", "", "a".repeat(257), "", 1));
        assertThrows(IOException.class, () -> NativeDirectory.query(null, "self", "1@chatroom", "", "2@chatroom", 1));
    }
}
