"""Neural echo cancellation: DTLN-aec run on the numpy interpreter.

DTLN-aec (Nils L. Westhausen, University of Oldenburg; MIT license; models in
models/dtln_aec/) was trained for the Microsoft AEC Challenge on thousands of
rooms and devices. Unlike a linear filter it also removes echo that the
speakers have distorted or that sound "enhancements" have reshaped, which is
what leaks through on laptops.

It works at 16 kHz in 32 ms blocks with an 8 ms step:
  stage 1  mask on the microphone spectrum, computed from the microphone and
           speaker spectra (removes most of the echo),
  stage 2  a learned transform of the result and the speaker signal in the
           time domain (removes what is left).
This class wraps it for the program's 48 kHz, 10 ms blocks: it resamples in
both directions, buffers to the 8 ms step and delays the output by ~42 ms.
"""
import os

import numpy as np

import tflite_numpy

HERE = os.path.dirname(os.path.abspath(__file__))
MODELS = os.path.join(HERE, "models", "dtln_aec")
BLOCK, SHIFT = 512, 128            # DTLN block and step at 16 kHz
QUIET = 10 ** (-66 / 20)           # speakers below this count as silent
REST_AFTER = BLOCK // SHIFT + 40   # steps of silence before the network rests (~350 ms of echo tail)


def _lowpass(taps=96, cutoff=0.9 / 3):
    """Windowed-sinc low-pass for 48 kHz <-> 16 kHz (cutoff as a share of 24 kHz)."""
    n = np.arange(taps) - (taps - 1) / 2
    h = cutoff * np.sinc(cutoff * n) * np.kaiser(taps, 8.0)
    return h / h.sum()


class _Down:
    """48 kHz -> 16 kHz, streaming."""

    def __init__(self, h):
        self.h = h
        self.hist = np.zeros(len(h) - 1)
        self.phase = 0

    def __call__(self, x):
        data = np.concatenate([self.hist, x])
        self.hist = data[-(len(self.h) - 1):]
        y = np.convolve(data, self.h, mode="valid")
        out = y[self.phase::3]
        self.phase = (self.phase - len(y)) % 3
        return out


class _Up:
    """16 kHz -> 48 kHz, streaming (zero-stuffing and the same low-pass)."""

    def __init__(self, h):
        self.h = 3.0 * h
        self.hist = np.zeros(len(h) - 1)

    def __call__(self, x):
        stuffed = np.zeros(3 * len(x))
        stuffed[::3] = x
        data = np.concatenate([self.hist, stuffed])
        self.hist = data[-(len(self.h) - 1):]
        return np.convolve(data, self.h, mode="valid")


class DtlnAec:
    """One call per 10 ms block at 48 kHz: process(mic, speakers) -> cleaned."""

    def __init__(self, size=256):
        self.m1 = tflite_numpy.Interpreter(os.path.join(MODELS, f"dtln_aec_{size}_1.tflite"))
        self.m2 = tflite_numpy.Interpreter(os.path.join(MODELS, f"dtln_aec_{size}_2.tflite"))
        self.s1 = np.zeros(self.m1.tensors[self.m1.inputs[1]][1], np.float32)
        self.s2 = np.zeros(self.m2.tensors[self.m2.inputs[1]][1], np.float32)
        h = _lowpass()
        self.down_mic, self.down_far, self.up = _Down(h), _Down(h), _Up(h)
        self.mic16 = np.zeros(0)
        self.far16 = np.zeros(0)
        self.in_mic = np.zeros(BLOCK, np.float32)
        self.in_far = np.zeros(BLOCK, np.float32)
        self.out_buf = np.zeros(BLOCK, np.float32)
        self.out16 = np.zeros(SHIFT)                  # primes the output FIFO
        self.rng = np.random.default_rng(1)
        self.quiet_steps = 0

    def _step(self, mic, far):
        """One DTLN step on SHIFT new samples of each signal (16 kHz, -1..1)."""
        # Silent speakers leave no echo to remove: the network rests and the
        # microphone passes as it is. The network streams ~40 MB of weights
        # per step, which crowds games and other programs out of the CPU cache.
        self.quiet_steps = 0 if np.abs(far).max() > QUIET else self.quiet_steps + 1
        # A trace of noise (-100 dBFS, inaudible) keeps digital silence from
        # driving the network into denormal numbers, which the CPU computes
        # dozens of times slower.
        mic = mic + self.rng.normal(0.0, 1e-5, SHIFT)
        far = far + self.rng.normal(0.0, 1e-5, SHIFT)
        self.in_mic = np.concatenate([self.in_mic[SHIFT:], mic]).astype(np.float32)
        self.in_far = np.concatenate([self.in_far[SHIFT:], far]).astype(np.float32)
        if self.quiet_steps > REST_AFTER:
            # Overlap-add sums each sample from BLOCK // SHIFT blocks.
            block = self.in_mic * (SHIFT / BLOCK)
        else:
            mic_fft = np.fft.rfft(self.in_mic)
            far_mag = np.abs(np.fft.rfft(self.in_far)).astype(np.float32).reshape(1, 1, -1)
            mic_mag = np.abs(mic_fft).astype(np.float32).reshape(1, 1, -1)
            mask, self.s1 = self.m1.run({0: mic_mag, 1: self.s1, 2: far_mag})
            estimate = np.fft.irfft(mic_fft * mask.reshape(-1)).astype(np.float32).reshape(1, 1, -1)
            block, self.s2 = self.m2.run({0: estimate, 1: self.s2,
                                          2: self.in_far.reshape(1, 1, -1)})
            for states in (self.s1, self.s2):      # the same for the memory of the network
                states[np.abs(states) < 1e-20] = 0.0
        self.out_buf = np.concatenate([self.out_buf[SHIFT:], np.zeros(SHIFT, np.float32)])
        self.out_buf += block.reshape(-1)
        return self.out_buf[:SHIFT].copy()

    def process(self, near, far):
        """near, far: int16 blocks at 48 kHz. Returns float64 at 48 kHz (int16 scale)."""
        self.mic16 = np.concatenate([self.mic16, self.down_mic(near / 32768.0)])
        self.far16 = np.concatenate([self.far16, self.down_far(far / 32768.0)])
        produced = [self.out16]
        while len(self.mic16) >= SHIFT and len(self.far16) >= SHIFT:
            produced.append(self._step(self.mic16[:SHIFT], self.far16[:SHIFT]))
            self.mic16, self.far16 = self.mic16[SHIFT:], self.far16[SHIFT:]
        self.out16 = np.concatenate(produced)
        need = len(near) // 3
        chunk, self.out16 = self.out16[:need], self.out16[need:]
        if len(chunk) < need:
            chunk = np.concatenate([chunk, np.zeros(need - len(chunk))])
        return self.up(chunk) * 32768.0
