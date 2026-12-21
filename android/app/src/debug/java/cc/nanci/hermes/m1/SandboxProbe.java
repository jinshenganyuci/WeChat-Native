package cc.nanci.hermes.m1;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Context;
import android.os.Build;
import android.os.Bundle;
import android.os.Process;
import android.os.SystemClock;
import android.system.Os;
import android.system.OsConstants;
import android.system.StructStat;
import android.util.Log;

import java.io.File;
import java.util.concurrent.TimeUnit;

/** Debug-only, fixed-duration probe under the installed app's sandbox identity. */
public final class SandboxProbe extends Instrumentation {
    private static final String TAG = "HermesSandbox";
    private static final int UID = 99910048;
    private static final long LIMIT_MS = 80_000L;

    @Override public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        start();
    }

    @Override public void onStart() {
        long started = SystemClock.elapsedRealtime();
        Bundle result = new Bundle();
        String status;
        try {
            status = runProbe(getTargetContext(), started + LIMIT_MS, null);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            status = "interrupted";
        } catch (Exception failure) {
            status = "failed_" + failure.getClass().getSimpleName();
        }
        long elapsed = SystemClock.elapsedRealtime() - started;
        result.putString("status", status);
        result.putLong("usetime_ms", elapsed);
        Log.i(TAG, "status=" + status + " usetime_ms=" + elapsed);
        finish("stopped".equals(status) || "deadline".equals(status)
                ? Activity.RESULT_OK : Activity.RESULT_CANCELED, result);
    }

    // A foreground run is paired. Instrumentation keeps its original Unix probe and stop file.
    static String runProbe(Context context, long deadline, DiagService foreground) throws Exception {
        if (Process.myUid() != UID || Os.getuid() != UID || Os.geteuid() != UID
                || !"cc.nanci.hermes.m1".equals(context.getPackageName())
                || !Process.is64Bit() || Build.SUPPORTED_ABIS.length == 0
                || !"arm64-v8a".equals(Build.SUPPORTED_ABIS[0])) return "denied";

        File dir = new File(context.getDataDir(), "m1diag");
        StructStat base = Os.lstat(dir.getPath());
        if (!OsConstants.S_ISDIR(base.st_mode) || base.st_uid != UID
                || (base.st_mode & 0022) != 0) return "invalid_directory";
        File key = new File(dir, "pair.key");
        StructStat pair = Os.lstat(key.getPath());
        if (!privateFile(pair) || pair.st_size != 32) return "invalid_pair";
        File stop = new File(dir, "stop.sandbox");
        if (foreground == null && stop.exists()) return "stop_present";
        File executable = new File(context.getApplicationInfo().nativeLibraryDir, "libmobileprobe.so");
        if (!executable.isFile() || !executable.canExecute()) return "missing_probe";
        File log = new File(dir, foreground == null ? "sandbox.log" : "fgs.log");
        if (!log.exists()) {
            Os.close(Os.open(log.getPath(), OsConstants.O_CREAT | OsConstants.O_EXCL
                    | OsConstants.O_WRONLY | OsConstants.O_NOFOLLOW, 0600));
        }
        if (!privateFile(Os.lstat(log.getPath()))) return "invalid_log";
        ProcessBuilder command = new ProcessBuilder(executable.getPath(), "supervisor",
                "--key", key.getPath()).directory(dir).redirectErrorStream(true).redirectOutput(log);
        if (foreground != null) command.command().add("--paired");
        command.environment().clear();
        if (foreground != null && foreground.stopping) return "stopped";
        java.lang.Process child = command.start();
        try {
            if (foreground != null) foreground.child = child;
            Log.i(foreground == null ? TAG : DiagService.TAG, "supervisor launched uid=" + UID);
            while (foreground == null ? !stop.exists() : !foreground.stopping) {
                long left = deadline - SystemClock.elapsedRealtime();
                if (left <= 0) break;
                if (child.waitFor(Math.min(left, 200L), TimeUnit.MILLISECONDS)) {
                    if (foreground != null && foreground.stopping) break;
                    return "early_exit_" + child.exitValue();
                }
            }
        } finally {
            if (child.isAlive()) child.destroy();
            child.waitFor();
            if (foreground != null) foreground.child = null;
        }
        if (child.exitValue() != 0) return "exit_" + child.exitValue();
        boolean stopped = foreground == null ? stop.exists() : foreground.stopping;
        return stopped ? "stopped" : "deadline";
    }

    private static boolean privateFile(StructStat info) {
        return OsConstants.S_ISREG(info.st_mode) && info.st_uid == UID
                && info.st_nlink == 1 && (info.st_mode & 07777) == 0600;
    }
}
