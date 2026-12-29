#!/usr/bin/env python3
"""A stand-in for piper, for a computer with no voice (--no-audio): takes text
the two ways piper does and writes a short buzz instead of speech."""
import os
import sys
import time
import wave


def buzz(path):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x20\x00\xe0" * 2000)


args = sys.argv
if "-d" in args:                           # the server's way: a line in, a file's name out
    for line in sys.stdin:
        out = os.path.join(args[args.index("-d") + 1], "%d.wav" % time.time_ns())
        buzz(out)
        print(out, flush=True)
else:
    sys.stdin.read()
    buzz(args[args.index("-f") + 1])
