package cc.nanci.hermes.m1.adapter;

import java.io.IOException;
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
