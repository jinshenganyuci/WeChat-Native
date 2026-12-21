package cc.nanci.hermes.m1;

import android.app.Activity;
import android.hardware.display.DisplayManager;
import android.os.Bundle;
import android.os.Process;
import android.util.Log;
import android.view.Display;
import android.view.View;

/** Debug-only physical-panel-off touch check. Shows nothing on display 0. */
public final class PanelFixture extends Activity {
    private static final String TAG = "HermesPanel";

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        if (!isolated()) {
            finishAndRemoveTask();
            return;
        }
        // Only the synthetic swatch on our own private display can be shown while locked.
        setTurnScreenOn(false);
        setShowWhenLocked(true);
        View button = new View(this);
        button.setBackgroundColor(0xff006688);
        button.setHapticFeedbackEnabled(false);
        button.setSoundEffectsEnabled(false);
        button.setOnClickListener(view -> {
            if (isolated()) {
                button.setBackgroundColor(0xff008833);
                Log.i(TAG, "click id=" + view.getDisplay().getDisplayId() + " primaryOff=true");
            }
            button.postDelayed(this::finishAndRemoveTask, 300);
        });
        setContentView(button);
        button.postDelayed(this::finishAndRemoveTask, 6000);
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused && isolated()) Log.i(TAG, "ready id=" + getDisplay().getDisplayId() + " primaryOff=true");
    }

    private boolean isolated() {
        if (Process.myUid() != 99910048 || android.os.Build.VERSION.SDK_INT < 35) return false;
        Display d = getDisplay();
        return d != null && d.getDisplayId() > 0 && d.getDisplayId() == getIntent().getIntExtra("display", -1)
                && "HermesM1PanelCheck".equals(d.getName())
                && getSystemService(DisplayManager.class).getDisplay(Display.DEFAULT_DISPLAY)
                .getState() == Display.STATE_OFF;
    }
}
