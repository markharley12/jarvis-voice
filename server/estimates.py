"""How long background work will take: Claude's own estimate, made when it plans
the work, corrected by how long earlier work really took.

builder.py has a build planned before it is written, and a cloud agent puts an
"Estimate:" line in its plan. TIMES_FILE gets a line for every step that got to
its end, with the estimate it had, if any. From those:

  1. There is an estimate, and earlier ones to compare: the estimate times how
     far off those were. Claude's guesses at its own speed are off, but mostly in
     the same direction, so this counts across all projects.
  2. Only times: how long that step took before in this project. They count for
     more than an estimate nothing has been compared with yet.
  3. Only an estimate: from half of it to twice it.
  4. Nothing: GUESS.

Claude is never told how its earlier estimates turned out. It would then correct
itself, and be corrected here again. This file keeps no state but TIMES_FILE.
"""
import contextlib
import json
import os
import re
import time

import inbox
import phone_questions as questions

TIMES_FILE = os.path.join(inbox.STATE_DIR, "build-times.jsonl")
LAST = 10                      # only the newest times count: models and projects change
ENOUGH = 3                     # with fewer to go on, it is called a guess
GUESS = {"planning": (30, 240), "writing": (180, 1200), "changing": (60, 600), "fixing": (60, 600), "checking": (30, 300),
         "reviewing": (15, 120), "trial": (15, 180),
         "cloud-plan": (180, 1200), "cloud-build": (900, 7200), "cloud-change": (300, 3600)}       # seconds


# ---------------------------------------------------------------- what earlier work took

def record(b, step, secs, go=0, estimate=None):
    """Note how long a step took, once it has got to its end."""
    fd = os.open(TIMES_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(json.dumps({"build": b["id"], "project": b["project"], "step": step, "go": go, "at": questions.iso(),
                             "secs": round(secs, 1), "estimate": estimate}) + "\n")


def past(project):
    """({step: [seconds]} in this project, {step: [real time / estimate]} in all of them), newest last."""
    times, ratios = {}, {}
    with contextlib.suppress(FileNotFoundError), open(TIMES_FILE) as fh:
        for line in fh:
            with contextlib.suppress(ValueError, KeyError, TypeError):      # a line cut short by a power cut
                t = json.loads(line)
                secs = float(t["secs"])
                if t["project"] == project:
                    times.setdefault(t["step"], []).append(secs)
                if t.get("estimate"):
                    ratios.setdefault(t["step"], []).append(secs / float(t["estimate"]))
    return times, ratios


def span(values):
    """(low, high) to expect after these. The fewer there are, the wider."""
    values = sorted(values[-LAST:])
    spread = 1 + 1 / len(values)
    if len(values) >= 5:
        values = values[1:-1]              # one build that went oddly shouldn't widen the next ten
    return values[0] / spread, values[-1] * spread


def expect(step, estimate, history):
    """(least, most, how many earlier ones it is based on) for a whole step, in seconds."""
    times, ratios = (kind.get(step, [])[-LAST:] for kind in history)
    if estimate and ratios:
        low, high = span(ratios)
        return estimate * low, estimate * high, len(ratios)
    if times:
        return (*span(times), len(times))
    if estimate:
        return estimate / 2, estimate * 2, 0
    return (*GUESS[step], 0)


def left(steps, gone, project, estimates=None):
    """(least, most, based on) in seconds for the rest of the first of these
    steps, begun `gone` seconds ago, and all of the others. least and most are
    None once the first has overrun."""
    history, least, most, seen = past(project), 0, 0, []
    for i, step in enumerate(steps):
        low, high, n = expect(step, (estimates or {}).get(step), history)
        seen.append(n)
        if i == 0:
            if gone > high:
                return None, None, n
            low, high = max(0, low - gone), high - gone
        least, most = least + low, most + high
    return least, most, min(seen)


# ---------------------------------------------------------------- reading and saying it

def seconds_in(text):
    """What an agent wrote after "Estimate:", in seconds: "45", "45 minutes",
    "1.5 hours", "1 h 20 min", or "40-60 min", which counts as 50. None if it says no time."""
    number = r"(\d+(?:\.\d+)?)(?:\s*(?:-|–|to)\s*(\d+(?:\.\d+)?))?\s*"
    text, total = text.lower(), 0
    for unit, secs in (("h", 3600), ("m", 60)):
        found = re.search(number + unit, text)
        if found:
            total += secs * (float(found[1]) + float(found[2] or found[1])) / 2
    found = re.search(number, text)
    if not total and found:
        total = 60 * (float(found[1]) + float(found[2] or found[1])) / 2
    return min(max(round(total), 60), 86400) if total else None


def _round(mins, up):
    """Nobody can tell 47 minutes from 45, so longer times go to the nearest 5 outwards."""
    to = 1 if mins < 20 else 5
    return max(1, int(-(-mins // to) * to if up else mins // to * to))


def words(least, most):
    """"roughly 6 to 11 min", or hours when it is that long."""
    if most > 120 * 60:
        low, high = max(1, int(least // 3600)), int(-(-most // 3600))
        return "roughly %d to %d hours" % (low, high) if low != high else "roughly %d hours" % high
    low, high = _round(least / 60, False), _round(most / 60, True)
    return "roughly %s min" % (high if low == high else "%d to %d" % (low, high))


def so_far(gone):
    return "just started" if gone < 60 else "%d min so far" % (gone // 60) if gone < 7200 else "%d hours so far" % (gone // 3600)


def by(when):
    """A time on the clock, which still means something on a list the phone fetched a while ago."""
    at = time.localtime(when)
    return time.strftime("%H:%M" if at[:3] == time.localtime()[:3] else "%H:%M on %A", at)


def remaining(least, most, based_on, estimated, on_condition=""):
    """The end of a line on the Waiting screen: ", roughly 6 to 11 min left, so ready by about 14:40"."""
    if least is None:
        return ". This is taking longer than expected"
    text = ", %s left%s, so ready by about %s" % (words(least, most), on_condition, by(time.time() + most))
    if based_on < ENOUGH:
        text += " (a guess: %s to go on)" % ("%d earlier time%s" % (based_on, "s"[:based_on > 1]) if based_on else
                                             "only Claude's own estimate" if estimated else "no earlier times")
    return text
