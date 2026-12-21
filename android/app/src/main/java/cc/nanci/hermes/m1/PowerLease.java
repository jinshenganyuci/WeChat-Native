package cc.nanci.hermes.m1;

import android.app.Application;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.os.Build;
import android.os.Process;
import android.util.Log;

/** Process-scoped private marker. Call only while this clone has an authenticated channel. */
final class PowerLease {
    private static final String ACTION = "cc.nanci.hermes.power.CLONE_LEASE_V2";
    private static Context owner;
    private static BroadcastReceiver marker;
    private static volatile boolean acknowledged;

    private PowerLease() {}

    static synchronized void update(Context context, boolean enabled) {
        if (!enabled) {
            release();
            return;
        }
        if (acknowledged || marker != null || context == null || Build.VERSION.SDK_INT != 36) return;
        try {
            if (!ClonePolicy.acceptsHost(Process.myUid(), context.getPackageName(),
                    Application.getProcessName(), context.getApplicationInfo().uid)) return;
            Context application = context.getApplicationContext();
            owner = application == null ? context : application;
            marker = new BroadcastReceiver() {
                @Override public void onReceive(Context ignored, Intent intent) {}
            };
            Intent ack = owner.registerReceiver(marker, new IntentFilter(ACTION),
                    Context.RECEIVER_NOT_EXPORTED);
            acknowledged = ack != null && ACTION.equals(ack.getAction())
                    && ack.getIntExtra("registered_uid", -1) == Process.myUid();
        } catch (RuntimeException | LinkageError unavailable) {
            acknowledged = false;
        }
        if (!acknowledged) release();
        Log.i("HermesM2Power", acknowledged ? "lease_registered" : "lease_unconfirmed");
    }

    private static void release() {
        acknowledged = false;
        if (marker != null) {
            try {
                owner.unregisterReceiver(marker);
            } catch (IllegalArgumentException alreadyAbsent) {
                // Registration failed before assignment in AMS.
            } catch (RuntimeException | LinkageError unavailable) {
                Log.w("HermesM2Power", "unregister_pending");
                return; // Retain the same receiver for a retry on the next disable.
            }
        }
        marker = null;
        owner = null;
    }

    /** Snapshot of the registration ACK only, not current thermal state or network health. */
    static boolean confirmed() { return acknowledged; }
}
