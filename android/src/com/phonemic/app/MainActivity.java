package com.phonemic.app;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.HapticFeedbackConstants;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;

import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/** One screen: a big Mute button, the connection status and the switches. */
public class MainActivity extends Activity {
    private static final int GREY = 0xFF5B6472;
    private static final int GREEN = 0xFF22C55E;
    private static final int RED = 0xFFEF4444;
    private static final int AMBER = 0xFFF59E0B;
    private static final int BLUE = 0xFF3B82F6;
    private static final int BACKGROUND = 0xFF0E1116;
    private static final int TEXT = 0xFFE8ECF1;
    private static final int DIM = 0xFF8B95A3;

    private TextView chip;
    private MicView mic;
    private boolean talking;      // the mic button is held to talk over a pause
    private IconButton soundButton;
    private android.widget.FrameLayout micRow;
    private int micSize;          // the mic button's full size, px
    private boolean micShrunk;    // ...made smaller to fit the threshold slider
    private boolean micUpright;
    private TextView title;
    private TextView hint;
    private TextView link;
    private LinearLayout pairing;
    private LinearLayout options;
    private Switch aecSwitch;
    private Switch nsSwitch;
    private Switch gateSwitch;
    private Switch listenSwitch;
    private TextView listenLabel;
    private TextView listenHint;
    private TextView choose;
    private IconButton screenButton;
    private TextView address;
    private boolean permissionDenied;
    private int waitingForApps = -1;   // appsVersion when the list was asked for
    private long exitTapped;
    private boolean forGate;           // the program list was asked for the pause, not the headphones
    private TextView gateLabel;
    private TextView gateChoose;
    private Switch pttSwitch;
    private TextView pttAssign;
    private Switch thresholdSwitch;
    private ThresholdView thresholdView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(BACKGROUND);
        getWindow().setNavigationBarColor(BACKGROUND);
        // "Turn on its side" pressed earlier: keep it, whatever auto-rotate says.
        if (getPreferences(MODE_PRIVATE).getBoolean("landscape", false)) {
            setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE);
        } else if (getRequestedOrientation() != ActivityInfo.SCREEN_ORIENTATION_PORTRAIT) {
            setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
        }
        setContentView(buildLayout());
        // Volume buttons set the headphones' volume (media), not the ringer.
        setVolumeControlStream(android.media.AudioManager.STREAM_MUSIC);
        ensurePermissionsThenStart();
    }

    @Override
    protected void onResume() {
        super.onResume();
        MicService.listener = () -> runOnUiThread(this::render);
        MicService.levelListener = mic::postInvalidate;
        MicService.inputListener = thresholdView::postInvalidate;
        mic.setAnimating(true);
        render();
    }

    @Override
    protected void onPause() {
        MicService.listener = null;
        MicService.levelListener = null;
        MicService.inputListener = null;
        mic.setAnimating(false);
        super.onPause();
    }

    // ------------------------------------------------------------ permissions

    private void ensurePermissionsThenStart() {
        List<String> missing = new ArrayList<>();
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.RECORD_AUDIO);
        }
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (missing.isEmpty()) {
            startService();
        } else {
            requestPermissions(missing.toArray(new String[0]), 1);
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        // Notifications are optional; the microphone is not.
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            permissionDenied = false;
            startService();
        } else {
            permissionDenied = true;
        }
        render();
    }

    private void startService() {
        startForegroundService(new Intent(this, MicService.class));
        mic.postDelayed(this::render, 300);
    }

    // --------------------------------------------------------------------- UI

    /**
     * Portrait: everything in one column under the big button. Landscape
     * (the phone on its side): the controls on the left, the button on the
     * right, where the thumb is.
     */
    private View buildLayout() {
        boolean landscape = getResources().getConfiguration().orientation
                == android.content.res.Configuration.ORIENTATION_LANDSCAPE;
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setGravity(Gravity.CENTER_HORIZONTAL);
        root.setPadding(dp(landscape ? 12 : 16), dp(landscape ? 6 : 12), dp(landscape ? 12 : 16),
                dp(landscape ? 6 : 16));

        // Top corners: turn the screen, and stop and leave.
        android.widget.FrameLayout bar = new android.widget.FrameLayout(this);
        IconButton rotate = new IconButton(this, IconButton.ROTATE);
        rotate.setContentDescription(landscape ? "Вернуть вертикально" : "Повернуть экран набок");
        rotate.setOnClickListener(v -> {
            // Works with auto-rotate off too; remembered until pressed again.
            getPreferences(MODE_PRIVATE).edit().putBoolean("landscape", !landscape).apply();
            setRequestedOrientation(landscape ? ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
                    : ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE);
        });
        // One icon in each corner, so the bar is even on both sides.
        bar.addView(rotate, new android.widget.FrameLayout.LayoutParams(dp(44), dp(44),
                Gravity.START | Gravity.CENTER_VERTICAL));
        IconButton exit = new IconButton(this, IconButton.POWER);
        exit.setContentDescription("Остановить и выйти");
        exit.setOnClickListener(v -> {
            // A second tap within two seconds: an icon is easy to hit by chance.
            long now = System.currentTimeMillis();
            if (now - exitTapped < 2000) {
                startService(new Intent(this, MicService.class).setAction(MicService.ACTION_STOP));
                finish();
            } else {
                exitTapped = now;
                android.widget.Toast.makeText(this, "Нажмите ещё раз, чтобы остановить и выйти",
                        android.widget.Toast.LENGTH_SHORT).show();
            }
        });
        bar.addView(exit, new android.widget.FrameLayout.LayoutParams(dp(44), dp(44),
                Gravity.END | Gravity.CENTER_VERTICAL));

        chip = text(13, DIM, false);
        GradientDrawable chipShape = new GradientDrawable();
        chipShape.setCornerRadius(dp(100));
        chipShape.setColor(0x0DFFFFFF);
        chip.setBackground(chipShape);
        chip.setPadding(dp(14), dp(7), dp(14), dp(7));
        bar.addView(chip, new android.widget.FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.CENTER));
        root.addView(bar, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(48)));

        mic = new MicView(this);
        mic.setOnClickListener(v -> toggleMute());
        // During a pause the button is "hold to interrupt": the microphone is
        // open while the finger is down, whatever the program is saying.
        mic.setOnTouchListener((v, event) -> {
            int action = event.getActionMasked();
            MicService service = MicService.instance;
            if (action == android.view.MotionEvent.ACTION_DOWN && service != null
                    && service.connected && !service.muted && service.gate && service.gated) {
                talking = true;
                service.setTalk(true);
                render();
                return true;
            }
            if (talking && (action == android.view.MotionEvent.ACTION_UP
                    || action == android.view.MotionEvent.ACTION_CANCEL)) {
                talking = false;
                if (service != null) {
                    service.setTalk(false);
                }
                render();
                return true;
            }
            return talking;
        });
        // On its side the button shares the height with the texts around it.
        int size = landscape
                ? dp(Math.max(110, Math.min(240, getResources().getConfiguration().screenHeightDp - 170)))
                // Upright: as big as leaves room for every switch below it.
                : dp(Math.max(170, Math.min(330, getResources().getConfiguration().screenHeightDp - 580)));
        // An icon on each side of it, the same distance from the edges. On
        // the left: keep the screen on (lit while on).
        micRow = new android.widget.FrameLayout(this);
        micSize = size;
        micShrunk = false;
        micUpright = !landscape;
        micRow.addView(mic, new android.widget.FrameLayout.LayoutParams(size, size, Gravity.CENTER));
        screenButton = new IconButton(this, IconButton.SCREEN);
        screenButton.setContentDescription("Не выключать экран");
        screenButton.setOnClickListener(v -> setKeepScreenOn(!screenButton.active, true));
        android.widget.FrameLayout.LayoutParams screenParams = new android.widget.FrameLayout.LayoutParams(
                dp(48), dp(48), Gravity.START | Gravity.CENTER_VERTICAL);
        screenParams.leftMargin = dp(landscape ? 0 : 6);
        micRow.addView(screenButton, screenParams);
        // On the right, the "sound" icon: one tap silences the PC program (the
        // whole PC with none chosen) together with the microphone.
        soundButton = new IconButton(this, IconButton.SPEAKER);
        soundButton.setOnClickListener(v -> {
            MicService service = MicService.instance;
            if (service != null && service.connected) {
                v.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                service.setSound(service.soundMuted);
                render();
            }
        });
        android.widget.FrameLayout.LayoutParams soundParams = new android.widget.FrameLayout.LayoutParams(
                dp(48), dp(48), Gravity.END | Gravity.CENTER_VERTICAL);
        soundParams.rightMargin = dp(landscape ? 0 : 6);
        micRow.addView(soundButton, soundParams);
        root.addView(micRow, new LinearLayout.LayoutParams(
                landscape ? size + dp(120) : ViewGroup.LayoutParams.MATCH_PARENT, size));

        title = text(landscape ? 21 : 23, TEXT, true);
        root.addView(title, wrap(0));
        hint = text(13, DIM, false);
        hint.setGravity(Gravity.CENTER);
        root.addView(hint, wrap(2));

        // How the audio travels right now: cable or Wi-Fi.
        link = text(13, 0xFF93C5FD, false);
        GradientDrawable linkShape = new GradientDrawable();
        linkShape.setCornerRadius(dp(100));
        linkShape.setColor(0x1F3B82F6);
        link.setBackground(linkShape);
        link.setPadding(dp(14), dp(7), dp(14), dp(7));
        root.addView(link, wrap(10));

        pairing = new LinearLayout(this);
        pairing.setOrientation(LinearLayout.HORIZONTAL);
        pairing.setGravity(Gravity.CENTER);
        Button allow = new Button(this);
        allow.setText("Разрешить");
        allow.setOnClickListener(v -> answerPairing(true));
        Button deny = new Button(this);
        deny.setText("Отклонить");
        deny.setOnClickListener(v -> answerPairing(false));
        pairing.addView(allow);
        pairing.addView(deny);
        root.addView(pairing, wrap(landscape ? 8 : 16));

        // On its side the switches get a column of their own, on the right.
        LinearLayout settings = root;
        if (landscape) {
            settings = new LinearLayout(this);
            settings.setOrientation(LinearLayout.VERTICAL);
            settings.setPadding(dp(4), dp(10), dp(16), dp(10));
        }

        // Switches that belong to the PC; shown while it is connected.
        options = new LinearLayout(this);
        options.setOrientation(LinearLayout.VERTICAL);
        aecSwitch = addOption(options, "Эхоподавление", "Убирает из микрофона звук колонок",
                () -> requestOption("aec", aecSwitch));
        nsSwitch = addOption(options, "Шумоподавление", "Только голос: шум, дыхание и остатки эха не проходят",
                () -> requestOption("ns", nsSwitch));
        listenSwitch = addOption(options, "Звук компьютера в наушники", "",
                () -> requestOption("listen", listenSwitch));
        // The program choice lives inside the switch's block: a tap on it
        // opens the list, a tap anywhere else in the block flips the switch.
        LinearLayout listenTexts = (LinearLayout) ((TextView) listenSwitch.getTag()).getParent();
        listenLabel = (TextView) listenTexts.getChildAt(0);
        choose = text(14, 0xFF93C5FD, false);
        choose.setPadding(0, dp(6), 0, dp(2));
        choose.setOnClickListener(v -> askForApps(false));
        listenTexts.addView(choose);
        // Right above "pause": the advice to turn it on when the phone's own
        // speaker plays next to its microphone.
        listenHint = text(13, AMBER, false);
        listenHint.setPadding(dp(16), 0, dp(16), dp(8));
        options.addView(listenHint);
        gateSwitch = addOption(options, "Пауза, пока звучат колонки", "Микрофон молчит, пока идёт звук",
                () -> requestOption("gate", gateSwitch));
        // Which sound pauses the mic: any, or one program (an assistant), so
        // a game's music playing all the time does not keep it paused.
        LinearLayout gateTexts = (LinearLayout) ((TextView) gateSwitch.getTag()).getParent();
        gateLabel = (TextView) gateTexts.getChildAt(0);
        gateChoose = text(14, 0xFF93C5FD, false);
        gateChoose.setPadding(0, dp(6), 0, dp(2));
        gateChoose.setOnClickListener(v -> askForApps(true));
        gateTexts.addView(gateChoose);

        // Push to talk: a key on the PC's keyboard or mouse opens the mic
        // while held. The key is picked on the PC: the next one pressed there.
        pttSwitch = addOption(options, "Говорить по клавише", "Микрофон слышно, только пока клавиша нажата",
                () -> requestOption("ptt", pttSwitch));
        LinearLayout pttTexts = (LinearLayout) ((TextView) pttSwitch.getTag()).getParent();
        pttAssign = text(14, 0xFF93C5FD, false);
        pttAssign.setPadding(0, dp(6), 0, dp(2));
        pttAssign.setOnClickListener(v -> {
            MicService service = MicService.instance;
            if (service != null && service.connected) {
                service.assignPttKey();
                render();
            }
        });
        pttTexts.addView(pttAssign);

        // Threshold: a voice quieter than this is not sent on. The bar shows
        // the voice's loudness right now, green when it is over the line.
        thresholdSwitch = addOption(options, "Порог микрофона", "Голос тише порога не передаётся",
                () -> requestOption("threshold", thresholdSwitch));
        LinearLayout thresholdTexts = (LinearLayout) ((TextView) thresholdSwitch.getTag()).getParent();
        thresholdView = new ThresholdView(this);
        thresholdTexts.addView(thresholdView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(40)));
        LinearLayout.LayoutParams optionsParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        optionsParams.topMargin = dp(landscape ? 0 : 12);
        settings.addView(options, optionsParams);

        setKeepScreenOn(getPreferences(MODE_PRIVATE).getBoolean("keep_screen_on", false), false);

        address = text(13, DIM, false);
        address.setGravity(Gravity.CENTER);
        root.addView(address, wrap(landscape ? 8 : 18));

        if (!landscape) {
            return scrolling(root, true);
        }
        LinearLayout sides = new LinearLayout(this);
        sides.setOrientation(LinearLayout.HORIZONTAL);
        sides.setBackgroundColor(BACKGROUND);
        sides.addView(scrolling(root, false), new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.MATCH_PARENT, 1f));
        sides.addView(scrolling(settings, false), new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.MATCH_PARENT, 1.25f));
        return sides;
    }

    /** A scrolling column; centred vertically when it is shorter than the screen. */
    private ScrollView scrolling(LinearLayout column, boolean top) {
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(BACKGROUND);
        scroll.setFillViewport(true);
        scroll.setVerticalScrollBarEnabled(false);
        android.widget.FrameLayout holder = new android.widget.FrameLayout(this);
        holder.addView(column, new android.widget.FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                top ? Gravity.TOP : Gravity.CENTER_VERTICAL));
        scroll.addView(holder);
        return scroll;
    }

    /**
     * The threshold slider (-70..-10 dB) over a bar with the voice's loudness
     * on the PC right now: green above the line, grey below it. Drag to set.
     */
    private static final class ThresholdView extends View {
        static final int LOW = -70;
        static final int HIGH = -10;
        private final android.graphics.Paint paint = new android.graphics.Paint(
                android.graphics.Paint.ANTI_ALIAS_FLAG);
        private final float density;
        private Integer dragged;          // the value while a finger moves it

        ThresholdView(android.content.Context context) {
            super(context);
            density = context.getResources().getDisplayMetrics().density;
            paint.setTextSize(12 * density);
        }

        private float share(int db) {
            return Math.max(0f, Math.min(1f, (db - LOW) / (float) (HIGH - LOW)));
        }

        @Override
        protected void onDraw(android.graphics.Canvas canvas) {
            MicService service = MicService.instance;
            int value = dragged != null ? dragged : service != null ? service.thresholdDb : -40;
            int input = service != null ? service.inputDb : -90;
            float label = 56 * density;
            float left = 0;
            float right = getWidth() - label;
            float cy = getHeight() / 2f;
            float h = 6 * density;
            float width = right - left;
            paint.setStyle(android.graphics.Paint.Style.FILL);
            paint.setColor(0xFF2C3441);
            canvas.drawRoundRect(left, cy - h / 2, right, cy + h / 2, h / 2, h / 2, paint);
            paint.setColor(input > value ? GREEN : GREY);
            canvas.drawRoundRect(left, cy - h / 2, left + width * share(input), cy + h / 2,
                    h / 2, h / 2, paint);
            float x = left + width * share(value);
            paint.setColor(TEXT);
            canvas.drawRoundRect(x - 3 * density, cy - 11 * density, x + 3 * density,
                    cy + 11 * density, 3 * density, 3 * density, paint);
            paint.setColor(DIM);
            canvas.drawText(value + " дБ", right + 10 * density, cy + 4 * density, paint);
        }

        @Override
        public boolean onTouchEvent(android.view.MotionEvent event) {
            float width = getWidth() - 56 * density;
            int db = Math.round(LOW + (HIGH - LOW) * Math.max(0f, Math.min(1f, event.getX() / width)));
            switch (event.getActionMasked()) {
                case android.view.MotionEvent.ACTION_DOWN:
                    getParent().requestDisallowInterceptTouchEvent(true);   // not the scroll
                    dragged = db;
                    break;
                case android.view.MotionEvent.ACTION_MOVE:
                    dragged = db;
                    break;
                case android.view.MotionEvent.ACTION_UP:
                    dragged = null;
                    MicService service = MicService.instance;
                    if (service != null && service.connected) {
                        service.setThresholdDb(db);
                    }
                    break;
                case android.view.MotionEvent.ACTION_CANCEL:
                    dragged = null;
                    break;
                default:
                    break;
            }
            invalidate();
            return true;
        }
    }

    /** A round icon button drawn in code: turn the screen, or stop and leave. */
    private static final class IconButton extends View {
        static final int ROTATE = 0;
        static final int POWER = 1;
        static final int SCREEN = 2;     // keep the screen on; lit while active
        static final int SPEAKER = 3;    // the PC's sound; crossed out and red while off ("active")
        private final int kind;
        private final GradientDrawable shape = new GradientDrawable();
        boolean active;

        void setActive(boolean on) {
            active = on;
            shape.setColor(!on ? 0x14FFFFFF : kind == SPEAKER ? 0x33F87171 : 0x33F59E0B);
            invalidate();
        }
        private final android.graphics.Paint paint = new android.graphics.Paint(
                android.graphics.Paint.ANTI_ALIAS_FLAG);

        IconButton(android.content.Context context, int kind) {
            super(context);
            this.kind = kind;
            paint.setStyle(android.graphics.Paint.Style.STROKE);
            paint.setStrokeCap(android.graphics.Paint.Cap.ROUND);
            paint.setStrokeJoin(android.graphics.Paint.Join.ROUND);
            paint.setColor(kind == POWER ? 0xFFF87171 : 0xFF93C5FD);
            shape.setShape(GradientDrawable.OVAL);
            shape.setColor(0x14FFFFFF);
            setBackground(new android.graphics.drawable.RippleDrawable(
                    ColorStateList.valueOf(0x33FFFFFF), shape, null));
            setClickable(true);
        }

        @Override
        protected void onDraw(android.graphics.Canvas canvas) {
            float cx = getWidth() / 2f;
            float cy = getHeight() / 2f;
            float r = getWidth() * 0.24f;
            paint.setStrokeWidth(getWidth() * 0.055f);
            if (kind == POWER) {
                canvas.drawArc(cx - r, cy - r, cx + r, cy + r, -55, 290, false, paint);
                canvas.drawLine(cx, cy - r * 1.2f, cx, cy - r * 0.15f, paint);
                return;
            }
            if (kind == SPEAKER) {
                // A loudspeaker with two waves; crossed out while the sound is off.
                paint.setColor(active ? 0xFFF87171 : 0xFF93C5FD);
                float left = cx - r * 1.05f;
                android.graphics.Path body = new android.graphics.Path();
                body.moveTo(left, cy - r * 0.35f);
                body.lineTo(left + r * 0.45f, cy - r * 0.35f);
                body.lineTo(left + r * 1.0f, cy - r * 0.85f);
                body.lineTo(left + r * 1.0f, cy + r * 0.85f);
                body.lineTo(left + r * 0.45f, cy + r * 0.35f);
                body.lineTo(left, cy + r * 0.35f);
                body.close();
                canvas.drawPath(body, paint);
                if (active) {
                    float x = cx + r * 0.75f;
                    float d = r * 0.38f;
                    canvas.drawLine(x - d, cy - d, x + d, cy + d, paint);
                    canvas.drawLine(x - d, cy + d, x + d, cy - d, paint);
                } else {
                    float a = r * 0.5f;
                    float ox = cx + r * 0.1f;
                    canvas.drawArc(ox - a, cy - a, ox + a, cy + a, -50, 100, false, paint);
                    a = r * 1.0f;
                    canvas.drawArc(ox - a, cy - a, ox + a, cy + a, -50, 100, false, paint);
                }
                return;
            }
            if (kind == SCREEN) {
                // A phone with a lit screen and rays: "the screen stays on".
                float w = r * 0.85f;
                float h = r * 1.35f;
                float top = cy - h / 2 + r * 0.25f;
                paint.setColor(active ? AMBER : DIM);
                if (active) {
                    paint.setStyle(android.graphics.Paint.Style.FILL);
                    paint.setAlpha(90);
                    canvas.drawRoundRect(cx - w / 2, top, cx + w / 2, top + h, r * 0.18f, r * 0.18f, paint);
                    paint.setAlpha(255);
                    paint.setStyle(android.graphics.Paint.Style.STROKE);
                }
                canvas.drawRoundRect(cx - w / 2, top, cx + w / 2, top + h, r * 0.18f, r * 0.18f, paint);
                float ray = r * 0.32f;
                canvas.drawLine(cx, top - r * 0.25f, cx, top - r * 0.25f - ray, paint);
                canvas.drawLine(cx - w * 0.75f, top - r * 0.05f, cx - w * 0.75f - ray * 0.7f,
                        top - r * 0.05f - ray * 0.7f, paint);
                canvas.drawLine(cx + w * 0.75f, top - r * 0.05f, cx + w * 0.75f + ray * 0.7f,
                        top - r * 0.05f - ray * 0.7f, paint);
                return;
            }
            // A phone turning: the phone, and an arrow around it.
            float w = r * 0.7f;
            float h = r * 1.1f;
            canvas.drawRoundRect(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2,
                    r * 0.15f, r * 0.15f, paint);
            float a = r * 1.4f;
            canvas.drawArc(cx - a, cy - a, cx + a, cy + a, 200, 250, false, paint);
            double end = Math.toRadians(200 + 250);
            float ex = cx + (float) (a * Math.cos(end));
            float ey = cy + (float) (a * Math.sin(end));
            float tip = r * 0.4f;
            // The arrow ends at the bottom heading left: barbs point back right.
            canvas.drawLine(ex, ey, ex + tip * 0.8f, ey - tip * 0.6f, paint);
            canvas.drawLine(ex, ey, ex + tip * 0.8f, ey + tip * 0.6f, paint);
        }
    }

    private void requestOption(String name, Switch toggle) {
        MicService service = MicService.instance;
        if (service != null && service.connected) {
            service.requestOption(name, !toggle.isChecked());
        }
    }

    /** Keeps the display from dimming and locking while this screen is open. */
    private void setKeepScreenOn(boolean keep, boolean tapped) {
        if (keep) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }
        getPreferences(MODE_PRIVATE).edit().putBoolean("keep_screen_on", keep).apply();
        screenButton.setActive(keep);
        if (tapped) {
            // An icon says little on its own: say what the tap did.
            android.widget.Toast.makeText(this, keep ? "Экран не будет гаснуть"
                    : "Экран гаснет как обычно", android.widget.Toast.LENGTH_SHORT).show();
        }
    }

    /** Sets a switch and tints its whole row, so "on" is visible at a glance. */
    private void show(Switch toggle, boolean on) {
        toggle.setChecked(on);
        View row = (View) toggle.getParent();
        ((GradientDrawable) row.getBackground()).setColor(on ? 0x2E3B82F6 : 0x0DFFFFFF);
    }

    /** One row: a title, a note and a switch. The whole row is the button. */
    private Switch addOption(LinearLayout parent, String label, String note, Runnable onTap) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setPadding(dp(16), dp(8), dp(12), dp(8));
        GradientDrawable shape = new GradientDrawable();
        shape.setCornerRadius(dp(14));
        shape.setColor(0x0DFFFFFF);
        row.setBackground(shape);

        LinearLayout texts = new LinearLayout(this);
        texts.setOrientation(LinearLayout.VERTICAL);
        TextView labelView = text(15, TEXT, false);
        labelView.setText(label);
        TextView noteView = text(12, DIM, false);
        noteView.setText(note);
        texts.addView(labelView);
        texts.addView(noteView);
        row.addView(texts, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        Switch toggle = new Switch(this);
        toggle.setTag(noteView);         // render() may change the note
        toggle.setClickable(false);      // the row handles the tap and decides the state
        int[][] states = {{android.R.attr.state_checked}, {}};
        toggle.setThumbTintList(new ColorStateList(states, new int[]{BLUE, 0xFFB8C0CC}));
        toggle.setTrackTintList(new ColorStateList(states, new int[]{0x993B82F6, 0xFF3A4250}));
        row.addView(toggle);

        row.setOnClickListener(v -> {
            row.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
            onTap.run();
        });

        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        params.bottomMargin = dp(8);
        parent.addView(row, params);
        return toggle;
    }

    private void render() {
        MicService service = MicService.instance;
        int color;
        boolean off = true;
        boolean live = false;
        String chipText;
        String titleText;
        String hintText;
        boolean askPairing = false;

        if (permissionDenied) {
            color = GREY;
            chipText = "Нет доступа";
            titleText = "Нужен доступ к микрофону";
            hintText = "Разрешите его в настройках приложения";
        } else if (service == null) {
            color = GREY;
            chipText = "Запуск…";
            titleText = "Запускаю…";
            hintText = "";
        } else if (service.pendingName != null) {
            color = AMBER;
            chipText = "Запрос доступа";
            titleText = "Разрешить компьютеру?";
            hintText = "«" + service.pendingName + "» хочет слушать микрофон этого телефона";
            askPairing = true;
        } else if (!service.connected) {
            color = GREY;
            chipText = "Нет связи";
            titleText = "Жду компьютер";
            hintText = "Запустите «Микрофон телефона» на компьютере.\n"
                    + "Телефон и компьютер должны быть в одной сети Wi-Fi\nили соединены кабелем.";
        } else if (service.muted) {
            color = RED;
            off = false;
            chipText = "Звук не передаётся";
            titleText = service.soundMuted ? "Звук и микрофон выключены" : "Микрофон выключен";
            hintText = service.soundMuted ? "Нажмите микрофон, чтобы включить и звук, и микрофон"
                    : "Нажмите, чтобы говорить";
        } else if (talking) {
            color = GREEN;
            off = false;
            live = true;
            chipText = "В эфире";
            titleText = "Вас слышно";
            hintText = "Отпустите, чтобы вернуть паузу";
        } else if (service.ptt && !service.gate && service.pttKey != null
                && !service.pttKey.isEmpty() && !service.pttDown) {
            color = AMBER;
            off = false;
            chipText = "По клавише";
            titleText = "Удерживайте " + service.pttKey;
            hintText = "Пока клавиша на компьютере нажата, вас слышно";
        } else if (service.gate && service.gated) {
            color = AMBER;
            off = false;
            chipText = "Пауза";
            titleText = service.gateApp != null && !service.gateApp.isEmpty()
                    ? "Звучит " + service.gateApp : "Звучат колонки";
            hintText = service.ptt && service.pttKey != null && !service.pttKey.isEmpty()
                    ? "Удерживайте микрофон или " + service.pttKey + ", чтобы перебить"
                    : "Удерживайте микрофон, чтобы перебить";
        } else {
            color = GREEN;
            off = false;
            live = true;
            chipText = "В эфире";
            titleText = "Вас слышно";
            hintText = "Нажмите, чтобы выключить";
        }

        boolean connected = service != null && service.connected;
        chip.setText(chipText);
        title.setText(titleText);
        hint.setText(hintText);
        pairing.setVisibility(askPairing ? View.VISIBLE : View.GONE);
        mic.setState(color, live, connected && service.muted, off);
        mic.setEnabled(!off);
        // Without the PC it stays in its place, dimmed: the row keeps its balance.
        soundButton.setAlpha(connected ? 1f : 0.3f);
        soundButton.setActive(connected && service.soundMuted);
        if (connected) {
            boolean whole = service.listenApp == null || service.listenApp.isEmpty();
            soundButton.setContentDescription(service.soundMuted ? "Включить звук"
                    : whole ? "Выключить звук компьютера" : "Выключить звук: " + service.listenApp);
        }

        options.setVisibility(connected ? View.VISIBLE : View.GONE);
        if (connected) {
            show(aecSwitch, service.aec);
            show(nsSwitch, service.ns);
            show(gateSwitch, service.gate);
            show(listenSwitch, service.listen);
            ((TextView) listenSwitch.getTag()).setText(listenNote(service));
            listenLabel.setText(service.headphones == null
                    ? "Звук компьютера в динамик" : "Звук компьютера в наушники");
            boolean echoRisk = service.speakerMode && !service.gate;
            listenHint.setVisibility(echoRisk ? View.VISIBLE : View.GONE);
            listenHint.setText(android.media.audiofx.AcousticEchoCanceler.isAvailable()
                    ? "Если микрофон всё же слышит динамик, включите «Паузу» ниже"
                    : "В этом телефоне нет своего эхоподавления: включите «Паузу» ниже, "
                      + "иначе микрофон услышит динамик");
            setVolumeControlStream(service.speakerMode ? android.media.AudioManager.STREAM_VOICE_CALL
                    : android.media.AudioManager.STREAM_MUSIC);
            show(pttSwitch, service.ptt);
            boolean hasKey = service.pttKey != null && !service.pttKey.isEmpty();
            pttAssign.setTextColor(service.pttAssigning ? AMBER : 0xFF93C5FD);
            pttAssign.setText(service.pttAssigning
                    ? "Нажмите клавишу на компьютере… (Esc — отмена)"
                    : hasKey ? "Клавиша: " + service.pttKey + "  ·  назначить другую ›"
                    : "Назначить клавишу ›");
            ((TextView) pttSwitch.getTag()).setText(service.ptt && hasKey
                    ? (service.pttDown ? service.pttKey + " нажата: вас слышно"
                       : service.gate ? "С паузой: " + service.pttKey + " перебивает программу"
                       : "Удерживайте " + service.pttKey + ", чтобы говорить")
                    : "Микрофон слышно, только пока клавиша нажата");
            show(thresholdSwitch, service.threshold);
            thresholdView.setVisibility(service.threshold ? View.VISIBLE : View.GONE);
            // Upright, the slider's row is taken from the mic button, so the
            // whole screen still fits without scrolling.
            boolean shrink = micUpright && service.threshold;
            if (shrink != micShrunk) {
                micShrunk = shrink;
                int now = Math.max(dp(150), micSize - (shrink ? dp(56) : 0));
                mic.getLayoutParams().width = now;
                mic.getLayoutParams().height = now;
                micRow.getLayoutParams().height = now;
                micRow.requestLayout();
            }
            thresholdView.invalidate();
            boolean gateChosen = service.gateApp != null && !service.gateApp.isEmpty();
            gateLabel.setText(gateChosen ? "Пауза, пока звучит программа" : "Пауза, пока звучат колонки");
            ((TextView) gateSwitch.getTag()).setText(gateChosen
                    ? "Микрофон молчит, пока звучит " + service.gateApp
                    : "Микрофон молчит при любом звуке колонок");
            gateChoose.setText(gateChosen ? "Программа: " + service.gateApp + "  ·  сменить ›"
                    : "Только одна программа ›");
            boolean chosen = service.listenApp != null && !service.listenApp.isEmpty();
            choose.setText(chosen ? "Программа: " + service.listenApp + "  ·  сменить ›"
                    : "Выбрать программу ›");
            if (waitingForApps >= 0 && service.appsVersion != waitingForApps) {
                waitingForApps = -1;
                showApps(service);
            }
        }
        link.setText(connected ? "Связь: " + service.linkName + "  →  " + service.pcName : "");
        link.setVisibility(connected ? View.VISIBLE : View.GONE);
        address.setText(off && !permissionDenied ? "Адрес телефона: " + localAddresses() : "");
        address.setVisibility(address.getText().length() > 0 ? View.VISIBLE : View.GONE);
    }

    private void askForApps(boolean gate) {
        MicService service = MicService.instance;
        if (service == null || !service.connected) {
            return;
        }
        forGate = gate;
        waitingForApps = service.appsVersion;
        service.requestApps();
    }

    /** The PC answered with its programs: let the user pick one. */
    private void showApps(MicService service) {
        org.json.JSONArray list = service.apps;
        int count = list == null ? 0 : list.length();
        android.app.AlertDialog.Builder dialog = new android.app.AlertDialog.Builder(
                this, android.R.style.Theme_DeviceDefault_Dialog_Alert);
        if (forGate) {
            // The first choice: any sound of the speakers, as before.
            String[] names = new String[count + 1];
            String[] exes = new String[count + 1];
            names[0] = "Любой звук колонок";
            exes[0] = "";
            for (int i = 0; i < count; i++) {
                org.json.JSONObject app = list.optJSONObject(i);
                exes[i + 1] = app == null ? "" : app.optString("exe");
                names[i + 1] = app == null ? "?" : app.optString("name", exes[i + 1])
                        + (app.optBoolean("playing") ? "  ♪" : "");
            }
            dialog.setTitle("Пауза, пока звучит")
                    .setItems(names, (d, which) -> service.chooseGateApp(
                            exes[which], which == 0 ? "" : names[which].replace("  ♪", "")))
                    .setNegativeButton("Отмена", null).show();
            return;
        }
        // The first choice: no program. The "sound" button then switches off
        // the whole PC's sound instead of one program's.
        String[] names = new String[count + 1];
        String[] exes = new String[count + 1];
        names[0] = "Ничего не выбрано";
        exes[0] = "";
        for (int i = 0; i < count; i++) {
            org.json.JSONObject app = list.optJSONObject(i);
            exes[i + 1] = app == null ? "" : app.optString("exe");
            names[i + 1] = app == null ? "?" : app.optString("name", exes[i + 1])
                    + (app.optBoolean("playing") ? "  ♪" : "");
        }
        dialog.setTitle(count == 0 ? "На компьютере сейчас нет программ со звуком"
                        : "Программа на компьютере")
                .setItems(names, (d, which) -> service.chooseApp(
                        exes[which], which == 0 ? "" : names[which].replace("  ♪", "")))
                .setNegativeButton("Отмена", null).show();
    }

    /** What "computer sound to the headphones" is doing, in a few words. */
    private static String listenNote(MicService service) {
        if (service.listenApp == null || service.listenApp.isEmpty()) {
            return "Программа не выбрана";
        }
        if (!service.listen) {
            return "Выключено";
        }
        if (!service.listening) {
            return "Программа не запущена или молчит";
        }
        return service.headphones == null ? "Играет в динамике телефона"
                : "Играет в " + service.headphones;
    }

    private void toggleMute() {
        MicService service = MicService.instance;
        if (service == null || !service.connected) {
            return;
        }
        mic.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);   // needs no permission
        service.requestMute(!service.muted);
    }

    private void answerPairing(boolean allow) {
        MicService service = MicService.instance;
        if (service != null) {
            service.answerPairing(allow);
        }
    }

    // ---------------------------------------------------------------- helpers

    private static String localAddresses() {
        List<String> found = new ArrayList<>();
        try {
            for (NetworkInterface network : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!network.isUp() || network.isLoopback()) {
                    continue;
                }
                for (InetAddress candidate : Collections.list(network.getInetAddresses())) {
                    if (candidate instanceof Inet4Address) {
                        found.add(candidate.getHostAddress());
                    }
                }
            }
        } catch (Exception ignored) {
            // no network information available
        }
        return found.isEmpty() ? "нет сети" : String.join(", ", found);
    }

    private TextView text(int sizeSp, int color, boolean bold) {
        TextView view = new TextView(this);
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, sizeSp);
        view.setTextColor(color);
        if (bold) {
            view.setTypeface(Typeface.DEFAULT_BOLD);
        }
        return view;
    }

    private LinearLayout.LayoutParams wrap(int topMarginDp) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(topMarginDp);
        return params;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
