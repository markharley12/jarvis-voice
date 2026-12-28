"""What is waiting, for the app's Waiting screen: features and how far each has
got (inbox.py's queue and builder.py's builds) and notes saved from chats.

Phone questions aren't here: the phone has its own copy of those, so it can
show and answer them with the computer off. The words are chosen here, so new
stages need no new app.
"""
import time

import builder
import inbox
import phone_questions as questions

KEEP_DONE = 2 * 86400          # a finished course is listed this long
MOST = 30

STAGES = {"new": "Waiting for your yes", "asked": "Waiting for your yes", "queued": "Next to be built",
          "building": "Being built", "ready": "Ready to try", "going-live": "Going live", "live": "Live. You can still undo it",
          "undoing": "Being taken out", "stuck": "Needs your answer", "left": "In the queue, not being built"}
DOING = {"writing": "writing the code", "changing": "making your change", "fixing": "fixing a problem, go %d of " +
         str(builder.MAX_FIXES), "checking": "running the project's checks", "reviewing": "a second Claude is reading it through",
         "trial": "getting the trial copy ready"}
KEPT = {"idea": "Idea, kept in Drive", "task": "Task, kept in Drive", "reminder": "Reminder, kept in Drive"}


def minutes(seconds, up):
    """Whole minutes, never 0."""
    return max(1, int(seconds // 60) + (1 if up and seconds % 60 else 0))


def progress(b):
    """(which step, of how many, the words) for a feature being built."""
    at = b["progress"]
    n = builder.STEPS.index(at["step"]) + 1 if at["step"] in builder.STEPS else 1
    doing = DOING[at["step"]] % at["go"] if at["step"] == "fixing" else DOING[at["step"]]
    gone = time.time() - b["began"]
    words = "Step %d of %d: %s. " % (n, len(builder.STEPS), doing)
    words += "Just started" if gone < 60 else "%d min so far" % (gone // 60)
    least, most, based_on = builder.time_left(b)
    if least is None:
        return n, len(builder.STEPS), words + ". This step is taking longer than it usually does."
    low, high = minutes(least, up=False), minutes(most, up=True)
    words += ", roughly %s min left if nothing needs fixing" % (high if low == high else "%d to %d" % (low, high))
    if based_on < 3:
        words += " (a guess: %s to go on)" % ("no past build" if not based_on else "%d past build%s" % (based_on, "s"[:based_on > 1]))
    return n, len(builder.STEPS), words + "."


def features():
    projects = inbox.buildable()
    path = inbox.config().get("feature_queue")
    queued = {e["id"]: e for e in inbox.entries(path)} if path else {}
    builds = {b["id"]: b for b in builder.everything() if b["stage"] != "finished"}
    out = []
    for fid in [*(i for i in builds if i not in queued), *queued]:
        e, b = queued.get(fid), builds.get(fid)
        p = projects.get((e or {}).get("repo") or b["project"]) or {}
        item = {"id": fid, "title": (e or b)["title"], "project": p.get("name") or (e["repo"] if e else b["project"]),
                "state": b["stage"] if b else "large" if e["size"] == "large" else "kept", "link": None}
        if b and not (b["stage"] == "left" and e and e["size"] == "large"):
            item["label"] = STAGES.get(b["stage"], b["stage"])
            if b["stage"] == "building" and b.get("progress"):
                item["step"], item["steps"], item["label"] = progress(b)
            elif b["stage"] == "building":
                item["label"] += " since " + time.strftime("%H:%M", time.localtime(questions.epoch(b["updated_at"])))
            elif b["stage"] == "queued" and b.get("not_before", 0) > time.time():
                item["label"] = "Waiting to start: the app or Claude is busy"
            elif b["stage"] == "ready":
                item["link"] = (p.get("trial") or {}).get("url")
        else:
            item["state"] = "large" if e["size"] == "large" else "kept"
            item["label"] = "Large, for a Claude project" if e["size"] == "large" else "In the queue"
        out.append(item)
    order = ["ready", "stuck", "asked", "new", "building", "going-live", "undoing", "queued", "live"]
    out.sort(key=lambda f: order.index(f["state"]) if f["state"] in order else len(order))
    return out[:MOST]


def switch():
    """The inbox's pause switch, and the words under it."""
    since = inbox.paused()
    if since is None:
        return {"paused": False, "label": "On. Checks for new notes every hour"}
    when = time.strftime(" since %a %-d %b, %H:%M", time.localtime(questions.epoch(since))) if since else ""
    return {"paused": True, "label": "Paused%s. Notes stay in Drive until you switch it on" % when}


def notes():
    out = []
    apps = inbox.config()["apps"]
    for nid, n in inbox.load()["notes"].items():
        if n["kind"] == "feature" and n["status"] == "done":
            continue                       # it's among the features
        if n["status"] == "done" and questions.epoch(n["updated_at"]) < time.time() - KEEP_DONE:
            continue
        name = (apps.get(n["kind"]) or {}).get("name") or "the app"
        label = {"ready": n["message"] or "Waiting for %s" % name, "sent": n["message"] if n["message"].startswith("Waiting for") else "With %s: %s" % (name, n["message"]),
                 "done": n["message"], "failed": "Didn't work: %s" % n["message"]}.get(n["status"]) \
            or n["message"] or KEPT.get(n["kind"], "Not sent anywhere")
        out.append({"id": nid, "title": n.get("made") or n["title"], "state": n["status"], "label": label,
                    "at": n["updated_at"]})
    order = {"failed": 0, "sent": 1, "ready": 1, "done": 2}
    out.sort(key=lambda n: n["at"], reverse=True)
    out.sort(key=lambda n: order.get(n["state"], 3))
    return out[:MOST]


def view():
    """{"features": [...], "notes": [...], "trouble": why a part is missing, or None}"""
    out = {"features": [], "notes": [], "trouble": None}
    for name, part in (("features", features), ("notes", notes)):
        try:
            out[name] = part()
        except (inbox.InboxError, OSError, ValueError) as exc:
            out["trouble"] = str(exc)
    out["inbox"] = switch()                # {"paused": bool, "label": the words under it}
    return out
