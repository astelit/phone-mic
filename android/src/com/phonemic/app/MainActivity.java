package com.phonemic.app;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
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
    private TextView title;
    private TextView hint;
    private TextView link;
    private LinearLayout pairing;
    private LinearLayout options;
    private Switch aecSwitch;
    private Switch nsSwitch;
    private Switch gateSwitch;
    private Switch listenSwitch;
    private TextView choose;
    private Switch screenSwitch;
    private TextView address;
    private boolean permissionDenied;
    private int waitingForApps = -1;   // appsVersion when the list was asked for

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(BACKGROUND);
        getWindow().setNavigationBarColor(BACKGROUND);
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
        mic.setAnimating(true);
        render();
    }

    @Override
    protected void onPause() {
        MicService.listener = null;
        MicService.levelListener = null;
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

    private View buildLayout() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setGravity(Gravity.CENTER_HORIZONTAL);
        root.setPadding(dp(20), dp(28), dp(20), dp(16));

        chip = text(13, DIM, false);
        GradientDrawable chipShape = new GradientDrawable();
        chipShape.setCornerRadius(dp(100));
        chipShape.setColor(0x0DFFFFFF);
        chip.setBackground(chipShape);
        chip.setPadding(dp(14), dp(7), dp(14), dp(7));
        root.addView(chip, wrap(0));

        mic = new MicView(this);
        mic.setOnClickListener(v -> toggleMute());
        LinearLayout.LayoutParams micParams = new LinearLayout.LayoutParams(dp(300), dp(300));
        root.addView(mic, micParams);

        title = text(26, TEXT, true);
        root.addView(title, wrap(0));
        hint = text(14, DIM, false);
        hint.setGravity(Gravity.CENTER);
        root.addView(hint, wrap(6));

        // How the audio travels right now: cable or Wi-Fi.
        link = text(13, 0xFF93C5FD, false);
        GradientDrawable linkShape = new GradientDrawable();
        linkShape.setCornerRadius(dp(100));
        linkShape.setColor(0x1F3B82F6);
        link.setBackground(linkShape);
        link.setPadding(dp(14), dp(7), dp(14), dp(7));
        root.addView(link, wrap(14));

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
        root.addView(pairing, wrap(16));

        // Switches that belong to the PC; shown while it is connected.
        options = new LinearLayout(this);
        options.setOrientation(LinearLayout.VERTICAL);
        aecSwitch = addOption(options, "Эхоподавление", "Убирает из микрофона звук колонок",
                () -> requestOption("aec", aecSwitch));
        nsSwitch = addOption(options, "Шумоподавление", "Только голос: шум, дыхание и остатки эха не проходят",
                () -> requestOption("ns", nsSwitch));
        gateSwitch = addOption(options, "Пауза, пока звучат колонки", "Микрофон молчит, пока идёт звук",
                () -> requestOption("gate", gateSwitch));
        listenSwitch = addOption(options, "Звук компьютера в наушники", "",
                () -> requestOption("listen", listenSwitch));
        // The program choice lives inside the switch's block: a tap on it
        // opens the list, a tap anywhere else in the block flips the switch.
        choose = text(14, 0xFF93C5FD, false);
        choose.setPadding(0, dp(6), 0, dp(2));
        choose.setOnClickListener(v -> askForApps());
        ((LinearLayout) ((TextView) listenSwitch.getTag()).getParent()).addView(choose);
        LinearLayout.LayoutParams optionsParams = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        optionsParams.topMargin = dp(22);
        root.addView(options, optionsParams);

        // A switch that belongs to this phone; always shown.
        LinearLayout local = new LinearLayout(this);
        local.setOrientation(LinearLayout.VERTICAL);
        screenSwitch = addOption(local, "Не выключать экран", "Экран горит, пока открыто приложение",
                () -> setKeepScreenOn(!screenSwitch.isChecked()));
        root.addView(local, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        setKeepScreenOn(getPreferences(MODE_PRIVATE).getBoolean("keep_screen_on", false));

        address = text(13, DIM, false);
        address.setGravity(Gravity.CENTER);
        root.addView(address, wrap(22));

        TextView stop = text(13, DIM, false);
        stop.setText("Остановить и выйти");
        stop.setPadding(dp(16), dp(12), dp(16), dp(12));
        stop.setOnClickListener(v -> {
            startService(new Intent(this, MicService.class).setAction(MicService.ACTION_STOP));
            finish();
        });
        root.addView(stop, wrap(8));

        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(BACKGROUND);
        scroll.setFillViewport(true);
        scroll.addView(root);
        return scroll;
    }

    private void requestOption(String name, Switch toggle) {
        MicService service = MicService.instance;
        if (service != null && service.connected) {
            service.requestOption(name, !toggle.isChecked());
        }
    }

    /** Keeps the display from dimming and locking while this screen is open. */
    private void setKeepScreenOn(boolean keep) {
        if (keep) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }
        getPreferences(MODE_PRIVATE).edit().putBoolean("keep_screen_on", keep).apply();
        show(screenSwitch, keep);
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
        row.setPadding(dp(16), dp(11), dp(12), dp(11));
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
            titleText = "Микрофон выключен";
            hintText = "Нажмите, чтобы говорить";
        } else if (service.gate && service.gated) {
            color = AMBER;
            off = false;
            chipText = "Пауза";
            titleText = "Звучат колонки";
            hintText = "Микрофон включится, когда станет тихо";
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

        options.setVisibility(connected ? View.VISIBLE : View.GONE);
        if (connected) {
            show(aecSwitch, service.aec);
            show(nsSwitch, service.ns);
            show(gateSwitch, service.gate);
            show(listenSwitch, service.listen);
            ((TextView) listenSwitch.getTag()).setText(listenNote(service));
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

    private void askForApps() {
        MicService service = MicService.instance;
        if (service == null || !service.connected) {
            return;
        }
        waitingForApps = service.appsVersion;
        service.requestApps();
    }

    /** The PC answered with its programs: let the user pick one. */
    private void showApps(MicService service) {
        org.json.JSONArray list = service.apps;
        int count = list == null ? 0 : list.length();
        android.app.AlertDialog.Builder dialog = new android.app.AlertDialog.Builder(
                this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setTitle("Что слушать в наушниках");
        if (count == 0) {
            dialog.setMessage("На компьютере сейчас нет программ со звуком. "
                    + "Включите звук в нужной программе и попробуйте снова.");
        } else {
            String[] names = new String[count];
            String[] exes = new String[count];
            for (int i = 0; i < count; i++) {
                org.json.JSONObject app = list.optJSONObject(i);
                exes[i] = app == null ? "" : app.optString("exe");
                names[i] = app == null ? "?" : app.optString("name", exes[i])
                        + (app.optBoolean("playing") ? "  ♪" : "");
            }
            dialog.setItems(names, (d, which) -> service.chooseApp(
                    exes[which], names[which].replace("  ♪", "")));
        }
        dialog.setNegativeButton("Отмена", null).show();
    }

    /** What "computer sound to the headphones" is doing, in a few words. */
    private static String listenNote(MicService service) {
        if (service.headphones == null) {
            return "Подключите наушники к телефону";
        }
        if (service.listenApp == null || service.listenApp.isEmpty()) {
            return "Программа не выбрана";
        }
        if (!service.listen) {
            return "Выключено";
        }
        return service.listening ? "Играет в " + service.headphones
                : "Программа не запущена или молчит";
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
