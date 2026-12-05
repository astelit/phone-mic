"""Echo cancellation and noise suppression in plain numpy.

Replaces the WebRTC module from the livekit package, whose native DLL is
unsigned and is blocked by Windows Smart App Control. numpy is allowed.

Processing chain for every 10 ms block (480 samples at 48 kHz):

  1. Linear echo canceller: a partitioned-block frequency-domain adaptive
     filter (overlap-save, NLMS). It learns the path from the speaker signal
     to the microphone - room, speakers, phone - and subtracts the predicted
     echo. Covers TAIL_MS of echo. Adaptation is normalised per frequency bin
     and the error is clipped, so a voice in the room (double talk) cannot
     knock the learned path off.
  2. Residual echo suppressor: what the linear filter misses (non-linear
     speakers, a path that just changed) still resembles the echo estimate.
     Each frequency bin is attenuated by how much of it can be explained by
     the echo estimate. While only the speakers play, this removes the rest.
  3. Noise suppressor: a slowly tracked noise floor is subtracted per bin.

Steps 2 and 3 run in a short-time Fourier transform with 50 % overlap
(sqrt-Hann windows), which delays the output by one block.
"""
import collections
import logging
import math
import time

import numpy as np

log = logging.getLogger("phone-mic")

RATE = 48000
FRAME = RATE // 100                 # 10 ms


class EchoCanceller:
    TAIL_MS = 200                   # length of echo the linear filter can model
    STEP = 0.45                     # NLMS step size
    CLIP = 1.5                      # error clipped to this many times the far-end magnitude
    FAR_FLOOR_DB = -65              # far-end quieter than this does not train the filter

    def __init__(self):
        n = FRAME
        self.n = n
        self.parts = max(1, int(round(self.TAIL_MS / 10)))
        bins = n + 1
        self.x_prev = np.zeros(n)
        self.X = np.zeros((self.parts, bins), complex)     # recent far-end spectra, newest first
        self.W = np.zeros((self.parts, bins), complex)     # the learned echo path
        self.px = np.zeros(bins)                           # smoothed far-end power per bin
        self.far_floor = (2 * n) * (32768.0 * 10 ** (self.FAR_FLOOR_DB / 20)) ** 2
        self.part_energy = np.zeros(self.parts)            # slowly averaged |W|^2 per partition
        self.delay = 4

    def delay_blocks(self):
        """Where the learned echo path is strongest, in blocks. Changes only
        when another place is clearly stronger for a while."""
        best = int(np.argmax(self.part_energy))
        if self.part_energy[best] > 1.5 * self.part_energy[self.delay]:
            self.delay = best
        return self.delay

    def process(self, near, far):
        """near, far: float arrays of one block. Returns (error, echo estimate)."""
        n = self.n
        spectrum = np.fft.rfft(np.concatenate([self.x_prev, far]))
        self.x_prev = far
        self.X = np.roll(self.X, 1, axis=0)
        self.X[0] = spectrum

        echo = np.fft.irfft((self.W * self.X).sum(axis=0))[n:]
        error = near - echo

        power = np.abs(spectrum) ** 2
        self.px = 0.9 * self.px + 0.1 * power
        if float(np.mean(self.px)) > self.far_floor:
            E = np.fft.rfft(np.concatenate([np.zeros(n), error]))
            # Clip the error so loud near-end speech cannot drag the filter.
            limit = self.CLIP * np.sqrt(np.maximum(self.px, power)) + 1e-9
            magnitude = np.abs(E)
            E = np.where(magnitude > limit, E * (limit / (magnitude + 1e-12)), E)
            # Exact normalisation: the power of everything the filter looks at.
            # (A smoothed estimate lags at the start of each word and lets the
            # filter take oversized steps, which slowly wrecks it.)
            regressor = np.sum(np.abs(self.X) ** 2, axis=0)
            normalised = E / (regressor + self.far_floor)
            gradient = np.fft.irfft(np.conj(self.X) * normalised, axis=1)
            gradient[:, n:] = 0.0                          # keep the filter causal and short
            self.W += self.STEP * np.fft.rfft(gradient, axis=1)
            self.part_energy = 0.995 * self.part_energy + 0.005 * np.sum(np.abs(self.W) ** 2, axis=1)
        return error, echo


class Suppressor:
    """Residual echo and noise suppression in one STFT stage.

    Residual echo is estimated from power, not waveform (like WebRTC AEC3).
    Laptops often process the speaker signal after the point Windows lets us
    record it (compressors, "enhancements"), so the echo in the microphone
    is not a linear copy of the reference, especially above 1 kHz, and a
    linear filter cannot remove it. Its power still follows the reference:

      delay     found by correlating the loudness envelopes of the speaker
                signal and the microphone over the last seconds;
      path gain per frequency bin, the share of the speaker power that
                reaches the microphone. Tracked as a lower envelope: it
                falls at once and rises slowly, so a voice in the room
                (which only adds power) does not inflate it;
      echo      path gain x speaker power around the delay, with a decaying
                tail for the room's reverberation.

    Each bin is then attenuated by how much of it the expected echo explains,
    with a safety margin. A voice louder than the expected echo passes.
    """

    # Tuned on a recording from the real room (speakers + phone): with these
    # values echo alone is cut to silence in 38 of 40 seconds, while a voice
    # talking over the speakers at the same level loses about 5 dB.
    ECHO_OVER = 8.0                 # safety margin on the expected echo (9 dB)
    REVERB = 0.85                   # per block: how slowly the echo tail fades (~60 ms)
    LEARN_RATE = 0.02               # path gain averaging (~0.5 s)
    WARMUP = 150                    # blocks (1.5 s) during which the gain is always learned
    DOUBLE_TALK = 4.0               # block 6 dB louder than the echo explains: someone talks
    NOISE_OVER = 1.6                # over-subtraction of the noise floor
    GAIN_FLOOR = 0.003              # -50 dB
    HIGHPASS_BINS = 1               # only the DC bin: wider cuts touch a low voice
    MIN_WINDOW = 40                 # blocks per minimum-tracking window (0.4 s)
    MIN_WINDOWS = 4                 # windows remembered (1.6 s)
    MIN_BIAS = 2.0                  # the minimum underestimates the mean noise level
    FAR_ACTIVE_DB = -65             # speakers quieter than this in a bin: nothing to learn there
    HISTORY = 30                    # far-end spectra kept (300 ms of possible delay)
    ENVELOPE_BAND = (6, 60)         # bins 300 Hz .. 3 kHz for the delay search

    def __init__(self, select_mic=True):
        n = FRAME
        self.n = n
        # Fall back to the raw microphone where the canceller made a bin
        # louder. Only for the linear canceller; the neural one is not aligned
        # sample for sample with the microphone, and mixing would comb.
        self.select_mic = select_mic
        self.window = np.sqrt(np.hanning(2 * n + 1)[:-1])      # sqrt-Hann, perfect overlap-add
        bins = n + 1
        self.prev = {"e": np.zeros(n), "d": np.zeros(n), "x": np.zeros(n)}
        self.tail = np.zeros(n)
        self.far_power = np.zeros((self.HISTORY, bins))          # |X|^2, newest first
        self.far_env = np.zeros(self.HISTORY)                    # loudness envelope history
        self.env_corr = np.zeros(self.HISTORY)
        self.env_mean = {"x": 0.0, "d": 0.0}
        self.delay = 4
        self.path_gain = np.full(bins, 0.5)
        self.pe_avg = np.zeros(bins)
        self.echo_avg = np.zeros(bins)
        self.double_talk = False
        self.echo_env = np.zeros(bins)
        self.pe = np.full(bins, 1e-3)
        self.se = np.zeros(bins)
        self.sd = np.zeros(bins)
        self.noise = np.zeros(bins)
        self.window_min = np.full(bins, np.inf)
        self.minima = [np.full(bins, np.inf)]
        self.gain = np.ones(bins)
        self.frames = 0
        self.echo_share = 0.0
        self.bin_floor = (32768.0 * 10 ** (self.FAR_ACTIVE_DB / 20)) ** 2 * n

    def _spectrum(self, key, block):
        frame = np.concatenate([self.prev[key], block])
        self.prev[key] = block
        return np.fft.rfft(frame * self.window)

    def _track_delay(self, mic_power):
        """Correlate loudness envelopes (log band energy) of mic and speakers."""
        lo, hi = self.ENVELOPE_BAND
        d_env = math.log10(float(np.sum(mic_power[lo:hi])) + 1.0)
        x_env = math.log10(float(np.sum(self.far_power[0, lo:hi])) + 1.0)
        self.far_env = np.roll(self.far_env, 1)
        self.far_env[0] = x_env
        for key, value in (("x", x_env), ("d", d_env)):
            self.env_mean[key] = 0.998 * self.env_mean[key] + 0.002 * value
        self.env_corr = 0.998 * self.env_corr + 0.002 * (
            (d_env - self.env_mean["d"]) * (self.far_env - self.env_mean["x"]))
        best = int(np.argmax(self.env_corr))
        if self.frames > 100 and self.env_corr[best] > 1.3 * self.env_corr[self.delay]:
            self.delay = best

    def process(self, error, near, far, cancel_echo, reduce_noise):
        E = self._spectrum("e", error)
        D = self._spectrum("d", near)
        X = self._spectrum("x", far)
        self.far_power = np.roll(self.far_power, 1, axis=0)
        self.far_power[0] = np.abs(X) ** 2
        self.frames += 1

        # Where the linear filter made things worse (it can, in a room it
        # cannot model or while someone talks), take the microphone instead.
        pd_now = np.abs(D) ** 2
        pe_now = np.abs(E) ** 2
        self.se = 0.7 * self.se + 0.3 * pe_now
        self.sd = 0.7 * self.sd + 0.3 * pd_now
        use_mic = (self.se > self.sd) if self.select_mic else np.zeros(len(self.se), bool)
        E = np.where(use_mic, D, E)
        pe_now = np.where(use_mic, pd_now, pe_now)
        self.pe = 0.6 * self.pe + 0.4 * pe_now
        gain = np.ones_like(self.pe)

        if cancel_echo:
            self._track_delay(np.abs(D) ** 2)
            d = self.delay
            near_far = self.far_power[max(d - 1, 0):min(d + 2, self.HISTORY)].max(axis=0)
            # Smooth across neighbouring bins: the echo is not that sharp.
            near_far = np.convolve(near_far, np.ones(3) / 3, mode="same")
            self.echo_env = np.maximum(near_far, self.REVERB * self.echo_env)

            # Path gain: long-term average of output power over speaker power,
            # learned only while the block looks like echo alone. A voice in
            # the room makes the block much louder than the echo can explain;
            # such blocks are left out, so the voice does not inflate the gain.
            active = self.echo_env > self.bin_floor
            expected = self.path_gain * self.echo_env
            explained = float(np.sum(self.pe[active])) / (float(np.sum(expected[active])) + 1e-9)
            learning = active.sum() > 20 and (self.frames < self.WARMUP or explained < self.DOUBLE_TALK)
            if learning:
                rate = self.LEARN_RATE
                self.pe_avg = np.where(active, (1 - rate) * self.pe_avg + rate * self.pe, self.pe_avg)
                self.echo_avg = np.where(active, (1 - rate) * self.echo_avg + rate * self.echo_env,
                                         self.echo_avg)
                self.path_gain = np.minimum(self.pe_avg / (self.echo_avg + 1e-9), 4.0)
                expected = self.path_gain * self.echo_env
            self.double_talk = not learning
            gain = np.minimum(gain, 1.0 - self.ECHO_OVER * expected / (self.pe + 1e-9))
            self.echo_share = float(np.sum(np.minimum(expected, self.pe)) / (np.sum(self.pe) + 1e-9))

        # Noise floor by minimum statistics: the lowest smoothed level per bin
        # over the last ~1.6 s. Speech always has short pauses, so the floor
        # finds the noise and never climbs up to the voice.
        self.window_min = np.minimum(self.window_min, self.pe)
        if self.frames % self.MIN_WINDOW == 0:
            self.minima.append(self.window_min)
            self.minima = self.minima[-self.MIN_WINDOWS:]
            self.window_min = self.pe.copy()
        self.noise = self.MIN_BIAS * np.minimum(np.min(self.minima, axis=0), self.window_min)
        if reduce_noise:
            gain = np.minimum(gain, 1.0 - self.NOISE_OVER * self.noise / (self.pe + 1e-9))

        gain = np.clip(gain, self.GAIN_FLOOR, 1.0)
        # Open fast for speech, close a little slower: fewer warbling artefacts.
        self.gain = np.where(gain > self.gain, 0.8 * gain + 0.2 * self.gain,
                             0.5 * gain + 0.5 * self.gain)
        out_spectrum = E * self.gain
        out_spectrum[:self.HIGHPASS_BINS] = 0.0
        frame = np.fft.irfft(out_spectrum) * self.window
        out = frame[:self.n] + self.tail
        self.tail = frame[self.n:]
        return out


class AudioProcessor:
    """One call per 10 ms block.

    With echo cancellation on, the main work is done by the DTLN-aec neural
    network (dtln_aec.py), which also removes echo that the laptop speakers
    have distorted. The power-based suppressor above then clears what is left,
    and the noise floor. Should the network be unavailable, the linear
    canceller takes its place.

    Tested on recordings from the real room (scratchpad tools dtln_eval.py,
    music_dt.py): with the speech-only filter, loud music leaked in 8 of 44 s
    (linear canceller: 17), assistant speech in 2 of 40 s (was 12); a voice
    talking over the speakers keeps -1.2..-1.7 dB (was -7..-8 dB).
    """

    NEURAL_SIZE = 512               # network size; smaller ones are used if the PC is too slow
    NEURAL_ECHO_OVER = 25.0         # suppressor margin on what the network leaves
    NEURAL_DELAY = 4                # blocks the network delays its output
    SLOW_MS = 7.0                   # average time per block that counts as too slow

    def __init__(self, echo_cancellation=True, noise_suppression=True, neural=True):
        self.aec = echo_cancellation
        self.ns = noise_suppression
        self.canceller = EchoCanceller()
        self.neural = None
        self.neural_size = 0
        if neural:
            self._load_neural(self.NEURAL_SIZE)
        self.suppressor = self._new_suppressor()
        self.held = collections.deque([np.zeros(FRAME)] * self.NEURAL_DELAY)
        self.cost_ms = 0.0

    def _load_neural(self, size):
        try:
            import dtln_aec
            self.neural = dtln_aec.DtlnAec(size)
            self.neural_size = size
            log.info("echo cancellation: DTLN-aec %d", size)
        except Exception:
            log.exception("neural echo cancellation unavailable; using the linear canceller")
            self.neural = None

    def _new_suppressor(self):
        suppressor = Suppressor(select_mic=self.neural is None)
        if self.neural is not None:
            suppressor.ECHO_OVER = self.NEURAL_ECHO_OVER
        return suppressor

    def process(self, near, far):
        """near, far: int16 blocks of FRAME samples. Returns an int16 block."""
        start = time.perf_counter()
        near_f = near.astype(np.float64)
        far_f = far.astype(np.float64)
        if self.aec and self.neural is not None:
            error = self.neural.process(near, far)
            # The suppressor compares with the microphone: give it the
            # microphone as late as the network's output.
            self.held.append(near_f)
            near_f = self.held.popleft()
        elif self.aec:
            error, _ = self.canceller.process(near_f, far_f)
        else:
            error = near_f
        out = self.suppressor.process(error, near_f, far_f, self.aec, self.ns)

        # A PC too slow for the larger network would make the sound stutter.
        self.cost_ms = 0.995 * self.cost_ms + 0.005 * (time.perf_counter() - start) * 1000
        if self.neural is not None and self.neural_size > 128 and self.cost_ms > self.SLOW_MS:
            log.warning("processing takes %.1f ms per 10 ms block; switching to a smaller network",
                        self.cost_ms)
            self._load_neural(self.neural_size // 2)
            self.suppressor = self._new_suppressor()
            self.cost_ms = 0.0
        return np.clip(np.round(out), -32768, 32767).astype(np.int16)
