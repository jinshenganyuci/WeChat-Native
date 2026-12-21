package cc.nanci.hermes.power;

import android.os.Process;
import de.robv.android.xposed.IXposedHookLoadPackage;
import de.robv.android.xposed.callbacks.XC_LoadPackage;

/** No app hooks, UI, networking, process start, or dependency on the clone module. */
public final class PowerEntry implements IXposedHookLoadPackage {
    @Override public void handleLoadPackage(XC_LoadPackage.LoadPackageParam p) {
        if (Process.myUid() != 1000 || !p.isFirstApplication || !OplusRealtimePolicy.isAuditedBuild()) return;
        if ("android".equals(p.packageName) && "android".equals(p.processName)) {
            OplusRealtimePolicy.install(p.classLoader);
        } else if (BuildConfig.DEEP_SLEEP_ENABLED && p.appInfo != null && p.appInfo.uid == 1000
                && RealtimePolicyQuery.BATTERY.equals(p.packageName)
                && RealtimePolicyQuery.BATTERY.equals(p.processName)
                && RealtimePolicyQuery.BATTERY.equals(p.appInfo.packageName)) {
            OplusDeepSleepPolicy.install(p.classLoader);
        }
    }
}
