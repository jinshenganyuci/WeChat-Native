// Adapted from WeChat Observatory, MIT. See src/main/assets/NOTICE.txt.
package cc.nanci.hermes.power;

import android.os.Build;
import android.os.Process;

import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;

import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Optional, process-lifetime Hans exemption for an explicitly registered WeChat UID. */
public final class OplusRealtimePolicy {
    // This is a private OEM contract, not a promise that all Android 16 ROMs match.
    // Require a new static audit and on-device validation for every ROM update.
    private static final String AUDITED_BUILD =
            "OnePlus/PJZ110/OP5D0DL1:16/BP2A.250605.015/V.3205195-ced00f-d0523d:user/release-keys";
    private static final AtomicBoolean FAILED = new AtomicBoolean();
    private static boolean installed;

    private OplusRealtimePolicy() { }

    static boolean isAuditedBuild() {
        return Build.VERSION.SDK_INT == 36 && AUDITED_BUILD.equals(Build.FINGERPRINT);
    }

    public static synchronized void install(ClassLoader loader) {
        if (installed || FAILED.get() || Process.myUid() != 1000 || !isAuditedBuild()) return;
        List<XC_MethodHook.Unhook> hooks = new ArrayList<>();
        try {
            HansPolicyContract contract = new HansPolicyContract(
                    Class.forName("com.android.server.am.OplusHansManager", false, loader),
                    Class.forName("com.android.server.hans.OplusHansImportance", false, loader),
                    Class.forName("com.android.server.hans.OplusHansPackage", false, loader),
                    Class.forName("com.android.server.hans.scene.HansSceneManager", false, loader));
            hooks.add(XposedBridge.hookMethod(contract.importance, new XC_MethodHook() {
                @Override protected void afterHookedMethod(MethodHookParam param) {
                    if (FAILED.get() || !SystemProtectionRegistry.isProtectedUid(ProtectionTokens.CLONE_UID)
                            || param.hasThrowable() || !Boolean.FALSE.equals(param.getResult())) return;
                    try {
                        Object pkg = param.args[0];
                        if (!eligible(contract, pkg)) return;
                        synchronized (contract.lock.invoke(pkg)) {
                            if (!SystemProtectionRegistry.isProtectedUid(ProtectionTokens.CLONE_UID)) return;
                            contract.reason.invoke(pkg, "Hermes M2 clone lease");
                            param.setResult(true);
                        }
                    } catch (Throwable failure) { disable(failure); }
                }
            }));
            if (!SystemProtectionRegistry.install(loader)) {
                throw new IllegalStateException("Unsupported receiver lifecycle contract");
            }
            SystemProtectionRegistry.setQueryDecisionSupplier(() -> {
                try { return !FAILED.get() && contract.isThermallyUnrestricted(); }
                catch (Throwable failure) { disable(failure); return false; }
            });
            installed = true;
            SystemProtectionRegistry.setPolicyAvailable(true);
            XposedBridge.log("HermesM2Power: optional Hans policy ready; no UID registered yet");
        } catch (Throwable unsupported) {
            SystemProtectionRegistry.setPolicyAvailable(false);
            for (XC_MethodHook.Unhook hook : hooks) {
                try { hook.unhook(); } catch (Throwable ignored) { }
            }
            disable(unsupported);
        }
    }

    private static boolean eligible(HansPolicyContract contract, Object pkg) throws Exception {
        return pkg != null && eligible(contract, (Integer) contract.uid.invoke(pkg),
                (String) contract.packageName.invoke(pkg));
    }

    private static boolean eligible(HansPolicyContract contract, int uid, String name) throws Exception {
        if (FAILED.get() || uid != ProtectionTokens.CLONE_UID || !ProtectionTokens.WECHAT.equals(name)
                || !SystemProtectionRegistry.isProtectedUid(uid)) return false;
        return contract.isThermallyUnrestricted();
    }

    private static void disable(Throwable failure) {
        SystemProtectionRegistry.setPolicyAvailable(false);
        if (FAILED.compareAndSet(false, true)) {
            XposedBridge.log("HermesM2Power disabled; original power policy retained: "
                    + failure.getClass().getSimpleName());
        }
    }
}
