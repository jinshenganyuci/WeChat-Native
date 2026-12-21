package cc.nanci.hermes.m1.adapter;

import org.junit.Test;
import static org.junit.Assert.*;

public class NativeTypingTest {
    private static final String SELF = "wxid_my_bot";
    private static final String FRIEND = "wxid_my_friend";
    private static final long NOW = 1_700_000_000_000L;

    private static NativeTyping.Source signal(long local, String server, boolean active) {
        return NativeTyping.Source.create(SELF, FRIEND, local, server, NOW + 2000, active);
    }

    @Test public void acceptsOnlyCanonicalPrivateSource() {
        assertNotNull(signal(1, "97", true));
        assertNull(signal(0, "97", true));
        assertNull(signal(1, "097", true));
        assertNull(signal(1, "9223372036854775808", true));
        for (String target : new String[]{null, SELF, "filehelper", "1@chatroom", "gh_test", "wxid_wi_test"}) {
            assertNull(NativeTyping.Source.create(SELF,target,1,"97",NOW + 1,true));
        }
    }

    @Test public void originMatchesTheActualIncomingMessage() throws Exception {
        NativeTyping.Source source = signal(1, "97", true);
        assertEquals(NOW, NativeTyping.admittedRow(source,1,97,0,1,NOW));
        assertEquals(0, NativeTyping.admittedRow(source,2,97,0,1,NOW));
        assertEquals(0, NativeTyping.admittedRow(source,1,98,0,1,NOW));
        assertEquals(0, NativeTyping.admittedRow(source,1,97,1,1,NOW));
        assertEquals(0, NativeTyping.admittedRow(source,1,97,0,10000,NOW));
    }

    @Test public void rejectsOldAndFutureOriginAndLateWork() {
        assertTrue(NativeTyping.fresh(NOW - 10000,NOW,10000));
        assertFalse(NativeTyping.fresh(NOW - 10001,NOW,10000));
        assertFalse(NativeTyping.fresh(NOW + 1001,NOW,10000));
        assertFalse(NativeTyping.fresh(0,NOW,10000));
        assertTrue(NativeTyping.withinDeadline(NOW + 2000,NOW));
        assertFalse(NativeTyping.withinDeadline(NOW + 2001,NOW));
        assertFalse(NativeTyping.withinDeadline(NOW,NOW));
    }

    @Test public void consumesOneStartAndOneMatchingStopWithoutReplay() {
        var state = new NativeTyping.Signals();
        long token = state.generation();
        assertFalse(state.claim(signal(1,"97",false),1000,token));
        assertTrue(state.claim(signal(1,"97",true),1000,token));
        assertFalse(state.claim(signal(1,"97",true),1001,token));
        assertFalse(state.claim(signal(2,"98",true),1001,token));
        assertFalse(state.claim(signal(1,"98",false),1001,token));
        var other = NativeTyping.Source.create(SELF,"wxid_other_friend",1,"97",NOW + 2000,false);
        assertFalse(state.claim(other,1001,token));
        assertTrue(state.claim(signal(1,"97",false),1002,token));
        assertFalse(state.claim(signal(1,"97",false),1003,token));
        assertFalse(state.claim(signal(1,"97",true),1003,token));
        assertTrue(state.claim(signal(2,"98",true),1003,token));
    }

    @Test public void letsTransientSignalExpireAndDropsDisconnectedWork() {
        var state = new NativeTyping.Signals();
        long token = state.generation();
        assertTrue(state.claim(signal(1,"97",true),1000,token));
        assertFalse(state.claim(signal(1,"97",false),16000,token));
        assertFalse(state.claim(signal(1,"97",true),16000,token));
        assertTrue(state.claim(signal(2,"98",true),16001,token));
        state.disconnect();
        assertFalse(state.claim(signal(3,"99",true),16002,token));
        assertFalse(state.claim(signal(2,"98",false),16002,state.generation()));
        assertFalse(state.claim(signal(2,"98",true),16002,state.generation()));
        assertTrue(state.claim(signal(3,"99",true),16002,state.generation()));
    }
}
