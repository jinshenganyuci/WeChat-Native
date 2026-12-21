package cc.nanci.hermes.m1.adapter;

import org.junit.Test;
import static org.junit.Assert.*;

public class Profile3240Test {
    private static boolean initialized;

    private static final class Fixture {
        static { initialized = true; }
        private boolean sample(long id, byte[] bytes) { throw new AssertionError("invoked"); }
    }

    @Test public void checksExactDeclarationWithoutInitializingOrInvoking() {
        ClassLoader loader = getClass().getClassLoader();
        String owner = Fixture.class.getName();
        assertEquals('1', Profile3240.check(loader, owner, "sample", "boolean", "long", "[B"));
        assertEquals('0', Profile3240.check(loader, owner, "sample", "void", "long", "[B"));
        assertEquals('0', Profile3240.check(loader, owner, "sample", "boolean", "[B", "long"));
        assertEquals('0', Profile3240.check(loader, owner, "toString", "java.lang.String"));
        assertFalse(initialized);
    }

    @Test public void isolatesMissingTypesAndLinkageErrorsWithoutLeakingDetails() {
        int[] attempts = {0};
        ClassLoader unavailable = new ClassLoader(null) {
            @Override protected Class<?> loadClass(String name, boolean resolve)
                    throws ClassNotFoundException {
                switch (attempts[0]++) {
                    case 0: throw new NoClassDefFoundError("sensitive detail");
                    case 1: throw new SecurityException("private text");
                    default: throw new ClassNotFoundException(name);
                }
            }
        };
        assertEquals("sig3240 gif=00 file=0 at=00", Profile3240.inspect(unavailable));
        assertEquals(5, attempts[0]);
        assertEquals("sig3240 gif=00 file=0 at=00", Profile3240.inspect(null));
    }
}
