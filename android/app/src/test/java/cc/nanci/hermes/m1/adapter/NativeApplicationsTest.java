package cc.nanci.hermes.m1.adapter;
import org.junit.Test;
import static org.junit.Assert.*;

public class NativeApplicationsTest {
    @Test public void incomingVerificationOnly() throws Exception {
        for(int kind=0;kind<=3;kind++) for(int direction=0;direction<=3;direction++)
            assertEquals(kind==1 && direction%2==0,NativeApplications.incoming(kind,direction,0,600));
        assertFalse(NativeApplications.incoming(1,0,1,601));
        assertFalse(NativeApplications.incoming(1,0,0,0));
        assertEquals("fmessage_msginfo",CurrentStore.table("SELECT rowid FROM fmessage_msginfo LIMIT 1"));
    }
    @Test public void stableScopedRequest() throws Exception {
        String code=NativeApplications.digest("self","100","applicant");
        assertTrue(code.matches("[0-9a-f]{10}"));
        assertEquals(code,NativeApplications.digest("self","100","applicant"));
        assertNotEquals(code,NativeApplications.digest("another","100","applicant"));
        assertNotEquals(code,NativeApplications.digest("self","101","applicant"));
        assertNotEquals(code,NativeApplications.digest("self","100","other"));
    }
    @Test public void cleanControlsAndKeepUnicode() {
        assertEquals("😀张",NativeApplications.clean("\n😀\u202e张\r三",2));
    }
}
