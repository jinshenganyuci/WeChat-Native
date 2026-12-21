package cc.nanci.hermes.m1;

import android.app.Activity;
import android.content.ClipData;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Bundle;
import android.os.Process;
import android.util.Log;
import java.security.MessageDigest;

/** Opens the native share UI for a built-in fixture. Never selects a recipient or confirms a send. */
public final class FixtureSender extends Activity {
    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        try {
            if (state != null || Process.myUid() != 99910048 || !Process.is64Bit()) return;
            String type = getIntent().getStringExtra("fixture");
            if (!"gif".equals(type) && !"file".equals(type)) return;
            PackageInfo pkg = getPackageManager().getPackageInfo(ClonePolicy.PACKAGE,
                    PackageManager.GET_SIGNING_CERTIFICATES);
            if (pkg.applicationInfo == null || pkg.applicationInfo.uid != 99910355
                    || pkg.signingInfo == null || pkg.signingInfo.getApkContentsSigners().length != 1) return;
            StringBuilder cert = new StringBuilder();
            for (byte b : MessageDigest.getInstance("SHA-256").digest(
                    pkg.signingInfo.getApkContentsSigners()[0].toByteArray())) {
                cert.append(Integer.toHexString((b & 255) | 256).substring(1));
            }
            if (!ClonePolicy.acceptsBuild(pkg.versionName, pkg.getLongVersionCode(), cert.toString(), true)) return;
            boolean gif = "gif".equals(type);
            Uri uri = Uri.parse("content://cc.nanci.hermes.m1.fixture/v1/"
                    + (gif ? "OrbitM1.gif" : "M1-check-3240.bin"));
            Intent share = new Intent(Intent.ACTION_SEND);
            share.setComponent(new ComponentName(ClonePolicy.PACKAGE, "com.tencent.mm.ui.tools.ShareImgUI"));
            share.setType(gif ? "image/gif" : "application/octet-stream");
            share.setClipData(ClipData.newRawUri("M1", uri));
            share.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            share.putExtra(Intent.EXTRA_STREAM, uri);
            startActivity(share);
            Log.i("HermesFixture", "opened_" + type);
        } catch (Exception e) {
            Log.w("HermesFixture", "unavailable_" + e.getClass().getSimpleName());
        } finally {
            finish();
        }
    }
}
