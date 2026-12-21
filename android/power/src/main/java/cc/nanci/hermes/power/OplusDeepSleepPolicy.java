package cc.nanci.hermes.power;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.os.Process;
import android.util.Log;
import java.util.concurrent.atomic.AtomicBoolean;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/**
 * Optional device-wide OEM night policy, evaluated afresh at SENSING only.
 * Never touch radio settings, a pending recovery, dispatch messages, or firewall rules.
 */
final class OplusDeepSleepPolicy {
    private static final String TAG = "HermesM2Power";
    private static final AtomicBoolean FAILED = new AtomicBoolean();
    private static boolean installed;
    private static Boolean auditedPackage;

    private OplusDeepSleepPolicy() {}

    static synchronized void install(ClassLoader loader) {
        if (!BuildConfig.DEEP_SLEEP_ENABLED || installed || FAILED.get()
                || !OplusRealtimePolicy.isAuditedBuild() || Process.myUid() != 1000) return;
        try {
            OplusDeepSleepContract contract = new OplusDeepSleepContract(
                    Class.forName("com.oplus.deepsleep.ControllerCenter", false, loader),
                    Class.forName("com.oplus.deepsleep.ControllerCenter$WorkHandler", false, loader));
            XposedBridge.hookMethod(contract.eligibility, new XC_MethodHook() {
                @Override protected void afterHookedMethod(MethodHookParam param) {
                    if (FAILED.get() || param.hasThrowable() || !Boolean.FALSE.equals(param.getResult())) return;
                    try {
                        Object controller = param.thisObject;
                        Context context = (Context) contract.context(controller);
                        if (!auditedPackage(context)) return;
                        Object lock = contract.lock(controller);
                        synchronized (lock) {
                            if (!contract.cleanSensing(controller)) return;
                        }
                        // No reusable permits. AMS checks the live lease and all thermal gates.
                        if (!RealtimePolicyQuery.isProtectionActive(context)) return;
                        synchronized (lock) {
                            if (FAILED.get() || !contract.cleanSensing(controller)) return;
                            param.setResult(true);
                        }
                        Log.i(TAG, "battery_fresh_sensing_keep_network");
                    } catch (Throwable error) { fail(error); }
                }
            });
            installed = true;
            Log.i(TAG, "battery_policy_installed");
        } catch (Throwable error) { fail(error); }
    }

    private static synchronized boolean auditedPackage(Context context) throws Exception {
        if (context == null || !RealtimePolicyQuery.BATTERY.equals(context.getPackageName())) return false;
        if (auditedPackage == null) {
            PackageInfo info = context.getPackageManager().getPackageInfo(RealtimePolicyQuery.BATTERY, 0);
            auditedPackage = info.applicationInfo != null && info.applicationInfo.uid == 1000
                    && info.getLongVersionCode() == 29 && "1.2.9".equals(info.versionName);
            if (!auditedPackage) Log.i(TAG, "battery_version_unsupported");
        }
        return auditedPackage;
    }

    private static void fail(Throwable error) {
        if (FAILED.compareAndSet(false, true)) {
            Log.w(TAG, "battery_policy_inactive " + error.getClass().getSimpleName());
        }
    }
}
