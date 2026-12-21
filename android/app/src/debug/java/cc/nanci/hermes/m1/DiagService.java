package cc.nanci.hermes.m1;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.SystemClock;
import android.util.Log;

/** Debug-only, explicitly started short foreground test. No caller-controlled arguments. */
public final class DiagService extends Service {
    static final String TAG = "HermesDiag";
    private static final String CHANNEL = "m1_diagnostics";
    private static final long LIMIT_MS = 120_000L;
    volatile boolean stopping;
    volatile java.lang.Process child;
    private boolean started;

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (started) return START_NOT_STICKY;
        if (Build.VERSION.SDK_INT != 36 || android.os.Process.myUid() != 99910048
                || intent == null || !new ComponentName(this, DiagService.class).equals(intent.getComponent())) {
            stopSelf();
            return START_NOT_STICKY;
        }
        started = true;
        long begin = SystemClock.elapsedRealtime();
        NotificationManager manager = getSystemService(NotificationManager.class);
        NotificationChannel channel = new NotificationChannel(CHANNEL, "手机 M1 诊断",
                NotificationManager.IMPORTANCE_LOW);
        channel.setSound(null, null);
        channel.enableVibration(false);
        channel.enableLights(false);
        channel.setShowBadge(false);
        manager.createNotificationChannel(channel);
        Notification notice = new Notification.Builder(this, CHANNEL)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("手机 M1 诊断运行中")
                .setContentText("仅测试本机连接，最多运行 120 秒")
                .setOngoing(true).setOnlyAlertOnce(true)
                .setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
                .build();
        startForeground(1101, notice, ServiceInfo.FOREGROUND_SERVICE_TYPE_SHORT_SERVICE);
        Log.i(TAG, "started notifications=" + manager.areNotificationsEnabled());
        new Thread(() -> runSession(begin), "M1-Diag").start();
        return START_NOT_STICKY;
    }

    private void runSession(long begin) {
        String result;
        try {
            result = SandboxProbe.runProbe(this, begin + LIMIT_MS, this);
        } catch (Exception failure) {
            result = "failed_" + failure.getClass().getSimpleName();
        }
        Log.i(TAG, "status=" + result + " usetime_ms=" + (SystemClock.elapsedRealtime() - begin));
        getMainExecutor().execute(() -> {
            if (!stopping) stopSelf();
        });
    }

    private void requestStop() {
        stopping = true;
        java.lang.Process current = child;
        if (current != null && current.isAlive()) current.destroy();
    }

    @Override public void onTimeout(int startId) {
        requestStop();
        stopSelf();
    }

    @Override public void onTimeout(int startId, int type) {
        onTimeout(startId);
    }

    @Override public void onDestroy() {
        requestStop();
        stopForeground(STOP_FOREGROUND_REMOVE);
        super.onDestroy();
    }
}
