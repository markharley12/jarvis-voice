#!/usr/bin/env python3
"""The app's Waiting screen on the emulator, with the PC on and off.

    python3 tools/waiting_smoke.py          # about 3 minutes
    python3 tools/waiting_smoke.py --keep   # leave the emulator running

Uses the emulator only, never a connected phone. The server is a throwaway one
with made-up features and notes. Needs a built APK (android/gradlew
assembleDebug, without -Pphone).

  1. the button counts the questions that need an answer
  2. it lists questions, features with how far each has got, and notes
     and what a running build and a cloud agent are doing and when they should
     be ready, which keeps itself up to date
  3. a question can be answered there, and the count goes down
  4. with the PC off: the last list, when it's from, and an answer is kept
  5. the PC comes back: the answer is sent
  6. the Inbox switch pauses the inbox, "Check inbox" then says so, and
     switching it back on checks at once
  7. a feature that's ready to try opens its trial
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import question_smoke as qs                  # noqa: E402
import ui_smoke as ui                        # noqa: E402
from ui_smoke import PKG, check, sh          # noqa: E402

QUEUE = """# Features

## my-app

### Dark mode

Size: small · Saved 2026-03-02

> A dark theme for reading at night.
<!-- note note-aaaaaaaa -->

### Works offline

Size: large · Saved 2026-03-02

> Everything, without a connection.
<!-- note note-bbbbbbbb -->

### Bigger text

Size: small · Saved 2026-03-02

> A larger font.
<!-- note note-cccccccc -->
"""


def building(step, began, since):
    """A build that is on [step], as builder.py records it. The two times are seconds ago."""
    return {"title": "Bigger text", "project": "my-app", "stage": "building", "text": "", "starts": 1,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()), "began": time.time() - began,
            "progress": {"step": step, "go": 0, "since": time.time() - since}}


def agent(kind, gone, estimate):
    """A cloud agent's run that began [gone] seconds ago."""
    return {"title": "Works offline", "project": "my-app", "stage": "cloud-working", "text": "", "cloud": True, "key": "k", "ref": "r",
            "kind": kind, "round": 2, "fired_at": time.time() - gone, "started_at": time.time() - gone, "estimate": estimate,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}


def fill(pc, trial):
    """Give the throwaway server a queue, a build that's ready to try, and two notes."""
    at = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    note = lambda title, kind, status, message="": dict(title=title, kind=kind, status=status, message=message,
                                                        updated_at=at, text="")
    files = {
        "queue.md": QUEUE,
        "drive.json": {"folder": "folder-0123456789", "files": {}, "trouble": None},
        "inbox-conf.json": {"folder": "folder-0123456789", "apps": {"course": {"name": "My Courses", "url": "http://127.0.0.1:1"}},
                            "feature_queue": os.path.join(pc.state, "queue.md")},
        "builder-conf.json": {"projects": {"my-app": {"name": "My App", "folder": pc.notes, "trial": {"url": trial}}}},
        "builds.json": {"version": 1, "builds": {"note-aaaaaaaa": {
            "title": "Dark mode", "project": "my-app", "stage": "ready", "updated_at": at, "text": ""},
            "note-cccccccc": building("checking", 330, 40)}},
        "build-times.jsonl": "".join(json.dumps({"project": "my-app", "step": s, "secs": n}) + "\n" for s, n in (
            ("writing", 280), ("checking", 130), ("reviewing", 40), ("trial", 50))) + "".join(json.dumps(
                {"project": "my-app", "step": "cloud-build", "secs": n, "estimate": 3600}) + "\n" for n in (2000, 2300, 2500, 2700)),
        "inbox.json": {"version": 1, "notes": {"n1": note("How tides work", "course", "sent", "writing the lessons"),
                                               "n2": note("Shed shelves", "idea", "kept")}},
    }
    for name, data in files.items():
        with open(os.path.join(pc.state, name), "w") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))
    pc.env.update(FAKE_DRIVE=os.path.join(pc.state, "drive.json"), JARVIS_INBOX_CONFIG=os.path.join(pc.state, "inbox-conf.json"),
                  JARVIS_BUILDER_CONFIG=os.path.join(pc.state, "builder-conf.json"))


def button():
    """The Waiting button's label."""
    return next((n.get("text") for n in ui.dump().iter("node") if n.get("package") == PKG
                 and (n.get("content-desc") or "").startswith("Waiting") and n.get("class", "").endswith("Button")), None)


def scroll(down=True):
    """Move the list half a screen."""
    w, h = map(int, sh("wm size").split()[-1].split("x"))
    ends = (h * 3 // 4, h // 4) if down else (h // 3, h * 5 // 6)
    sh("input swipe %d %d %d %d 600" % (w // 2, ends[0], w // 2, ends[1]))
    time.sleep(2)


def main():
    ours = ui.pick_device(True)
    if not ui.SERIAL.startswith("emulator-"):
        raise SystemExit("emulator only")
    ui.ensure_unlocked()
    pc = qs.Pc()
    try:
        trial = "http://127.0.0.1:%d/voice" % pc.port
        fill(pc, trial)
        pc.question("add", "--question", "Is the shed roof fixed?", "--context", "x", "--ask-at", "now")
        pc.question("add", "--question", "What did the timber cost?", "--context", "x", "--ask-at", "now")
        pc.on()
        ui.adb("install", "-r", "-g", ui.APK)
        sh("pm clear %s" % PKG)
        for perm in ("RECORD_AUDIO", "POST_NOTIFICATIONS", "BLUETOOTH_CONNECT"):
            sh("pm grant %s android.permission.%s" % (PKG, perm))
        ui.write_prefs("<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map>\n"
                       "    <string name=\"url\">http://127.0.0.1:%d/voice</string>\n"
                       "    <boolean name=\"askedOverlay\" value=\"true\" />\n</map>\n" % pc.port)
        sh("am start -W -n %s/.android.MainActivity" % PKG)

        check("the button counts what needs an answer", qs.wait(lambda: button() == "Waiting 2", 20) is not None, str(button()))
        ui.shot("w1-main")

        ui.tap_text("Waiting 2")
        ui.wait_text("Ready to try")
        seen = ui.screen_text()
        ui.shot("w2-list")
        scroll()                                         # the notes can be below the edge of the screen
        seen += ui.screen_text()
        scroll(down=False)
        check("questions, features and notes are listed", all(w in seen for w in (
            "Is the shed roof fixed?", "What did the timber cost?", "Dark mode", "My App · Ready to try", "Works offline",
            "Large, for a Claude project", "How tides work", "writing the lessons")), seen)

        check("a running build shows its step and the time left", "Step 3 of 5: running the project's checks" in seen
              and "min left if nothing needs fixing, so ready by about" in seen and "(a guess: 1 earlier time to go on)" in seen, seen)
        path = os.path.join(pc.state, "builds.json")
        with open(path) as fh:
            data = json.load(fh)
        data["builds"]["note-cccccccc"] = building("reviewing", 420, 5)
        data["builds"]["note-bbbbbbbb"] = agent("build", 730, 3600)        # its large one has gone to an agent
        with open(path, "w") as fh:
            json.dump(data, fh)
        check("it moves on by itself while the list is open", ui.wait_text("Step 4 of 5", 15), ui.screen_text())
        seen = ui.screen_text()
        check("a cloud agent shows how long is left, and until when", "A cloud agent is building it, 1" in seen
              and "min left, so ready by about" in seen, seen)
        ui.shot("w2-moved-on")

        ui.tap_text("Is the shed roof fixed?")
        ui.tap(ui.find(ui.dump(), **{"content-desc": "Answer", "package": PKG}))
        sh("input text 'yes'")
        time.sleep(1)
        ui.tap([n for n in ui.dump().iter("node") if n.get("text") == "Send" and n.get("package") == PKG][-1])
        # The fake Claude may have dealt with it already, and then it's off the list.
        ok = qs.wait(lambda: "What did the timber cost?" in ui.screen_text() and (
            "You said" in ui.screen_text() or "Is the shed roof fixed?" not in ui.screen_text()), 15)
        check("a question is answered there, and the list comes back", ok is not None, ui.screen_text()[:300])
        ui.shot("w3-answered")
        ui.tap_text("Close")
        check("the count goes down", qs.wait(lambda: button() == "Waiting 1", 10) is not None, str(button()))

        pc.off()
        time.sleep(1)
        ui.tap_text("Waiting 1")
        ok = ui.wait_text("can't be reached", 20)
        seen = ui.screen_text()
        ui.shot("w4-pc-off")
        check("PC off: says so, and shows the last list", ok and "Dark mode" in seen and "from " in seen, seen[:300])
        ui.tap_text("What did the timber cost?")
        ui.tap(ui.find(ui.dump(), **{"content-desc": "Answer", "package": PKG}))
        sh("input text '40'")
        time.sleep(1)
        ui.tap([n for n in ui.dump().iter("node") if n.get("text") == "Send" and n.get("package") == PKG][-1])
        ok = ui.wait_text("Goes to the PC when it can be reached", 20)
        check("PC off: an answer is kept", ok, ui.screen_text()[:300])
        ui.tap_text("Close")

        pc.on()
        ui.tap_text("Waiting")
        ok = qs.wait(lambda: all(q["status"] != "waiting" for q in json.load(open(os.path.join(pc.state, "questions.json")))["questions"]), 20)
        check("PC back: the answer is sent", ok is not None)
        ui.wait_text("Ready to try")
        ui.tap_text("Check inbox")
        ok = qs.wait(lambda: "Waiting for My Courses" in ui.screen_text(), 20)      # nothing answers at its address
        check("Check inbox says what happened", ok is not None, ui.screen_text()[:200])
        ui.shot("w5-inbox")
        mark = os.path.join(pc.state, "inbox-paused")
        ui.tap(ui.find(ui.dump(), **{"content-desc": "Inbox", "package": PKG}))
        ok = ui.wait_text("Paused since", 10)
        ui.shot("w5-paused")
        check("the switch pauses the inbox, and the screen says so", ok and os.path.exists(mark), ui.screen_text()[:200])
        ui.tap_text("Check inbox")
        check("Check inbox says it's paused", ui.wait_text("The inbox is paused", 15), ui.screen_text()[:200])
        ui.tap(ui.find(ui.dump(), **{"content-desc": "Inbox", "package": PKG}))
        ok = qs.wait(lambda: "The inbox is paused" not in ui.screen_text() and "Waiting for My Courses" in ui.screen_text(), 20)
        check("switched back on, it checks at once", ok is not None and "Checks for new notes" in ui.screen_text() and not os.path.exists(mark),
              ui.screen_text()[:200])
        ui.tap_text("Dark mode")
        time.sleep(2)
        ui.shot("w6-trial")
        out = sh("logcat -d -s ActivityTaskManager")
        check("a feature that's ready opens its trial", "act=android.intent.action.VIEW dat=http://127.0.0.1:%d/" % pc.port in out)
    finally:
        sh("svc power stayon false")
        with open(os.path.join(pc.state, "server.log")) as fh:
            log = fh.read()
        if not all(ok for _, ok in ui.results):
            print(log[-1500:])
        pc.close()
        if ours and "--keep" not in sys.argv:
            ui.adb("emu", "kill", check=False)
    failed = [n for n, ok in ui.results if not ok]
    print("\n%d passed, %d failed. Screenshots: %s" % (len(ui.results) - len(failed), len(failed), ui.SHOTS))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
