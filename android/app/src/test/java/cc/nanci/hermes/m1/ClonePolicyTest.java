package cc.nanci.hermes.m1;

import org.junit.Test;
import static org.junit.Assert.*;

public class ClonePolicyTest {
    @Test public void onlyPinnedCloneAndMainProcess() {
        String wx = "com.tencent.mm";
        int clone = 99910355;
        assertTrue(ClonePolicy.acceptsHost(clone, wx, wx, clone));
        for (int other : new int[] {10355, 99910037, 0, 2000, 99910356, -1}) {
            assertFalse(ClonePolicy.acceptsHost(other, wx, wx, other));
            assertFalse(ClonePolicy.acceptsHost(other, wx, wx, clone));
            assertFalse(ClonePolicy.acceptsHost(clone, wx, wx, other));
        }
        assertFalse(ClonePolicy.acceptsHost(clone, wx, wx + ":push", clone));
        assertFalse(ClonePolicy.acceptsHost(clone, "com.other", wx, clone));
    }
    @Test public void noNeighborBuildOrSignerFallback() {
        assertTrue(ClonePolicy.acceptsBuild("8.0.81", 3240, ClonePolicy.CERT, true));
        assertFalse(ClonePolicy.acceptsBuild("8.0.80", 3220, ClonePolicy.CERT, true));
        assertFalse(ClonePolicy.acceptsBuild("8.0.81", 3220, ClonePolicy.CERT, true));
        assertFalse(ClonePolicy.acceptsBuild("8.0.81", 3240, "other", true));
        assertFalse(ClonePolicy.acceptsBuild("8.0.81", 3240, ClonePolicy.CERT, false));
    }
}
