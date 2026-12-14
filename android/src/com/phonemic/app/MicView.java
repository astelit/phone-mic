package com.phonemic.app;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.drawable.Drawable;
import android.view.View;

/**
 * The round microphone button. While it is live it breathes with the voice:
 * two soft rings swell around it and the button itself grows a little, driven
 * by the loudness the service measures on the microphone.
 */
public class MicView extends View {
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Drawable micOn;
    private final Drawable micOff;
    private final float density;

    private int color = 0xFF5B6472;
    private boolean live;       // green and listening: the only state that animates
    private boolean crossed;    // show the crossed-out microphone
    private boolean dimmed;     // nothing to press
    private boolean animating;
    private float shown;        // smoothed loudness, 0..1

    public MicView(Context context) {
        super(context);
        density = getResources().getDisplayMetrics().density;
        micOn = context.getDrawable(R.drawable.ic_mic).mutate();
        micOff = context.getDrawable(R.drawable.ic_mic_off).mutate();
    }

    void setState(int color, boolean live, boolean crossed, boolean dimmed) {
        this.color = color;
        this.live = live;
        this.crossed = crossed;
        this.dimmed = dimmed;
        invalidate();
    }

    /** Runs the animation only while the screen is showing. */
    void setAnimating(boolean animating) {
        this.animating = animating;
        if (animating) {
            postInvalidateOnAnimation();
        }
    }

    @Override
    protected void onDraw(Canvas canvas) {
        MicService service = MicService.instance;
        float target = live && service != null ? service.level : 0f;
        // Rise quickly with the voice, fall back gently.
        shown += (target - shown) * (target > shown ? 0.7f : 0.3f);

        float cx = getWidth() / 2f;
        float cy = getHeight() / 2f;
        // Drawn for a 300 dp square; a smaller view (the phone on its side)
        // gets everything scaled down, glow included.
        float unit = Math.min(getWidth(), getHeight()) / 300f;
        float base = 105 * unit;
        float radius = base * (1f + 0.05f * shown);
        int rgb = color & 0x00FFFFFF;

        if (shown > 0.02f) {
            paint.setStyle(Paint.Style.FILL);
            paint.setColor(rgb | ((int) (40 * shown) << 24));
            canvas.drawCircle(cx, cy, radius + (10 + 30 * shown) * unit, paint);
            paint.setColor(rgb | ((int) (70 * shown) << 24));
            canvas.drawCircle(cx, cy, radius + (4 + 14 * shown) * unit, paint);
        }

        int alpha = dimmed ? 150 : 255;
        paint.setStyle(Paint.Style.FILL);
        paint.setColor(0xFF141922);
        canvas.drawCircle(cx, cy, radius, paint);
        paint.setColor(rgb | ((int) (0x29 + 0x30 * shown) << 24));
        canvas.drawCircle(cx, cy, radius, paint);
        paint.setStyle(Paint.Style.STROKE);
        paint.setStrokeWidth(3 * density);
        paint.setColor(rgb | (alpha << 24));
        canvas.drawCircle(cx, cy, radius - 1.5f * density, paint);

        Drawable icon = crossed ? micOff : micOn;
        int half = Math.round(49 * unit * (1f + 0.05f * shown));
        icon.setBounds((int) cx - half, (int) cy - half, (int) cx + half, (int) cy + half);
        icon.setTint(rgb | 0xFF000000);
        icon.setAlpha(alpha);
        icon.draw(canvas);

        // Keep drawing only while something moves. Redrawing every frame for
        // nothing kept a CPU core busy and made the audio stream stutter; the
        // service wakes the view again when a new loudness value arrives.
        if (animating && (target > 0.005f || shown > 0.005f)) {
            postInvalidateDelayed(33);      // 30 frames a second is plenty here
        } else {
            shown = 0f;
        }
    }
}
