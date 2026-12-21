import android.content.Context;
import android.graphics.PixelFormat;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.Image;
import android.media.ImageReader;
import android.os.Handler;
import android.os.Looper;
import android.os.Process;
import android.view.Display;

/** Lab-only Android 16 check. Private test window. Never mirrors or targets the default display. */
public final class PanelCheck {
    private static final String NAME = "HermesM1PanelCheck";
    private static int frameCount;

    public static void main(String[] args) throws Exception {
        if (Process.myUid() != 2000 || args.length != 0) throw new SecurityException();
        Looper.prepareMainLooper();
        Class<?> thread = Class.forName("android.app.ActivityThread");
        Object host = thread.getMethod("systemMain").invoke(null);
        Context context = (Context) thread.getMethod("getSystemContext").invoke(host);
        Context shell = context.createPackageContext("com.android.shell", 0);
        DisplayManager dm = shell.getSystemService(DisplayManager.class);
        if (!dark(dm)) throw new IllegalStateException("primary must be off");

        Handler handler = new Handler(Looper.getMainLooper());
        try (ImageReader sink = ImageReader.newInstance(480, 640, PixelFormat.RGBA_8888, 3)) {
            sink.setOnImageAvailableListener(reader -> {
                try (Image frame = reader.acquireLatestImage()) {
                    if (frame != null) frameCount++;
                }
            }, handler);
            int flags = DisplayManager.VIRTUAL_DISPLAY_FLAG_OWN_CONTENT_ONLY;
            for (String field : new String[]{"SUPPORTS_TOUCH", "DESTROY_CONTENT_ON_REMOVAL",
                    "CAN_SHOW_WITH_INSECURE_KEYGUARD",
                    "TRUSTED", "OWN_DISPLAY_GROUP", "TOUCH_FEEDBACK_DISABLED",
                    "OWN_FOCUS", "STEAL_TOP_FOCUS_DISABLED"}) {
                flags |= DisplayManager.class.getField("VIRTUAL_DISPLAY_FLAG_" + field).getInt(null);
            }
            VirtualDisplay vd = dm.createVirtualDisplay(NAME, 480, 640, 160, sink.getSurface(), flags);
            if (vd == null) throw new IllegalStateException("no virtual display");
            try {
                Display display = vd.getDisplay();
                int id = display.getDisplayId();
                if (id <= 0 || !NAME.equals(display.getName()) || !dark(dm)) throw new SecurityException();
                handler.postDelayed(() -> {
                    if (!dark(dm) || display.getState() != Display.STATE_ON) System.exit(3);
                    System.out.println("READY id=" + id + " primaryOff=true");
                }, 450);
                handler.postDelayed(() -> {
                    System.out.println("END primaryOff=" + dark(dm) + " frames=" + frameCount);
                    vd.release();
                    System.exit(0);
                }, 7500);
                Looper.loop();
            } finally {
                vd.release();
            }
        }
    }

    private static boolean dark(DisplayManager dm) {
        return dm.getDisplay(Display.DEFAULT_DISPLAY).getState() == Display.STATE_OFF;
    }
}
