package cc.nanci.hermes.m1;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.os.Process;
import android.system.Os;
import android.system.OsConstants;
import android.system.StructStat;
import android.util.Log;

import java.io.File;
import java.io.FileDescriptor;
import java.io.IOException;
import java.security.MessageDigest;
import java.util.Arrays;
import cc.nanci.hermes.m1.adapter.Profile3240;

/** Single diagnostic exchange. Keys are explicitly provisioned in the clone only. */
final class CloneProbe {
    private static final String TAG = "HermesM1";
    private CloneProbe() {}

    static void inspect(Context context) {
        byte[] key = new byte[32];
        String stage = "host";
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_BACKGROUND);
            PackageInfo info = context.getPackageManager().getPackageInfo(
                    ClonePolicy.PACKAGE, PackageManager.GET_SIGNING_CERTIFICATES);
            if (info.signingInfo == null || info.applicationInfo == null ||
                    info.applicationInfo.uid != Process.myUid()) return;
            Signature[] certs = info.signingInfo.getApkContentsSigners();
            if (certs == null || certs.length != 1) return;
            String cert = hex(MessageDigest.getInstance("SHA-256").digest(certs[0].toByteArray()));
            if (!ClonePolicy.acceptsBuild(info.versionName, info.getLongVersionCode(), cert,
                    Process.is64Bit())) {
                Log.w(TAG, "unknown_build");
                return;
            }
            File m2=new File(context.getApplicationInfo().dataDir,"no_backup/hermes-m2-3240.pair");
            if (m2.exists()) {
                byte[] pair=new byte[64];
                stage="m2";
                try {
                    readKey(m2,pair);
                    CloneWorker worker=new CloneWorker(context,m2,pair);
                    Arrays.fill(pair,(byte)0);
                    worker.run();
                } finally {Arrays.fill(pair,(byte)0);}
                return;
            }
            // The whole APK is pinned offline by the provisioning gate. Never hash 283 MiB in WeChat.
            File file = new File(context.getApplicationInfo().dataDir, "no_backup/hermes-m1-3240.key");
            if (!file.exists()) {
                Log.i(TAG, "clone_3240_unpaired");
                return;
            }
            stage = "pair";
            readKey(file, key);
            stage = "ipc";
            if ("PAIR_ACK".equals(ProbeClient.exchangePaired(key))) {
                Log.i(TAG, "clone_3240_authenticated");
                stage = "declarations";
                Log.i(TAG, Profile3240.inspect(context.getClassLoader()));
            }
        } catch (Exception | LinkageError unavailable) {
            Log.w(TAG, "clone_probe_unavailable stage=" + stage + " type="
                    + unavailable.getClass().getSimpleName());
        } finally {
            Arrays.fill(key, (byte) 0);
        }
    }

    private static void readKey(File file, byte[] data) throws Exception {
        FileDescriptor fd = Os.open(file.getAbsolutePath(), OsConstants.O_RDONLY |
                OsConstants.O_NOFOLLOW | OsConstants.O_CLOEXEC | OsConstants.O_NONBLOCK, 0);
        try {
            StructStat s = Os.fstat(fd);
            if (!OsConstants.S_ISREG(s.st_mode) || (s.st_mode & 07777) != 0600 ||
                    s.st_uid != Process.myUid() || s.st_size != data.length || s.st_nlink != 1) {
                throw new IOException("key metadata");
            }
            int off = 0;
            while (off < data.length) {
                int n = Os.read(fd, data, off, data.length - off);
                if (n <= 0) throw new IOException("key truncated");
                off += n;
            }
        } finally {
            Os.close(fd);
        }
    }

    static String hex(byte[] bytes) {
        StringBuilder value = new StringBuilder();
        for (byte b : bytes) value.append(Integer.toHexString((b & 255) | 256).substring(1));
        return value.toString();
    }
}
