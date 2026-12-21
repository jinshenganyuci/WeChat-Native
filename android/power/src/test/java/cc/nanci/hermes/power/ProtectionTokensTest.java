package cc.nanci.hermes.power;

import android.os.IBinder;
import java.lang.reflect.Proxy;
import java.util.function.BooleanSupplier;
import org.junit.Before;
import org.junit.Test;
import static org.junit.Assert.*;

/** JVM-only lifecycle tests. Fake identity values exercise the registry, not an Android device. */
public final class ProtectionTokensTest {
    private static final int UID = 99910355, PID = 3050;
    private final Object lock = new Object();
    private final ProtectionTokens tokens = new ProtectionTokens();
    private final Token clone = new Token();
    private final Token battery = new Token();
    private long epoch;

    @Before public void prepare() {
        tokens.setPolicyAvailable(true);
        epoch = tokens.epoch();
        assertTrue(tokens.allowModule(epoch, true));
    }

    private boolean register(int uid, int pid, String pkg, boolean privateReceiver) {
        return tokens.register(lock, () -> new ProtectionTokens.Registration(
                clone.binder, uid, pid, pkg, privateReceiver), uid, PID, epoch);
    }

    private void enable() {
        assertTrue(register(UID, PID, "com.tencent.mm", true));
        assertTrue(tokens.containsUid(UID));
    }

    private Boolean query(int uid, int pid, String name, BooleanSupplier thermal) {
        return tokens.queryPolicy(lock, () -> new ProtectionTokens.Registration(
                battery.binder, uid, pid, name, true), uid, 41, thermal);
    }

    @Test public void onlyExactCloneCanRegisterEvenWithMatchingCallerIdentity() {
        for (int uid : new int[]{10355, 1000, 99910356, 99900355}) {
            assertFalse(register(uid, PID, "com.tencent.mm", true));
        }
        assertFalse(register(UID, PID + 1, "com.tencent.mm", true));
        assertFalse(register(UID, PID, "different.package", true));
        assertFalse(register(UID, PID, "com.tencent.mm", false));
        assertFalse(tokens.containsUid(UID));
        assertNull(clone.death);
    }

    @Test public void duplicateIsIdempotentAndRemovalIsFinal() {
        enable();
        enable();
        assertEquals(1, clone.links);
        assertFalse(tokens.containsUid(10355));
        tokens.remove(clone.binder);
        assertFalse(tokens.containsUid(UID));
        assertNull(clone.death);
    }

    @Test public void deathAndPackageChangesRevokeTokens() {
        enable();
        clone.death.binderDied();
        assertFalse(tokens.containsUid(UID));
        enable();
        tokens.revokeModule();
        assertFalse(tokens.containsUid(UID));
        assertFalse(tokens.allowModule(epoch, true));
        assertFalse(register(UID, PID, "com.tencent.mm", true));
    }

    @Test public void deadTokenCannotRegisterOrRemainActive() {
        clone.alive = false;
        assertFalse(register(UID, PID, "com.tencent.mm", true));
        clone.alive = true;
        enable();
        clone.alive = false;
        assertFalse(tokens.containsUid(UID));
        assertEquals(Boolean.FALSE, query(1000, 41, "com.oplus.battery", () -> true));
    }

    @Test public void onlyMatchingSystemBatteryReceiverCanRequestDecision() {
        enable();
        assertNull(query(1001, 41, "com.oplus.battery", () -> true));
        assertNull(query(1000, 42, "com.oplus.battery", () -> true));
        assertNull(query(1000, 41, "android", () -> true));
        assertEquals(Boolean.TRUE, query(1000, 41, "com.oplus.battery", () -> true));
        assertEquals(Boolean.FALSE, query(1000, 41, "com.oplus.battery", () -> false));
        assertEquals(Boolean.FALSE, query(1000, 41, "com.oplus.battery", () -> {
            throw new IllegalStateException();
        }));
        assertEquals(0, battery.links);
    }

    @Test public void revocationDuringThermalReadCannotGrantNightPolicy() {
        enable();
        assertEquals(Boolean.FALSE, query(1000, 41, "com.oplus.battery", () -> {
            tokens.remove(clone.binder);
            return true;
        }));
        assertFalse(tokens.containsUid(UID));
    }

    private static final class Token {
        boolean alive = true;
        int links;
        IBinder.DeathRecipient death;
        final IBinder binder = (IBinder) Proxy.newProxyInstance(
                getClass().getClassLoader(), new Class<?>[]{IBinder.class}, (proxy, method, args) -> {
                    switch (method.getName()) {
                        case "hashCode": return System.identityHashCode(proxy);
                        case "equals": return proxy == args[0];
                        case "isBinderAlive": return alive;
                        case "linkToDeath":
                            death = (IBinder.DeathRecipient) args[0];
                            links++;
                            return null;
                        case "unlinkToDeath":
                            if (death != args[0]) return false;
                            death = null;
                            return true;
                        default: throw new UnsupportedOperationException(method.getName());
                    }
                });
    }
}
