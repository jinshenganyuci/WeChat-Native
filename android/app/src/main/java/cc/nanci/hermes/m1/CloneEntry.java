package cc.nanci.hermes.m1;

import android.app.Application;
import android.content.Context;
import android.os.Process;
import android.util.Log;

import java.util.concurrent.atomic.AtomicBoolean;

import de.robv.android.xposed.IXposedHookLoadPackage;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedHelpers;
import de.robv.android.xposed.callbacks.XC_LoadPackage;

/** Admission is evaluated before registering any hook. A locally provisioned M2 pairing is required for delivery. */
public final class CloneEntry implements IXposedHookLoadPackage {
    private static final AtomicBoolean ONCE = new AtomicBoolean();

    @Override public void handleLoadPackage(XC_LoadPackage.LoadPackageParam p) {
        if (p.appInfo == null || !ClonePolicy.acceptsHost(Process.myUid(), p.packageName,
                p.processName, p.appInfo.uid) || !p.isFirstApplication) return;
        try {
            XposedHelpers.findAndHookMethod(Application.class, "attach", Context.class,
                    new XC_MethodHook() {
                        @Override protected void afterHookedMethod(MethodHookParam call) {
                            if (call.hasThrowable() || !ONCE.compareAndSet(false, true)) return;
                            Context context = (Context) call.args[0];
                            if (!ClonePolicy.PACKAGE.equals(context.getPackageName())) return;
                            Thread worker = new Thread(() -> CloneProbe.inspect(context), "HermesClone");
                            worker.setDaemon(true);
                            worker.start();
                        }
                    });
        } catch (RuntimeException | LinkageError error) {
            Log.w("HermesM1", "attach_unavailable");
        }
    }
}
