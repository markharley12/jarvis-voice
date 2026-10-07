#!/usr/bin/env python3
"""Wake-word detector for the voice agent (Jarvis), run as a child process.

voice_agent_server.py is stdlib-only and runs on the system python, while
openWakeWord needs numpy and onnxruntime. So the detector lives here, in its
own venv (~/.venvs/wakeword), and the server talks to it over stdin/stdout:

    request   1 byte kind + 4 byte big-endian length + payload
                kind b"A": 16 kHz mono signed 16-bit little-endian PCM
                kind b"R": reset (a new stretch of sound; payload empty)
    reply     one JSON line per request: {"score": 0.93, "frames": 12}

The score is the highest the model gave any 80 ms frame in that request. The
server decides what counts as a hit, so the threshold can change without
restarting this.

Setup (once):
    python3 -m venv ~/.venvs/wakeword
    ~/.venvs/wakeword/bin/python3 -m pip install --no-deps openwakeword
    ~/.venvs/wakeword/bin/python3 -m pip install onnxruntime numpy scipy tqdm requests scikit-learn
    ~/.venvs/wakeword/bin/python3 -c "import openwakeword.utils as u; u.download_models(model_names=['hey_jarvis'])"

--no-deps because openwakeword pins tflite-runtime on Linux, which has no
wheel for Python 3.14; the ONNX models are used instead.

Test it on a wav without the server:
    ~/.venvs/wakeword/bin/python3 Scripts/wake_word_worker.py --file clip.wav
"""
import json
import os
import struct
import sys
import wave

MODEL = os.environ.get("WAKE_WORD_MODEL", "hey_jarvis")
FRAME = 1280                  # 80 ms at 16 kHz, what openWakeWord predicts on


def load_model():
    import numpy as np                       # noqa: F401  (fail here, clearly)
    from openwakeword.model import Model
    return Model(wakeword_models=[MODEL], inference_framework="onnx")


def score(model, pcm, carry):
    """Feed PCM through the model 80 ms at a time; return (max score, frames, carry).

    carry is the tail shorter than one frame, kept for the next request."""
    import numpy as np
    data = carry + pcm
    usable = len(data) - len(data) % (FRAME * 2)
    best, frames = 0.0, 0
    for off in range(0, usable, FRAME * 2):
        frame = np.frombuffer(data[off:off + FRAME * 2], dtype=np.int16)
        preds = model.predict(frame)
        best = max(best, max(preds.values()) if preds else 0.0)
        frames += 1
    return best, frames, data[usable:]


def read_exact(stream, n):
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def serve():
    model = load_model()
    out = sys.stdout
    out.write(json.dumps({"ready": True, "model": MODEL}) + "\n")
    out.flush()
    inp = sys.stdin.buffer
    carry = b""
    while True:
        head = read_exact(inp, 5)
        if head is None:
            return 0
        kind, length = head[:1], struct.unpack(">I", head[1:])[0]
        payload = read_exact(inp, length) if length else b""
        if payload is None:
            return 0
        if kind == b"R":
            model.reset()
            carry = b""
            out.write(json.dumps({"reset": True}) + "\n")
        elif kind == b"A":
            best, frames, carry = score(model, payload, carry)
            out.write(json.dumps({"score": round(float(best), 4), "frames": frames}) + "\n")
        else:
            out.write(json.dumps({"error": "unknown kind %r" % kind}) + "\n")
        out.flush()


def score_file(path):
    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            print("need 16 kHz mono 16-bit; got %d Hz, %d ch, %d bytes"
                  % (w.getframerate(), w.getnchannels(), w.getsampwidth()), file=sys.stderr)
            return 2
        pcm = w.readframes(w.getnframes())
    model = load_model()
    best, frames, _ = score(model, pcm, b"")
    print(json.dumps({"file": path, "score": round(float(best), 4), "frames": frames}))
    return 0


if __name__ == "__main__":
    if "--file" in sys.argv:
        sys.exit(score_file(sys.argv[sys.argv.index("--file") + 1]))
    sys.exit(serve())
