"""What is waiting, for the app's Waiting screen: features and how far each has
got (inbox.py's queue and builder.py's builds) and notes saved from chats.

Phone questions aren't here: the phone has its own copy of those, so it can
show and answer them with the computer off. The words are chosen here, so new
stages need no new app.
"""
import re
import time

import builder
import cloud
import estimates
import inbox
import phone_questions as questions

KEEP_DONE = 2 * 86400          # a finished course is listed this long
MOST = 30

STAGES = {"new": "Waiting for your yes", "asked": "Waiting for your yes", "queued": "Next to be built",
          "building": "Being built", "ready": "Ready to try", "going-live": "Going live", "live": "Live. You can still undo it",
          "undoing": "Being taken out", "stuck": "Needs your answer", "left": "In the queue, not being built"}
DOING = {"planning": "planning it", "writing": "writing the code", "changing": "making your change", "fixing": "fixing a problem, go %d of " +
         str(builder.MAX_FIXES), "checking": "running the project's checks", "reviewing": "a second Claude is reading it through",
         "trial": "getting the trial copy ready"}
CLOUD = {"new": "Waiting for your yes", "which": "Which project is it for?", "offered": "Waiting for your yes to a cloud agent",
         "cloud-start": "A cloud agent is about to start", "planned": "The plan is ready to read", "asks": "The cloud agent has a question",
         "quiet": "The cloud agent is taking a long time", "cloud-try": "Built. Next to be tried on the computer",
         "trying": "Built. Getting it ready on the computer: ", "broken": "Built, but it can't go in yet",
         "merged": "Merged on GitHub, not live here", "ready": "Ready to try", "live": "Live and merged. You can still undo it",
         "left": "Not being worked on"}
CLOUD_DOING = {"plan": "A cloud agent is planning it", "build": "A cloud agent is building it", "change": "A cloud agent is changing it"}
# The app picks an icon by these, so it doesn't have to know a cloud agent's stages.
LOOKS = {"which": "asked", "offered": "asked", "planned": "asked", "asks": "stuck", "quiet": "stuck", "broken": "stuck", "merged": "asked",
         "cloud-start": "queued", "cloud-try": "queued", "cloud-working": "building", "trying": "building"}
KEPT = {"idea": "Idea, kept in Drive", "task": "Task, kept in Drive", "reminder": "Reminder, kept in Drive"}


def progress(b):
    """(which step, of how many, the words) for a feature being built."""
    at = b["progress"]
    n = builder.step_number(at["step"]) + 1
    doing = DOING[at["step"]] % at["go"] if at["step"] == "fixing" else DOING[at["step"]]
    gone = estimates.so_far(time.time() - b["began"])
    # The writing is what was estimated; once that is done, the estimate has had its say.
    estimated = b.get("estimate") and at["step"] == "writing"
    return n, len(builder.STEPS), "Step %d of %d: %s. %s%s%s." % (
        n, len(builder.STEPS), doing, gone[0].upper(), gone[1:],
        estimates.remaining(*builder.time_left(b), estimated, " if nothing needs fixing"))


def cloud_label(b):
    """How far a cloud agent's feature has got, in words."""
    stage = b["stage"]
    if stage == "cloud-working":
        return "%s, %s%s" % (CLOUD_DOING[b["kind"]], estimates.so_far(time.time() - b.get("started_at", b["fired_at"])),
                             estimates.remaining(*builder.agent_time_left(b), b.get("estimate") and b["kind"] == "build"))
    if stage == "trying":
        at = (b.get("progress") or {}).get("step")
        return CLOUD[stage] + (DOING[at] + estimates.remaining(*builder.time_left(b), None) if at else "merging it in a copy")
    if stage == "planned" and builder.build_time(b):
        return "%s. Building it takes %s" % (CLOUD[stage], builder.build_time(b))
    if stage in ("cloud-start", "cloud-try") and b.get("not_before", 0) > time.time() and b.get("waits"):
        return "Waiting: " + b["waits"]
    if stage == "ready" and b.get("no_trial"):
        return "Ready to look at on GitHub"
    return CLOUD.get(stage) or STAGES.get(stage, stage)


def cloud_link(b, p, base):
    if b["stage"] in ("new", "offered", "cloud-start") and b["round"] == 1:
        return "%s/cloud?id=%s&key=%s" % (base, b["id"], b["key"]) if base else None
    if b["stage"] == "ready" and not b.get("no_trial"):
        return (p.get("trial") or {}).get("url")
    if b["stage"] in ("cloud-working", "quiet"):
        return b.get("session_url") or b.get("pr_url")
    return b.get("pr_url")


def agent_text(bid, key):
    """(title, project, the exact text an agent was or would be started with), or None."""
    b = next((b for b in builder.everything() if b["id"] == bid and b.get("cloud") and b["key"] == key), None)
    return b and (b["title"], b["project"], cloud.message(b))


def features(base=None):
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
        if e and e["elsewhere"] and (not b or b["stage"] == "left"):
            since = re.search(r"\d.*", e["elsewhere"])
            item.update(state="building", label="Being built in a project" + (" since " + since[0] if since else ""))
        elif b and not (b["stage"] == "left" and e and e["size"] == "large"):
            item["label"] = STAGES.get(b["stage"], b["stage"])
            if b["stage"] == "live" and b.get("no_undo"):
                item["label"] = "Live. It can't be undone by itself now: %s" % builder.BUILT_ON
            elif b.get("cloud"):
                item.update(state=LOOKS.get(b["stage"], b["stage"]), label=cloud_label(b), link=cloud_link(b, p, base))
            elif b["stage"] == "building" and b.get("progress"):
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


def spoken():
    """What is being built and what waits for the user, to be read out."""
    open_ = [q for q in questions.load() if q["status"] == "waiting" and questions.epoch(q["ask_at"]) <= time.time()]
    busy = [f for f in features() if f["state"] not in ("kept", "large", "left")]
    words = ["%s, for %s: %s." % (f["title"].rstrip("."), f["project"], f["label"].rstrip(".")) for f in busy[:5]]
    if len(busy) > 5:
        words.append("And %d more." % (len(busy) - 5))
    if open_:
        words.append("%s waiting for your answer on the phone." % ("One question is" if len(open_) == 1 else "%d questions are" % len(open_)))
    return " ".join(words) or "Nothing is being built, and nothing is waiting for you."


def view(base=None):
    """{"features": [...], "notes": [...], "trouble": why a part is missing, or None}
    [base] is this server's own address, for links to its pages."""
    out = {"features": [], "notes": [], "trouble": None}
    for name, part in (("features", lambda: features(base)), ("notes", notes)):
        try:
            out[name] = part()
        except (inbox.InboxError, OSError, ValueError) as exc:
            out["trouble"] = str(exc)
    out["inbox"] = switch()                # {"paused": bool, "label": the words under it}
    return out
