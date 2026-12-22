package cc.nanci.hermes.m1.pairing;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipDescription;
import android.content.ClipboardManager;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.graphics.drawable.StateListDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PersistableBundle;
import android.os.SystemClock;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.io.IOException;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import cc.nanci.hermes.m1.BuildConfig;
import cc.nanci.hermes.m1.R;

/** Launcher-only UI. It does not accept extras, open a web page or contact the network. */
public final class PairingActivity extends Activity {
    private static final int PAPER = 0xfff3f6f5, CARD = 0xffffffff, INK = 0xff172923;
    private static final int SUBTLE = 0xff4d625b, GREEN = 0xff096c56, PALE = 0xffe7f3ed;
    private static final int STROKE = 0xffd9e4df, CAUTION = 0xff8e392c;
    private static final long POLL_MS = 6000;
    private static final String CLIP_EXPIRY = "cc.nanci.hermes.m1.HERMES_TOKEN_EXPIRY";
    private static final String CLIP_LABEL = "WeChat Native Token";
    private static final String WECHAT = BuildConfig.PAIRING_ANDROID_USER == 999 ? "微信分身" : "微信";
    private static final String PAUSED_PREFIX = "已暂停 ";
    private static final String PAUSED_SEPARATOR = " 已暂停 ";

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final PairingClient client = new PairingClient();
    private boolean inForeground;
    private int lifecycle;
    private boolean requestRunning;
    private PairingClient.Reply response;
    private String token;
    private long tokenExpires;

    private TextView badge, address, summary, feedback, tokenText, countdown;
    private TextView externalStatus;
    private Button copyAddress, issue, revoke, refresh, copyToken;
    private Button externalToggle;
    private LinearLayout tokenCard, externalCard;
    private AlertDialog externalDialog;

    private final Runnable poll = () -> send(PairingWire.Command.STATUS, false);
    private final Runnable tick = new Runnable() {
        @Override public void run() {
            redrawToken();
            if (inForeground && token != null) ui.postDelayed(this, 1000);
        }
    };

    @Override protected void onCreate(Bundle ignored) {
        // Never restore saved view/selection state containing a pairing code.
        super.onCreate(null);
        Window window = getWindow();
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        window.setStatusBarColor(Color.TRANSPARENT);
        window.setNavigationBarColor(Color.TRANSPARENT);
        window.setNavigationBarContrastEnforced(false);
        if (Build.VERSION.SDK_INT >= 30) {
            window.setDecorFitsSystemWindows(false);
            android.view.WindowInsetsController bars = window.getDecorView().getWindowInsetsController();
            int appearance = android.view.WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                    | android.view.WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
            if (bars != null) bars.setSystemBarsAppearance(appearance, appearance);
        } else {
            window.getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);
        }
        createScreen();
    }

    @Override protected void onStart() {
        super.onStart();
        inForeground = true;
        if (PairingClient.allowedUser()) {
            clearTokenClipboard(false);
            setFeedback("", false);
            send(PairingWire.Command.STATUS, true);
        } else {
            badge.setText("此用户不可用");
            summary.setText(BuildConfig.PAIRING_PANEL_USER == 0
                    ? "请从手机主桌面打开 Hermes 配对。" : "请在分身空间打开此版本的面板。");
            switchControls();
        }
    }

    @Override protected void onStop() {
        inForeground = false;
        lifecycle++;
        requestRunning = false;
        ui.removeCallbacks(poll);
        if (externalDialog != null) externalDialog.dismiss();
        clearToken(false);
        super.onStop();
    }

    @Override protected void onDestroy() {
        worker.shutdownNow();
        super.onDestroy();
    }

    private void send(PairingWire.Command command, boolean manual) {
        send(command, manual, "");
    }

    private void send(PairingWire.Command command, boolean manual, String expected) {
        if (!inForeground || !PairingClient.allowedUser()) return;
        ui.removeCallbacks(poll);
        if (requestRunning) return;
        requestRunning = true;
        if (command == PairingWire.Command.ISSUE) clearToken(true);
        if (manual) setFeedback(command == PairingWire.Command.STATUS ? "正在检查连接…"
                : command == PairingWire.Command.ISSUE ? "正在生成 Token…"
                : command == PairingWire.Command.REVOKE ? "正在解除所有配对…" : "正在更新主动外发授权…", false);
        switchControls();
        final int owner = lifecycle;
        final long started = SystemClock.elapsedRealtime();
        worker.execute(() -> {
            PairingClient.Reply value = null;
            try {
                value = client.request(command, expected);
            } catch (IOException | RuntimeException ignored) {
                // Never print a connect/JSON error or any part of a reply.
            }
            PairingClient.Reply delivered = value;
            ui.post(() -> onReply(command, manual, owner, started, delivered));
        });
    }

    private void onReply(PairingWire.Command command, boolean manual, int owner,
                         long started, PairingClient.Reply value) {
        if (!inForeground || owner != lifecycle) return;
        requestRunning = false;
        boolean first = response == null;
        if (value == null) {
            if (command == PairingWire.Command.STATUS) {
                response = null;
                clearToken(true);
                setFeedback("手机服务未响应。请确认服务已启动，然后重试。", true);
            } else {
                setFeedback(command == PairingWire.Command.ISSUE
                        ? "暂时无法生成。请确认" + WECHAT + "已启动且手机已连接局域网。"
                        : command == PairingWire.Command.REVOKE ? "暂时无法确认是否已解除所有配对。请刷新状态后重试。"
                        : "暂时无法确认授权是否已更新。请刷新状态后重试。", true);
            }
        } else {
            PairingClient.Reply previous = response;
            response = value.withoutToken();
            if (previous != null && (previous.paired != value.paired || !previous.address.equals(value.address))) {
                clearToken(true);
            }
            if (command == PairingWire.Command.ISSUE) {
                token = value.token;
                tokenExpires = started + value.ttl * 1000L;
                tick.run();
                if (allPaused(value)) {
                    setFeedback("已暂停的配对会保留。同一个微信最多绑定两套 Hermes。", false);
                } else if (hasPausedCompanion(value)) {
                    setFeedback("同一个微信最多绑定两套 Hermes。要添加新的，请先在不再使用的 Hermes 上解除配对。", false);
                } else if (value.paired) {
                    setFeedback("新配对会替换当前 Hermes。要保留当前配对，请先在原 Hermes 暂停。", false);
                } else {
                    setFeedback("", false);
                }
            } else if (command == PairingWire.Command.REVOKE) {
                clearToken(true);
                setFeedback("已解除所有 Hermes 配对。", false);
            } else if (command == PairingWire.Command.EXTERNAL_ON) {
                setFeedback("已开启主动外发授权。", false);
            } else if (command == PairingWire.Command.EXTERNAL_OFF) {
                setFeedback(value.legacy ? "已关闭面板授权。旧版独立授权仍启用。" : "已关闭主动外发授权。", false);
            } else if (manual || first) {
                setFeedback(value.address.isEmpty() ? "连接同一局域网后，这里会显示手机地址。" : "", false);
            }
        }
        drawStatus();
        if (externalDialog == null) ui.postDelayed(poll, POLL_MS);
    }

    private void drawStatus() {
        if (response == null) {
            badge.setText("服务离线");
            badge.setTextColor(SUBTLE);
            badge.setBackground(shape(STROKE, 20, 0));
            address.setText("暂不可用");
            summary.setText("暂时无法读取当前绑定。");
        } else {
            boolean paired = response.paired;
            boolean connected = response.connected;
            badge.setText(connected ? "已连接" : allPaused(response) ? "全部已暂停"
                    : paired ? "已配对 · 等待连接" : "未连接");
            badge.setTextColor(connected ? GREEN : SUBTLE);
            badge.setBackground(shape(connected ? PALE : STROKE, 20, 0));
            address.setText(response.address.isEmpty() ? "尚未取得地址" : response.address);
            summary.setText(bindingSummary(response));
        }
        issue.setText(token != null ? "重新生成 Token"
                : response != null && response.paired ? "生成新配对 Token" : "生成配对 Token");
        revoke.setVisibility(response != null && response.paired ? View.VISIBLE : View.GONE);
        drawExternal();
        switchControls();
    }

    private void drawExternal() {
        PairingWire.External external = response == null ? PairingWire.External.UNSUPPORTED : response.external;
        externalCard.setVisibility(external == PairingWire.External.UNSUPPORTED ? View.GONE : View.VISIBLE);
        String detail;
        switch (external) {
            case ON: detail = "已开启 · 适用于当前 Hermes 配对。"; break;
            case OFF: detail = "已关闭 · 可在本机开启。"; break;
            case INACTIVE: detail = "面板授权当前无效。可移除原授权。"; break;
            case BLOCKED: detail = "无法读取面板授权。为安全起见，面板不会更改现有配置。"; break;
            default: detail = "需要当前 Hermes 配对、管理员授权和投递密钥。";
        }
        if (response != null && response.legacy) detail += "\n旧版独立授权仍启用，不受此开关影响。";
        externalStatus.setText(detail);
        externalToggle.setVisibility(canChangeExternal(external) ? View.VISIBLE : View.GONE);
        externalToggle.setText(external == PairingWire.External.OFF ? "开启主动外发"
                : external == PairingWire.External.INACTIVE ? "移除原授权" : "关闭主动外发");
    }

    private static boolean canChangeExternal(PairingWire.External value) {
        return value == PairingWire.External.ON || value == PairingWire.External.OFF
                || value == PairingWire.External.INACTIVE;
    }

    // The daemon encodes paused bindings in the existing label to preserve
    // compatibility with the original local IPC fields.
    private static boolean allPaused(PairingClient.Reply value) {
        return value.paired && !value.connected && value.label.startsWith(PAUSED_PREFIX);
    }

    private static boolean hasPausedCompanion(PairingClient.Reply value) {
        return value.paired && value.label.indexOf(PAUSED_SEPARATOR) > 0;
    }

    private static String bindingSummary(PairingClient.Reply value) {
        if (!value.paired) return "暂无 Hermes 绑定";
        if (allPaused(value)) return value.label;
        if (hasPausedCompanion(value)) {
            int paused = value.label.indexOf(PAUSED_SEPARATOR);
            return "已绑定 " + value.label.substring(0, paused) + "\n"
                    + PAUSED_PREFIX + value.label.substring(paused + PAUSED_SEPARATOR.length());
        }
        return "已绑定 " + value.label;
    }

    private void switchControls() {
        boolean ready = response != null && !response.address.isEmpty();
        copyAddress.setEnabled(ready);
        issue.setEnabled(ready && !requestRunning);
        revoke.setEnabled(response != null && response.paired && !requestRunning);
        refresh.setEnabled(PairingClient.allowedUser() && !requestRunning);
        externalToggle.setEnabled(response != null && canChangeExternal(response.external) && !requestRunning);
    }

    private void clearToken(boolean removeCopiedToken) {
        ui.removeCallbacks(tick);
        if (removeCopiedToken) clearTokenClipboard(true);
        token = null;
        tokenExpires = 0;
        tokenText.setText("");
        countdown.setText("");
        tokenCard.setVisibility(View.GONE);
    }

    private void redrawToken() {
        if (token == null) return;
        long left = tokenExpires - SystemClock.elapsedRealtime();
        if (left <= 0) {
            clearToken(true);
            setFeedback("Token 已过期，可重新生成。", false);
            drawStatus();
            return;
        }
        long seconds = (left + 999) / 1000;
        countdown.setText(String.format(Locale.ROOT, "剩余 %d:%02d · 仅可使用一次", seconds / 60, seconds % 60));
        if (tokenCard.getVisibility() != View.VISIBLE) {
            tokenText.setText(token);
            tokenCard.setVisibility(View.VISIBLE);
        }
    }

    private void setFeedback(String value, boolean error) {
        feedback.setText(value);
        feedback.setTextColor(error ? CAUTION : SUBTLE);
        feedback.setVisibility(value.isEmpty() ? View.GONE : View.VISIBLE);
    }

    private void copyAddress() {
        if (response != null && !response.address.isEmpty()) {
            copyText("手机地址", response.address, false);
        }
    }

    private void copyToken() {
        if (token != null && tokenExpires > SystemClock.elapsedRealtime()) copyText(CLIP_LABEL, token, true);
        else redrawToken();
    }

    private void copyText(String label, String value, boolean secret) {
        ClipboardManager clipboard = getSystemService(ClipboardManager.class);
        if (clipboard == null) return;
        ClipData clip = ClipData.newPlainText(label, value);
        if (secret) {
            PersistableBundle extras = new PersistableBundle();
            // Native sensitive bit hides token preview in the system clipboard overlay.
            extras.putBoolean("android.content.extra.IS_SENSITIVE", true);
            extras.putLong(CLIP_EXPIRY, tokenExpires);
            clip.getDescription().setExtras(extras);
        }
        clipboard.setPrimaryClip(clip);
        if (Build.VERSION.SDK_INT < 33) {
            Toast.makeText(this, secret ? "已复制 Token" : "已复制手机地址", Toast.LENGTH_SHORT).show();
        }
    }

    private void clearTokenClipboard(boolean immediate) {
        ClipboardManager clipboard = getSystemService(ClipboardManager.class);
        if (clipboard == null) return;
        ClipDescription current = clipboard.getPrimaryClipDescription();
        if (current == null || !CLIP_LABEL.contentEquals(current.getLabel() == null ? "" : current.getLabel())) return;
        PersistableBundle extras = current.getExtras();
        long expiry = extras == null ? 0 : extras.getLong(CLIP_EXPIRY, 0);
        if (expiry > 0 && (expiry <= SystemClock.elapsedRealtime() || immediate)) clipboard.clearPrimaryClip();
    }

    private void confirmRevocation() {
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("解除所有 Hermes 配对？")
                .setMessage("这会解除这台手机上的所有 Hermes 配对，包括已暂停的配对。再次连接需要新的 Token。")
                .setNegativeButton("取消", null)
                .setPositiveButton("解除全部配对", (d, which) -> send(PairingWire.Command.REVOKE, true)).create();
        if (dialog.getWindow() != null) dialog.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        dialog.show();
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setFilterTouchesWhenObscured(true);
    }

    private void changeExternal() {
        if (!inForeground || requestRunning || response == null || !canChangeExternal(response.external)) return;
        if (response.external != PairingWire.External.OFF) {
            send(PairingWire.Command.EXTERNAL_OFF, true);
            return;
        }
        ui.removeCallbacks(poll);
        String shownMarker = response.marker;
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle("开启主动外发授权？")
                .setMessage("你可以在 Hermes 默认智能体、管理员微信私聊或群聊中，直接让助手给好友和群发送消息、文件和群内提醒。"
                        + "助手也能在原群回复你。"
                        + "你创建的定时任务也能根据执行结果选择收件人并自动发送。"
                        + "可以在此关闭外发授权，已经开始发送的消息可能仍会送达。")
                .setNegativeButton("取消", null)
                .setPositiveButton("授权当前配对", (d, which) -> send(PairingWire.Command.EXTERNAL_ON, true, shownMarker))
                .create();
        externalDialog = dialog;
        dialog.setOnDismissListener(d -> {
            externalDialog = null;
            if (inForeground && !requestRunning) ui.postDelayed(poll, POLL_MS);
        });
        if (dialog.getWindow() != null) dialog.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        dialog.show();
        Button approve = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        approve.setFilterTouchesWhenObscured(true);
        approve.setOnTouchListener((v, event) -> (event.getFlags() & MotionEvent.FLAG_WINDOW_IS_PARTIALLY_OBSCURED) != 0);
    }

    private void createScreen() {
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(PAPER);
        scroll.setOnApplyWindowInsetsListener((view, bars) -> {
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets inset = bars.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                view.setPadding(inset.left, inset.top, inset.right, inset.bottom);
            } else {
                view.setPadding(bars.getSystemWindowInsetLeft(), bars.getSystemWindowInsetTop(),
                        bars.getSystemWindowInsetRight(), bars.getSystemWindowInsetBottom());
            }
            return bars;
        });
        FrameLayout centered = new FrameLayout(this);
        scroll.addView(centered, new ScrollView.LayoutParams(-1, -2));
        // Width is capped at 540dp on tablets, and fits narrow/multi-window phones.
        LinearLayout content = new LinearLayout(this) {
            @Override protected void onMeasure(int widthSpec, int heightSpec) {
                super.onMeasure(View.MeasureSpec.makeMeasureSpec(
                        Math.min(View.MeasureSpec.getSize(widthSpec), dp(540)), View.MeasureSpec.EXACTLY), heightSpec);
            }
        };
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(20), dp(22), dp(20), dp(28));
        content.setSaveFromParentEnabled(false);
        centered.addView(content, new FrameLayout.LayoutParams(-1, -2, Gravity.TOP | Gravity.CENTER_HORIZONTAL));

        LinearLayout brand = new LinearLayout(this);
        brand.setGravity(Gravity.CENTER_VERTICAL);
        ImageView icon = new ImageView(this);
        icon.setImageResource(R.drawable.ic_hermes_pairing);
        icon.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        brand.addView(icon, new LinearLayout.LayoutParams(dp(38), dp(38)));
        TextView brandName = label("HERMES · 微信通道", 13, GREEN, true);
        brandName.setLetterSpacing(0.07f);
        LinearLayout.LayoutParams beside = new LinearLayout.LayoutParams(-2, -2);
        beside.setMarginStart(dp(11));
        brand.addView(brandName, beside);
        add(content, brand, 0);
        TextView title = label("连接微信", 31, INK, true);
        title.setAccessibilityHeading(true);
        add(content, title, 16);
        add(content, label("让同一局域网里的 Hermes 连接这台手机的" + WECHAT + "。", 15, SUBTLE, false), 6);

        LinearLayout info = card(CARD, STROKE);
        badge = label("正在检查连接", 13, SUBTLE, true);
        badge.setBackground(shape(STROKE, 20, 0));
        badge.setPadding(dp(12), dp(5), dp(12), dp(5));
        info.addView(badge, new LinearLayout.LayoutParams(-2, -2));
        summary = label("正在检查当前 Hermes 绑定。", 15, SUBTLE, false);
        add(info, summary, 9);
        View separator = new View(this);
        separator.setBackgroundColor(STROKE);
        LinearLayout.LayoutParams hairline = new LinearLayout.LayoutParams(-1, dp(1));
        hairline.topMargin = dp(15);
        info.addView(separator, hairline);
        add(info, label("手机地址", 14, SUBTLE, true), 15);
        address = label("正在读取…", 21, INK, true);
        address.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        add(info, address, 4);
        copyAddress = button("复制地址", false, v -> copyAddress());
        add(info, copyAddress, 10);
        add(content, info, 21);

        issue = button("生成配对 Token", true, v -> send(PairingWire.Command.ISSUE, true));
        add(content, issue, 14);
        tokenCard = card(PALE, 0);
        tokenCard.setVisibility(View.GONE);
        TextView codeLabel = label("一次性 Token", 16, INK, true);
        codeLabel.setAccessibilityHeading(true);
        add(tokenCard, codeLabel, 0);
        countdown = label("", 13, GREEN, true);
        add(tokenCard, countdown, 4);
        tokenText = label("", 15, INK, false);
        tokenText.setTypeface(Typeface.MONOSPACE);
        tokenText.setSaveEnabled(false);
        tokenText.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        add(tokenCard, tokenText, 10);
        copyToken = button("复制 Token", false, v -> copyToken());
        add(tokenCard, copyToken, 10);
        add(content, tokenCard, 11);

        feedback = label("", 14, SUBTLE, false);
        feedback.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        feedback.setVisibility(View.GONE);
        add(content, feedback, 10);
        add(content, label("在 Hermes 的连接页打开 WeChat Native，粘贴地址和 Token。Token 五分钟内有效，用一次即失效。", 14, SUBTLE, false), 16);

        refresh = button("刷新状态", false, v -> send(PairingWire.Command.STATUS, true));
        revoke = button("解除全部配对", false, v -> confirmRevocation());
        revoke.setTextColor(CAUTION);
        revoke.setVisibility(View.GONE);
        add(content, refresh, 15);
        add(content, revoke, 8);
        externalCard = card(CARD, STROKE);
        externalCard.setVisibility(View.GONE);
        TextView externalTitle = label("主动外发授权", 16, INK, true);
        externalTitle.setAccessibilityHeading(true);
        add(externalCard, externalTitle, 0);
        externalStatus = label("", 14, SUBTLE, false);
        externalStatus.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        add(externalCard, externalStatus, 6);
        externalToggle = button("开启主动外发", false, v -> changeExternal());
        add(externalCard, externalToggle, 10);
        add(content, externalCard, 15);
        switchControls();
        setContentView(scroll);
        scroll.requestApplyInsets();
    }

    private void add(LinearLayout parent, View view, int top) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(-1, -2);
        p.topMargin = dp(top);
        parent.addView(view, p);
    }

    private TextView label(String value, float size, int color, boolean bold) {
        TextView text = new TextView(this);
        text.setText(value);
        text.setTextSize(size);
        text.setTextColor(color);
        text.setGravity(Gravity.START);
        text.setLineSpacing(dp(3), 1);
        if (bold) text.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        return text;
    }

    private LinearLayout card(int color, int border) {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setPadding(dp(17), dp(16), dp(17), dp(16));
        card.setBackground(shape(color, 19, border));
        return card;
    }

    private GradientDrawable shape(int color, int radius, int border) {
        GradientDrawable d = new GradientDrawable();
        d.setColor(color);
        d.setCornerRadius(dp(radius));
        if (border != 0) d.setStroke(dp(1), border);
        return d;
    }

    private Button button(String name, boolean primary, View.OnClickListener action) {
        Button btn = new Button(this);
        btn.setText(name);
        btn.setTextSize(15);
        btn.setAllCaps(false);
        btn.setMinimumHeight(dp(49));
        btn.setMinHeight(dp(49));
        btn.setPadding(dp(11), dp(8), dp(11), dp(8));
        btn.setLetterSpacing(0);
        btn.setStateListAnimator(null);
        btn.setFilterTouchesWhenObscured(true);
        int[][] states = new int[][] { {-android.R.attr.state_enabled}, {} };
        btn.setTextColor(new ColorStateList(states, new int[] { SUBTLE, primary ? Color.WHITE : GREEN }));
        StateListDrawable background = new StateListDrawable();
        background.addState(states[0], shape(0xffe9efec, 12, 0));
        background.addState(states[1], new RippleDrawable(ColorStateList.valueOf(0x26096c56),
                shape(primary ? GREEN : CARD, 12, primary ? 0 : STROKE), shape(Color.WHITE, 12, 0)));
        btn.setBackground(background);
        btn.setOnClickListener(action);
        return btn;
    }

    private int dp(int n) {
        return Math.round(n * getResources().getDisplayMetrics().density);
    }
}
