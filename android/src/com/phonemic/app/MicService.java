package com.phonemic.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.media.AudioAttributes;
import android.media.AudioDeviceCallback;
import android.media.AudioDeviceInfo;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.AudioTrack;
import android.media.MediaRecorder;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.Process;
import android.util.Log;

import org.json.JSONObject;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/**
 * Streams the phone microphone to the PC program.
 *
 * The PC finds the phone with a UDP probe on the local network (or reaches it
 * through the USB cable) and opens a TCP connection. Messages in both
 * directions are frames: one type byte, a 4-byte big-endian length, payload.
 *
 *   phone -> PC   'N' nonce  {"nonce": "<random hex>", "id": "<phone id>"}  first frame
 *   PC -> phone   'H' hello  {"name": "...", "pc": "<pc id>", "mac": "<hex or empty>"}
 *                 'G' programs {"apps": [{"exe": "...", "name": "...", "playing": bool}]}
 *                            answer to the command {"list": true}; the choice goes
 *                            back as {"app": "<exe>", "name": "...", "listen": true}
 *   phone -> PC   'K' key    {"key": "<hex>"}  once, when the user allows a new PC
 *                 'S' state  {"muted": .., "aec": .., "ns": .., "gate": .., "gated": ..}
 *                 'L' level  {"l": 0..1}  loudness after echo cancellation
 *                 'P' play   16-bit little-endian stereo PCM, 20 ms: the sound of
 *                            the program chosen on the PC, for the headphones
 *   phone -> PC   'I' info   {"model": "...", "rate": 48000, "paired": true|false,
 *                             "listen": true}  (this app can play 'P')
 *                 'A' audio  16-bit little-endian mono PCM
 *                 'C' command {"mute": true|false} (also "aec", "ns", "gate", "listen")
 *                 'O' outputs {"headphones": true|false, "name": "..."}
 *                 'B' bye    {"reason": "stop"}  the user stopped the app: do not reopen it
 *
 * The PC sends 'P' only while headphones are connected here, so the sound
 * never comes out of the phone's own speaker next to its microphone.
 *
 * Pairing, like Bluetooth: a computer gets audio only after the user allows it
 * once in the app (or plugs the phone into it: only someone with debugging
 * access to the phone can connect through the cable). The phone then makes a
 * random key for that computer and sends it to it, once. From then on the
 * computer proves it knows the key with mac = HMAC-SHA256(key, nonce + "|" +
 * its own address) over a fresh nonce: the key never travels again, a
 * recorded proof is useless later, and one relayed from another address does
 * not match. The microphone is opened only while an allowed computer is
 * connected. (The audio itself is not encrypted: on an untrusted network use
 * the cable.)
 */
public class MicService extends Service {
    static final String TAG = "PhoneMic";
    static final int UDP_PORT = 47800;
    static final int TCP_PORT = 47801;
    static final int RATE = 48000;
    static final int BLOCK_BYTES = 960;          // 10 ms of 16-bit mono
    static final String ACTION_STOP = "com.phonemic.app.STOP";
    private static final String CHANNEL = "mic";

    interface Listener {
        void onChanged();
    }

    static volatile MicService instance;
    static volatile Listener listener;
    static volatile Runnable levelListener;   // wakes the button animation
    static volatile Runnable inputListener;   // moves the threshold slider's meter

    // State shown by the activity.
    volatile boolean connected;       // an allowed computer is receiving audio
    volatile boolean muted;
    volatile boolean aec;             // switches, owned by the PC and mirrored here
    volatile boolean ns;
    volatile boolean gate;
    volatile boolean gated;           // the "pause while speakers play" is active now
    volatile float level;             // loudness of the voice the PC sends on, 0..1
    volatile String pcName = "";
    volatile String linkName = "";    // how the PC is connected: cable, Wi-Fi...
    volatile String pendingName;      // a computer is waiting for permission
    volatile boolean listen;          // PC program's sound to the headphones (owned by the PC)
    volatile String listenApp = "";   // ...that program's name
    volatile boolean listening;       // ...and it is being sent now
    volatile String gateApp = "";     // pause only while this program plays ("" = any sound)
    volatile boolean ptt;             // push to talk on the PC: heard only while a key is held
    volatile String pttKey = "";      // ...that key's name
    volatile boolean pttDown;         // ...held right now
    volatile boolean pttAssigning;    // the PC waits for the key to use
    volatile boolean soundMuted;      // the PC program's (or the PC's) sound is switched off
    volatile boolean threshold;       // quieter than thresholdDb is not sent on
    volatile int thresholdDb = -40;
    volatile int inputDb = -90;       // the voice's loudness on the PC, while the threshold is on
    volatile String headphones;       // name of the connected headphones, or null
    volatile boolean speakerMode;     // ...none: the program plays on this phone's speaker
    volatile org.json.JSONArray apps; // programs with sound on the PC ('G'), when asked
    volatile int appsVersion;         // ...bumped on every answer

    private final Player player = new Player();

    private volatile boolean running;
    private volatile Session session;
    private ServerSocket server;
    private DatagramSocket discovery;
    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private WifiManager.MulticastLock multicastLock;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        running = true;

        NotificationManager manager = getSystemService(NotificationManager.class);
        manager.createNotificationChannel(
                new NotificationChannel(CHANNEL, "Микрофон", NotificationManager.IMPORTANCE_LOW));
        if (Build.VERSION.SDK_INT >= 30) {
            startForeground(1, buildNotification(), ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE);
        } else {
            startForeground(1, buildNotification());
        }

        PowerManager power = getSystemService(PowerManager.class);
        wakeLock = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "phonemic:stream");
        WifiManager wifi = getApplicationContext().getSystemService(WifiManager.class);
        int wifiMode = Build.VERSION.SDK_INT >= 29
                ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
        wifiLock = wifi.createWifiLock(wifiMode, "phonemic:wifi");
        multicastLock = wifi.createMulticastLock("phonemic:discovery");
        multicastLock.acquire();   // without it UDP broadcasts are filtered out

        headphones = findHeadphones();
        getSystemService(AudioManager.class).registerAudioDeviceCallback(new AudioDeviceCallback() {
            @Override
            public void onAudioDevicesAdded(AudioDeviceInfo[] added) {
                outputsChanged();
            }

            @Override
            public void onAudioDevicesRemoved(AudioDeviceInfo[] removed) {
                outputsChanged();
            }
        }, new Handler(Looper.getMainLooper()));

        new Thread(this::discoveryLoop, "discovery").start();
        new Thread(this::acceptLoop, "accept").start();
    }

    // ------------------------------------------------------------ headphones

    /** Name of connected headphones (Bluetooth, wired or USB), or null. */
    private String findHeadphones() {
        AudioManager audio = getSystemService(AudioManager.class);
        for (AudioDeviceInfo device : audio.getDevices(AudioManager.GET_DEVICES_OUTPUTS)) {
            int type = device.getType();
            if (type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP
                    || type == AudioDeviceInfo.TYPE_WIRED_HEADPHONES
                    || type == AudioDeviceInfo.TYPE_WIRED_HEADSET
                    || type == AudioDeviceInfo.TYPE_USB_HEADSET
                    || type == 26) {                      // TYPE_BLE_HEADSET, Android 12
                CharSequence name = device.getProductName();
                String text = name == null ? "" : name.toString().trim();
                return text.isEmpty() || text.equals(Build.MODEL) ? "наушники" : text;
            }
        }
        return null;
    }

    /**
     * Speaker mode: the PC program plays and there are no headphones, so it
     * plays on this phone's speaker. The phone is put in "call" mode with the
     * speakerphone on; the microphone and the player follow (they check
     * speakerMode and rebuild themselves).
     */
    private synchronized void updateRoute() {
        boolean want = listen && listening && headphones == null && session != null;
        if (want == speakerMode) {
            return;
        }
        speakerMode = want;
        if (want) {
            player.wake();     // the call starts now and lasts until speaker mode ends
        }
        AudioManager audio = getSystemService(AudioManager.class);
        try {
            if (want) {
                audio.setMode(AudioManager.MODE_IN_COMMUNICATION);
                if (Build.VERSION.SDK_INT >= 31) {
                    for (AudioDeviceInfo device : audio.getAvailableCommunicationDevices()) {
                        if (device.getType() == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER) {
                            audio.setCommunicationDevice(device);
                        }
                    }
                } else {
                    audio.setSpeakerphoneOn(true);
                }
            } else {
                if (Build.VERSION.SDK_INT >= 31) {
                    audio.clearCommunicationDevice();
                } else {
                    audio.setSpeakerphoneOn(false);
                }
                audio.setMode(AudioManager.MODE_NORMAL);
            }
        } catch (RuntimeException e) {
            Log.w(TAG, "cannot switch the speaker", e);
        }
    }

    private void outputsChanged() {
        String now = findHeadphones();
        if (now == null ? headphones == null : now.equals(headphones)) {
            return;
        }
        headphones = now;
        updateRoute();
        changed();
        Session current = session;
        if (current != null && current.allowed) {
            new Thread(() -> {
                try {
                    current.sendOutputs();
                } catch (Exception e) {
                    current.close();
                }
            }, "outputs").start();
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            // Tell the PC this was the user's choice, so it does not open the
            // app again over the cable. Network work stays off the main thread.
            Session current = session;
            new Thread(() -> {
                if (current != null && current.allowed) {
                    try {
                        current.send('B', "{\"reason\":\"stop\"}".getBytes(StandardCharsets.UTF_8), -1);
                    } catch (Exception ignored) {
                        // the PC is gone anyway
                    }
                }
                stopSelf();
            }, "stop").start();
            return START_NOT_STICKY;
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        closeQuietly(server);
        if (discovery != null) {
            discovery.close();
        }
        Session current = session;
        if (current != null) {
            current.close();
        }
        if (multicastLock.isHeld()) {
            multicastLock.release();
        }
        listening = false;
        updateRoute();                    // leave "call" mode
        instance = null;
        connected = false;
        changed();
        super.onDestroy();
    }

    // ------------------------------------------------------------ discovery

    /** Answers "PHONEMIC?" probes so the PC can find this phone on the network. */
    private void discoveryLoop() {
        try {
            discovery = new DatagramSocket(null);
            discovery.setReuseAddress(true);
            discovery.bind(new InetSocketAddress(UDP_PORT));
            byte[] buffer = new byte[256];
            byte[] reply = ("PHONEMIC! " + TCP_PORT + " " + Build.MODEL)
                    .getBytes(StandardCharsets.UTF_8);
            while (running) {
                DatagramPacket packet = new DatagramPacket(buffer, buffer.length);
                discovery.receive(packet);
                String text = new String(packet.getData(), 0, packet.getLength(), StandardCharsets.UTF_8);
                if (text.startsWith("PHONEMIC?")) {
                    discovery.send(new DatagramPacket(reply, reply.length,
                            packet.getAddress(), packet.getPort()));
                }
            }
        } catch (IOException e) {
            if (running) {
                Log.w(TAG, "discovery stopped", e);
            }
        }
    }

    // ----------------------------------------------------------- connection

    private void acceptLoop() {
        try {
            server = new ServerSocket();
            server.setReuseAddress(true);
            server.bind(new InetSocketAddress(TCP_PORT));
            while (running) {
                Socket socket = server.accept();
                Session old = session;
                if (old != null) {
                    old.close();          // the newest computer wins
                }
                session = new Session(socket);
                session.start();
            }
        } catch (IOException e) {
            if (running) {
                Log.w(TAG, "accept stopped", e);
            }
        }
    }

    /** One connected computer. */
    private final class Session {
        final Socket socket;
        DataOutputStream out;
        volatile boolean open = true;
        volatile boolean allowed;
        String pcId = "";
        String name = "";
        final String nonce = randomHex(16);

        Session(Socket socket) {
            this.socket = socket;
        }

        void start() {
            new Thread(this::readLoop, "pc-read").start();
        }

        private void readLoop() {
            try {
                socket.setTcpNoDelay(true);
                out = new DataOutputStream(socket.getOutputStream());
                DataInputStream in = new DataInputStream(socket.getInputStream());
                JSONObject challenge = new JSONObject();
                challenge.put("nonce", nonce);
                challenge.put("id", phoneId());
                send('N', challenge.toString().getBytes(StandardCharsets.UTF_8), -1);
                while (open) {
                    int type = in.readUnsignedByte();
                    int length = in.readInt();
                    if (length < 0 || length > 65536) {
                        throw new IOException("bad frame length " + length);
                    }
                    byte[] payload = new byte[length];
                    in.readFully(payload);
                    if (type == 'P') {
                        if (allowed) {
                            player.offer(payload);
                        }
                        continue;
                    }
                    JSONObject json = new JSONObject(new String(payload, StandardCharsets.UTF_8));
                    if (type == 'H') {
                        hello(json);
                    } else if (type == 'G' && allowed) {
                        apps = json.optJSONArray("apps");
                        appsVersion++;
                        changed();
                    } else if (type == 'L' && allowed) {
                        // Loudness of the voice after the PC has removed the
                        // speakers' sound: this is what the button animates to.
                        level = (float) json.optDouble("l", 0.0);
                        if (json.has("in")) {
                            inputDb = json.optInt("in", inputDb);
                            Runnable input = inputListener;
                            if (input != null) {
                                input.run();
                            }
                        }
                        Runnable wake = levelListener;
                        if (wake != null) {
                            wake.run();
                        }
                    } else if (type == 'S' && allowed) {
                        muted = json.optBoolean("muted", muted);
                        aec = json.optBoolean("aec", aec);
                        ns = json.optBoolean("ns", ns);
                        gate = json.optBoolean("gate", gate);
                        gated = json.optBoolean("gated", gated);
                        listen = json.optBoolean("listen", listen);
                        listenApp = json.optString("app", listenApp);
                        listening = json.optBoolean("listening", listening);
                        gateApp = json.optString("gateApp", gateApp);
                        ptt = json.optBoolean("ptt", ptt);
                        pttKey = json.optString("pttKey", pttKey);
                        pttDown = json.optBoolean("pttDown", pttDown);
                        pttAssigning = json.optBoolean("pttAssigning", pttAssigning);
                        soundMuted = json.optBoolean("soundMuted", false);
                        threshold = json.optBoolean("threshold", threshold);
                        thresholdDb = json.optInt("thresholdDb", thresholdDb);
                        updateRoute();
                        changed();
                    }
                }
            } catch (Exception e) {
                if (open) {
                    Log.i(TAG, "computer disconnected: " + e);
                }
            } finally {
                close();
            }
        }

        private void hello(JSONObject json) throws Exception {
            if (allowed || pendingName != null && session == this) {
                return;                    // one hello per connection
            }
            name = json.optString("name", "компьютер");
            if (name.length() > 64) {
                name = name.substring(0, 64);
            }
            pcId = json.optString("pc", "");
            if (!pcId.matches("[0-9a-f]{16,64}")) {
                throw new IOException("bad computer id");
            }
            String key = prefs().getString("key_" + pcId, null);
            String expected = key == null ? null
                    : hmac(key, nonce + "|" + socket.getInetAddress().getHostAddress());
            String mac = json.optString("mac", "");
            if (expected != null && MessageDigest.isEqual(
                    expected.getBytes(StandardCharsets.US_ASCII), mac.getBytes(StandardCharsets.US_ASCII))) {
                allow();
            } else if (socket.getInetAddress().isLoopbackAddress()) {
                // Through the USB cable: only someone with debugging access to
                // the phone can open this connection. Plugging in pairs.
                grant();
            } else {
                sendInfo(false);
                pendingName = name;
                changed();
            }
        }

        /** Pairs this computer: a new key for it, sent once, then audio. */
        void grant() throws Exception {
            String key = randomHex(32);
            prefs().edit().putString("key_" + pcId, key).apply();
            JSONObject message = new JSONObject();
            message.put("key", key);
            send('K', message.toString().getBytes(StandardCharsets.UTF_8), -1);
            allow();
        }

        /** Names the route the connection came in by, from its network interface. */
        private String describeLink() {
            if (socket.getInetAddress().isLoopbackAddress()) {
                return "кабель USB";
            }
            try {
                NetworkInterface network = NetworkInterface.getByInetAddress(socket.getLocalAddress());
                String id = network == null ? "" : network.getName();
                if (id.startsWith("wlan")) {
                    return "Wi-Fi";
                }
                if (id.startsWith("rndis") || id.startsWith("usb") || id.startsWith("ncm")) {
                    return "кабель USB (режим модема)";
                }
                if (id.startsWith("bt") || id.startsWith("bnep")) {
                    return "Bluetooth";
                }
            } catch (IOException ignored) {
                // fall through to the generic name
            }
            return "сеть";
        }

        void allow() throws Exception {
            allowed = true;
            pcName = name;
            linkName = describeLink();
            pendingName = null;
            connected = true;
            sendInfo(true);
            sendOutputs();
            changed();
            new Thread(this::audioLoop, "audio").start();
        }

        private void sendInfo(boolean paired) throws Exception {
            JSONObject info = new JSONObject();
            info.put("model", Build.MODEL);
            info.put("rate", RATE);
            info.put("paired", paired);
            info.put("listen", true);
            info.put("speaker", true);    // without headphones: the phone's own speaker
            send('I', info.toString().getBytes(StandardCharsets.UTF_8), -1);
        }

        void sendOutputs() throws Exception {
            String name = headphones;
            JSONObject outputs = new JSONObject();
            outputs.put("headphones", name != null);
            outputs.put("name", name == null ? "" : name);
            outputs.put("aec", android.media.audiofx.AcousticEchoCanceler.isAvailable());
            send('O', outputs.toString().getBytes(StandardCharsets.UTF_8), -1);
        }

        void send(int type, byte[] data, int length) throws IOException {
            if (length < 0) {
                length = data.length;
            }
            synchronized (this) {
                out.writeByte(type);
                out.writeInt(length);
                out.write(data, 0, length);
                out.flush();
            }
        }

        /**
         * Pumps the microphone. Normally the plain microphone ("MIC"). While
         * the PC program plays on this phone's own speaker, the "call" source
         * instead, with the phone's echo canceller, like a speakerphone call:
         * it knows what the speaker plays and takes it out of the microphone.
         */
        private void audioLoop() {
            AudioRecord recorder = null;
            android.media.audiofx.AcousticEchoCanceler canceller = null;
            boolean recorderCallMode = false;
            wakeLock.acquire();
            wifiLock.acquire();
            // Audio must not wait behind the screen or anything else.
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
            try {
                int minimum = AudioRecord.getMinBufferSize(RATE,
                        AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
                byte[] block = new byte[BLOCK_BYTES];
                while (open) {
                    if (recorder == null || recorderCallMode != speakerMode) {
                        if (recorder != null) {
                            stopQuietly(recorder);
                            if (canceller != null) {
                                canceller.release();
                                canceller = null;
                            }
                        }
                        recorderCallMode = speakerMode;
                        recorder = new AudioRecord(recorderCallMode
                                ? MediaRecorder.AudioSource.VOICE_COMMUNICATION
                                : MediaRecorder.AudioSource.MIC, RATE,
                                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
                                Math.max(minimum, BLOCK_BYTES * 8));
                        if (recorderCallMode && android.media.audiofx.AcousticEchoCanceler.isAvailable()) {
                            canceller = android.media.audiofx.AcousticEchoCanceler.create(
                                    recorder.getAudioSessionId());
                            if (canceller != null) {
                                canceller.setEnabled(true);
                            }
                        }
                        recorder.startRecording();
                    }
                    long before = System.nanoTime();
                    int read = recorder.read(block, 0, block.length);
                    long afterRead = System.nanoTime();
                    if (read < 0) {
                        throw new IOException("microphone error " + read);
                    }
                    if (read > 0) {
                        send('A', block, read);
                    }
                    // A stalled microphone or link is heard as a gap: tell the PC's log which.
                    if (afterRead - before > 250_000_000L) {
                        note("microphone gave nothing for " + (afterRead - before) / 1_000_000 + " ms"
                                + (recorderCallMode ? " (speaker mode)" : ""));
                    } else if (System.nanoTime() - afterRead > 250_000_000L) {
                        note("sending to the PC waited " + (System.nanoTime() - afterRead) / 1_000_000 + " ms");
                    }
                }
            } catch (Exception e) {
                if (open) {
                    Log.w(TAG, "audio stopped", e);
                }
            } finally {
                if (recorder != null) {
                    stopQuietly(recorder);
                }
                if (canceller != null) {
                    canceller.release();
                }
                wifiLock.release();
                wakeLock.release();
                level = 0f;
                close();
            }
        }

        private void stopQuietly(AudioRecord recorder) {
            try {
                recorder.stop();
            } catch (IllegalStateException ignored) {
                // never started
            }
            recorder.release();
        }


        void close() {
            if (!open) {
                return;
            }
            open = false;
            closeQuietly(socket);
            if (session == this) {
                session = null;
                connected = false;
                pendingName = null;
                listening = false;
                updateRoute();
                changed();
            }
        }
    }

    // ------------------------------------------------- called by the activity

    /** Answer to "allow this computer?". */
    void answerPairing(boolean allow) {
        Session current = session;
        if (current == null || current.allowed) {
            return;
        }
        if (!allow) {
            current.close();
            return;
        }
        new Thread(() -> {
            try {
                current.grant();
            } catch (Exception e) {
                current.close();
            }
        }).start();
    }

    /** The Mute button: ask the PC, which owns the state and echoes it back. */
    void requestMute(boolean mute) {
        muted = mute;
        request("mute", mute);
    }

    /** A switch: "aec", "ns" or "gate". */
    void requestOption(String name, boolean value) {
        if ("aec".equals(name)) {
            aec = value;
        } else if ("ns".equals(name)) {
            ns = value;
        } else if ("gate".equals(name)) {
            gate = value;
        } else if ("listen".equals(name)) {
            listen = value;
        } else if ("ptt".equals(name)) {
            ptt = value;
        } else if ("threshold".equals(name)) {
            threshold = value;
        }
        request(name, value);
    }

    // ---------------------------------------------------------------- player

    /**
     * Plays the PC program's sound ('P' frames) as media, so Bluetooth
     * headphones stay in their good stereo mode rather than the "phone call"
     * one. A short cushion absorbs Wi-Fi hiccups; anything beyond 300 ms
     * is dropped so the delay never grows. The track is let go after a few
     * seconds without sound.
     */
    private final class Player implements Runnable {
        // Wi-Fi and the cable deliver in bursts: 60 ms of cushion ran dry
        // often enough to make the sound stumble.
        private static final int START_BLOCKS = 7;     // 140 ms gathered before playing
        private static final int MAX_BLOCKS = 25;      // 500 ms: older blocks are dropped
        private static final int KEEP_BLOCKS = 8;
        private final ArrayBlockingQueue<byte[]> queue = new ArrayBlockingQueue<>(64);
        private Thread thread;

        private final byte[] SILENCE = new byte[RATE * 4 / 50];   // 20 ms of stereo

        void offer(byte[] block) {
            if (!queue.offer(block)) {
                queue.poll();
                queue.offer(block);
            }
            wake();
        }

        /** Starts the player; in speaker mode it then keeps the call going. */
        void wake() {
            synchronized (this) {
                if (thread == null) {
                    thread = new Thread(this, "player");
                    thread.start();
                }
            }
        }

        @Override
        public void run() {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
            AudioTrack track = null;
            boolean trackCallMode = false;
            try {
                boolean buffering = true;
                long lastSound = System.nanoTime();
                while (running) {
                    if (track == null || trackCallMode != speakerMode) {
                        // Headphones: media, so Bluetooth stays in stereo. The
                        // phone's speaker: a "call", so the phone's echo
                        // canceller knows what it plays.
                        if (track != null) {
                            track.release();
                        }
                        trackCallMode = speakerMode;
                        track = newTrack(trackCallMode);
                        track.play();
                        seenUnderruns = 0;
                        if (trackCallMode) {
                            keepCallAlive();
                        }
                    }
                    if (trackCallMode) {
                        // The phone's speaker: the "call" must never run dry. An
                        // empty call track is paused by Android, which ends the
                        // call; the next sound starts a new one. Each switch
                        // re-routes the phone's audio and cut the microphone off
                        // for up to two seconds. Pauses are filled with silence.
                        // As below, a cushion is gathered before the sound plays.
                        byte[] block = null;
                        if (!buffering || queue.size() >= START_BLOCKS) {
                            buffering = false;
                            if (queue.size() > MAX_BLOCKS) {
                                while (queue.size() > KEEP_BLOCKS) {
                                    queue.poll();
                                }
                            }
                            block = queue.poll();
                            buffering = block == null;
                        }
                        // write() waits while the track is full: it sets the pace.
                        if (block == null) {
                            block = SILENCE;
                        }
                        track.write(block, 0, block.length);
                        lastSound = System.nanoTime();
                        int underruns = track.getUnderrunCount();
                        if (underruns != seenUnderruns) {
                            seenUnderruns = underruns;
                            note("the speaker ran dry (" + underruns + ")");
                        }
                        continue;
                    }
                    if (buffering && queue.size() < START_BLOCKS) {
                        if (System.nanoTime() - lastSound > 3_000_000_000L) {
                            return;                       // silence: give the track back
                        }
                        Thread.sleep(5);
                        continue;
                    }
                    buffering = false;
                    if (queue.size() > MAX_BLOCKS) {
                        while (queue.size() > KEEP_BLOCKS) {
                            queue.poll();
                        }
                    }
                    byte[] block = queue.poll(200, TimeUnit.MILLISECONDS);
                    if (block == null) {
                        buffering = true;                 // ran dry: gather a cushion again
                        continue;
                    }
                    lastSound = System.nanoTime();
                    track.write(block, 0, block.length);
                }
            } catch (Exception e) {
                Log.w(TAG, "player stopped", e);
            } finally {
                if (track != null) {
                    try {
                        track.stop();
                    } catch (IllegalStateException ignored) {
                        // never started
                    }
                    track.release();
                }
                synchronized (this) {
                    thread = null;
                }
            }
        }

        private int seenUnderruns;
        private Thread keeper;

        /**
         * A second, silent call track with half a second in hand. The sound
         * track is kept short for a small delay, so a busy moment can run it
         * dry; this one cannot, and the "call" (and the microphone with it)
         * goes on undisturbed.
         */
        private synchronized void keepCallAlive() {
            if (keeper != null) {
                return;
            }
            keeper = new Thread(() -> {
                Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
                AudioTrack silent = null;
                try {
                    silent = newTrack(true, RATE * 4 / 2);
                    silent.play();
                    while (running && speakerMode) {
                        silent.write(SILENCE, 0, SILENCE.length);
                    }
                } catch (Exception e) {
                    Log.w(TAG, "call keeper stopped", e);
                } finally {
                    if (silent != null) {
                        silent.release();
                    }
                    synchronized (Player.this) {
                        keeper = null;
                    }
                }
            }, "call-keeper");
            keeper.start();
        }

        private AudioTrack newTrack(boolean callMode) {
            return newTrack(callMode, callMode ? RATE * 4 * 6 / 100 : RATE * 4 / 5);
        }

        private AudioTrack newTrack(boolean callMode, int bytes) {
            int minimum = AudioTrack.getMinBufferSize(RATE, AudioFormat.CHANNEL_OUT_STEREO,
                    AudioFormat.ENCODING_PCM_16BIT);
            return new AudioTrack.Builder()
                    .setAudioAttributes(new AudioAttributes.Builder()
                            .setUsage(callMode ? AudioAttributes.USAGE_VOICE_COMMUNICATION
                                    : AudioAttributes.USAGE_MEDIA)
                            .setContentType(callMode ? AudioAttributes.CONTENT_TYPE_SPEECH
                                    : AudioAttributes.CONTENT_TYPE_MUSIC)
                            .build())
                    .setAudioFormat(new AudioFormat.Builder()
                            .setSampleRate(RATE)
                            .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                            .build())
                    // 200 ms; a call is fed silence non-stop, so a full
                    // buffer there is pure delay: 60 ms.
                    .setBufferSizeInBytes(Math.max(minimum, bytes))
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .build();
        }
    }

    private volatile long lastNote;

    /** A line for the PC's log about audio trouble here; at most one a second. */
    private void note(String text) {
        long now = System.nanoTime();
        if (now - lastNote < 1_000_000_000L) {
            return;
        }
        lastNote = now;
        Session current = session;
        if (current == null || !current.allowed) {
            return;
        }
        new Thread(() -> {
            try {
                current.send('C', new JSONObject().put("note", text).toString()
                        .getBytes(StandardCharsets.UTF_8), -1);
            } catch (Exception ignored) {
                // only a diagnostic
            }
        }).start();
    }

    private void request(String name, boolean value) {
        try {
            command(new JSONObject().put(name, value));
        } catch (org.json.JSONException ignored) {
            // cannot happen with a plain boolean
        }
    }

    /** Asks the PC for its programs with sound; the answer arrives as 'G'. */
    void requestApps() {
        request("list", true);
    }

    /** "Play this PC program in my headphones." */
    void chooseApp(String exe, String name) {
        boolean chosen = !exe.isEmpty();      // "" = no program: nothing to play here
        listenApp = name;
        listen = chosen;
        try {
            command(new JSONObject().put("app", exe).put("name", name).put("listen", chosen));
        } catch (org.json.JSONException ignored) {
            // plain strings
        }
    }

    /** "Pause the microphone only while this PC program plays"; "" = any sound. */
    /** The next key pressed on the PC becomes the push-to-talk key. */
    /**
     * The "sound" button. Off: the chosen PC program (the whole PC with none
     * chosen) goes silent, and the microphone with it. On: both come back.
     */
    void setSound(boolean on) {
        soundMuted = !on;
        if (!on) {
            muted = true;
        }
        request("sound", on);
    }

    /** The mic button is held during a pause: talk over the program meanwhile. */
    void setTalk(boolean talk) {
        if (talk) {
            gated = false;        // shown at once; the PC confirms
        }
        request("talk", talk);
    }

    void assignPttKey() {
        pttAssigning = true;
        try {
            command(new JSONObject().put("pttAssign", true));
        } catch (org.json.JSONException ignored) {
            // plain values
        }
    }

    void setThresholdDb(int db) {
        thresholdDb = db;
        try {
            command(new JSONObject().put("thresholdDb", db));
        } catch (org.json.JSONException ignored) {
            // plain values
        }
    }

    void chooseGateApp(String exe, String name) {
        gateApp = name;
        try {
            command(new JSONObject().put("gateApp", exe).put("gateName", name));
        } catch (org.json.JSONException ignored) {
            // plain strings
        }
    }

    private void command(JSONObject command) {
        Session current = session;
        if (current == null || !current.allowed) {
            return;
        }
        changed();
        new Thread(() -> {
            try {
                current.send('C', command.toString().getBytes(StandardCharsets.UTF_8), -1);
            } catch (Exception e) {
                current.close();
            }
        }).start();
    }

    // ---------------------------------------------------------------- helpers

    private SharedPreferences prefs() {
        return getSharedPreferences("phonemic", Context.MODE_PRIVATE);
    }

    /** This phone's id, sent to computers so they know which key to use. */
    private String phoneId() {
        String id = prefs().getString("phone_id", null);
        if (id == null) {
            id = randomHex(16);
            prefs().edit().putString("phone_id", id).remove("tokens").apply();   // old pairing scheme
        }
        return id;
    }

    private static final SecureRandom RANDOM = new SecureRandom();

    private static String randomHex(int bytes) {
        byte[] data = new byte[bytes];
        RANDOM.nextBytes(data);
        return hex(data);
    }

    private static String hex(byte[] data) {
        StringBuilder text = new StringBuilder(data.length * 2);
        for (byte b : data) {
            text.append(String.format("%02x", b & 0xff));
        }
        return text.toString();
    }

    /** HMAC-SHA256 of message under the hex key, as hex. */
    static String hmac(String key, String message) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(key.getBytes(StandardCharsets.US_ASCII), "HmacSHA256"));
        return hex(mac.doFinal(message.getBytes(StandardCharsets.UTF_8)));
    }

    private void changed() {
        if (running) {
            getSystemService(NotificationManager.class).notify(1, buildNotification());
        }
        Listener current = listener;
        if (current != null) {
            current.onChanged();
        }
    }

    private Notification buildNotification() {
        String text;
        if (pendingName != null) {
            text = "Компьютер «" + pendingName + "» просит доступ";
        } else if (!connected) {
            text = "Ждёт компьютер";
        } else if (muted) {
            text = "Микрофон выключен";
        } else {
            text = "Передаёт звук на «" + pcName + "»";
        }
        int flags = PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT;
        PendingIntent open = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class), flags);
        PendingIntent stop = PendingIntent.getService(this, 1,
                new Intent(this, MicService.class).setAction(ACTION_STOP), flags);
        return new Notification.Builder(this, CHANNEL)
                .setSmallIcon(connected && !muted ? R.drawable.ic_mic : R.drawable.ic_mic_off)
                .setContentTitle("Микрофон для ПК")
                .setContentText(text)
                .setContentIntent(open)
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null, "Остановить", stop).build())
                .build();
    }

    private static void closeQuietly(java.io.Closeable closeable) {
        if (closeable != null) {
            try {
                closeable.close();
            } catch (IOException ignored) {
                // already closed
            }
        }
    }
}
