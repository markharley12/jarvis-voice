#!/usr/bin/env python3
"""Make the spoken test audio for the integration tests (16 kHz mono WAVs).

    python3 tools/make_test_audio.py [OUT_DIR]      # default ~/.cache/jarvis-voice-tests

Speech is synthesised by piper, so no one's real voice is in the repo, and the
audio is generated rather than committed (the voice model has its own
licence). Needs piper, a piper voice, numpy and scipy:
    PIPER=/path/to/piper PIPER_VOICE=/path/to/voice.onnx python3 tools/make_test_audio.py
"""
import os
import subprocess
import sys
import wave

import numpy as np
from scipy.signal import resample_poly

HOME = os.path.expanduser("~")
PIPER = os.environ.get("PIPER", os.path.join(HOME, ".local", "piper", "piper"))
VOICE = os.environ.get("PIPER_VOICE", os.path.join(HOME, ".local", "piper-voices", "en_GB-alan-medium.onnx"))
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HOME, ".cache", "jarvis-voice-tests")
RATE = 16000

PHRASES = {
    "hey_jarvis": "Hey Jarvis.",
    "weather": "Hey, what's the weather like this afternoon?",
    "git": "Can you check the git status of the notes repo for me please?",
    "chicken": "I'll have the chicken and a glass of water, thanks.",
    "jam": "Jar of jam, service is on, have this.",
    "yes": "Yes, go ahead.",
}


def speech(key):
    raw = os.path.join(OUT, key + ".raw.wav")
    if not os.path.exists(raw):
        subprocess.run([PIPER, "-m", VOICE, "-f", raw], input=PHRASES[key].encode(), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with wave.open(raw) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(float)
        rate = w.getframerate()
    y = resample_poly(x, RATE, rate)
    idx = np.where(np.abs(y) > 200)[0]
    return y[idx[0]:idx[-1]]


def gap(s, seed=0):
    return np.random.default_rng(seed).normal(0, 30, int(RATE * s))


def room(x, tail_s=0.5, level=0.5, seed=14):
    """A plain room echo: decaying noise as the impulse response."""
    n = int(RATE * tail_s)
    ir = np.random.default_rng(seed).normal(0, 1, n) * np.exp(-np.arange(n) / (RATE * tail_s / 5))
    ir = ir / np.sqrt((ir ** 2).sum()) * level
    ir[0] = 1.0
    return np.convolve(x, ir)[:len(x)]


def car(s, level=0.05, seed=20):
    """Road noise at the level measured in a car (25 Sep 2026: 0.02-0.1 RMS
    per 100 ms, typically ~0.05). Mostly low rumble (brown noise, low-passed),
    some broadband hiss, and a slow swell, because it's the loud moments of real
    noise that a loudness rule mistakes for speech. Returned in int16 units."""
    from scipy.signal import butter, lfilter
    rng = np.random.default_rng(seed)
    n = int(RATE * s)
    rumble = lfilter(*butter(2, 400 / (RATE / 2)), np.cumsum(rng.normal(0, 1, n)))
    rumble = lfilter(*butter(1, 30 / (RATE / 2), "high"), rumble)
    rumble /= rumble.std()
    hiss = lfilter(*butter(2, [300 / (RATE / 2), 4000 / (RATE / 2)], "band"), rng.normal(0, 1, n))
    hiss /= hiss.std()
    t = np.arange(n) / RATE
    swell = 1 + 0.15 * np.sin(2 * np.pi * t / 3.7 + seed) + 0.08 * np.sin(2 * np.pi * t / 1.3)
    z = (rumble + 0.3 * hiss) * swell
    return z / z.std() * level * 32768


def scale_to(parts, speech_rms):
    """Scale so that loud 100 ms frames (the speech) sit at about speech_rms."""
    z = np.concatenate(parts)
    fr = z[:len(z) // 1600 * 1600].reshape(-1, 1600)
    r = np.sqrt((fr ** 2).mean(1)) / 32768
    k = speech_rms / np.percentile(r, 80)
    return [p * k for p in parts]


def write(name, parts):
    z = np.concatenate(parts)
    with wave.open(os.path.join(OUT, name + ".wav"), "wb") as o:
        o.setnchannels(1); o.setsampwidth(2); o.setframerate(RATE)
        o.writeframes(np.clip(z, -32768, 32767).astype(np.int16).tobytes())
    print("%-14s %5.1fs" % (name, len(z) / RATE))


def main():
    os.makedirs(OUT, exist_ok=True)
    talk = [speech("git"), gap(0.1, 1), speech("chicken"), gap(0.1, 2), speech("weather")]
    write("wake-talk-on", [gap(2), speech("hey_jarvis"), gap(0.15)] + talk + [gap(4)])
    write("wake-silence", [gap(2), speech("hey_jarvis"), gap(10)])
    write("no-wake", [gap(1)] + talk + [gap(0.5), speech("jam"), gap(3)])
    write("wake-yes", [gap(2), speech("hey_jarvis"), gap(0.4), speech("yes"), gap(4)])
    # At the level the app's mic really gives (Pixel 7 Pro, 24 Sep 2026: speech
    # 0.005-0.017 RMS per 100 ms). The loud piper audio above hid a threshold
    # that cut real messages off mid-sentence.
    quiet = [gap(2, 3) * 0.3, speech("hey_jarvis"), gap(0.15, 4) * 0.3] + talk + [gap(4, 5) * 0.3]
    write("quiet-talk-on", [p * 1.0 for p in scale_to(quiet, 0.010)])
    # Soft chatter first (no wake word), then "Hey Jarvis" and a long soft
    # message: the chatter is what crept the old noise floor up (24 Sep).
    chatter = [gap(1, 6) * 0.3, speech("chicken"), gap(0.4, 7) * 0.3, speech("weather"), gap(0.3, 8) * 0.3, speech("jam"),
               gap(1.0, 9) * 0.3, speech("hey_jarvis"), gap(0.2, 10) * 0.3,
               speech("git"), gap(0.3, 11) * 0.3, speech("chicken"), gap(0.3, 12) * 0.3, speech("weather"), gap(5, 13) * 0.3]
    # With a room's echo: real recordings have no clean silence between words,
    # and that soft in-between sound is exactly what crept the floor up.
    write("chatter-then-wake", scale_to([room(np.concatenate(chatter))], 0.008))
    write("double-wake", [gap(2), speech("hey_jarvis"), gap(0.15), speech("git"), gap(3),
                          speech("hey_jarvis"), gap(0.3), speech("weather"), gap(4)])
    # In the car (25 Sep 2026): speech only ~2x the road noise, so the loudness
    # rule heard most words as silence and cut 7 of 20 messages off. The first
    # 1.5s is the noise before speaking; the message ends at 1.5s + speech.
    words = [speech("git"), gap(0.35, 21), speech("chicken"), gap(0.35, 22), speech("weather")]
    voice = np.concatenate(scale_to(words, 0.07))
    lead, tail = int(RATE * 1.5), int(RATE * 5)
    road = car((len(voice) + lead + tail) / RATE)
    road[lead:lead + len(voice)] += voice
    write("car-talk", [road])
    with open(os.path.join(OUT, "car-talk.txt"), "w") as f:
        f.write("%.2f %.2f\n" % (lead / RATE, (lead + len(voice)) / RATE))   # speech start, end (s)
    write("car-noise", [car(12, seed=23)])


if __name__ == "__main__":
    main()
