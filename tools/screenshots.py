#!/usr/bin/env python3
"""The README's screenshots: the real app on the emulator, with a scripted chat.

    python3 tools/screenshots.py            # boots the emulator if it isn't running
    python3 tools/screenshots.py --keep     # leave the emulator running afterwards

Uses tools/ui_smoke.py's emulator and server helpers. Claude is the test fake
(tests/server/fake_claude.py) reading SCRIPT below, so the replies read like a
real conversation and nothing runs a real turn. Typed messages stand in for
speech (the emulator has no mic), and the dead-mic check is turned off for the
same reason. Writes docs/screenshots/*.png, scaled to 540 px wide.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ui_smoke as u                       # noqa: E402

OUT = os.path.join(u.REPO, "docs", "screenshots")
WIDTH = 540

SCRIPT = [
    {"match": "packing", "reply": "Here's a start: passports, chargers, the travel adapter, "
                                  "sun cream and a book. Want me to make it a checklist?"},
    {"match": "garden shed", "reply": "The base is done. Next is ordering the timber, then the roof felt. "
                                      "The timber quote was the cheaper of the two."},
    {"match": "on my list", "reply": "Three things: book the dentist, return the parcel before five, "
                                     "and water the tomatoes."},
    {"match": "tick off", "reply": "Okay.", "ask": "Tick off the dentist and commit the to-do list",
     "command": "git commit -am 'Tick off the dentist'",
     "yes": "The dentist is ticked off and the list is committed. Two to go."},
]


def demo_status_bar():
    """A tidy status bar: 9:41, full battery and signal, no notification icons."""
    u.sh("settings put global sysui_demo_allowed 1")
    for extra in ("-e command enter", "-e command clock -e hhmm 0941",
                  "-e command battery -e level 100 -e plugged false",
                  "-e command network -e wifi show -e level 4 -e mobile hide",
                  "-e command notifications -e visible false"):
        u.sh("am broadcast -a com.android.systemui.demo %s" % extra)


def type_and_send(text):
    msg = u.find(u.dump(), **{"content-desc": "Message", "package": u.PKG})
    u.tap(msg)
    u.sh("input text '%s'" % text.replace(" ", "%s"))
    time.sleep(0.5)
    u.sh("input keyevent 111")
    time.sleep(0.5)
    u.tap_text("Send")


def save(name):
    path = u.shot(name)
    out = os.path.join(OUT, name + ".png")
    subprocess.run(["python3", "-c", "import sys; from PIL import Image; im = Image.open(sys.argv[1]); "
                    "w = int(sys.argv[3]); im.resize((w, im.height * w // im.width), Image.LANCZOS)"
                    ".save(sys.argv[2], optimize=True)", path, out, str(WIDTH)], check=True)
    print("  " + os.path.relpath(out, u.REPO), flush=True)


def main():
    os.makedirs(OUT, exist_ok=True)
    script = os.path.join(tempfile.mkdtemp(prefix="jarvis-shots-"), "script.json")
    with open(script, "w") as fh:
        json.dump(SCRIPT, fh)
    os.environ["FAKE_CLAUDE_SCRIPT"] = script
    subprocess.run(["./gradlew", "--no-daemon", "-q", "assembleDebug"], cwd=os.path.join(u.REPO, "android"), check=True)
    booted = u.pick_device(True)
    u.ensure_unlocked()
    srv = u.Server()
    u.adb("reverse", "tcp:%d" % srv.port, "tcp:%d" % srv.port)
    try:
        u.adb("install", "-r", "-g", u.APK)
        u.sh("pm clear %s" % u.PKG)
        for perm in ("android.permission.RECORD_AUDIO", "android.permission.POST_NOTIFICATIONS"):
            u.sh("pm grant %s %s" % (u.PKG, perm))
        u.write_prefs("<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map>\n"
                      "    <string name=\"url\">http://127.0.0.1:%d/voice</string>\n"
                      "    <boolean name=\"micWatch\" value=\"false\" />\n"
                      "    <boolean name=\"bubble\" value=\"false\" />\n"
                      "    <boolean name=\"askedOverlay\" value=\"true\" />\n</map>\n" % srv.port)
        demo_status_bar()
        u.sh("am start -W -n %s/.android.MainActivity" % u.PKG)
        time.sleep(2)
        u.tap_text("Start")
        u.wait_text("hey Jarvis")

        # Two earlier chats, so Chats has a history.
        type_and_send("Help me plan the holiday packing")
        u.wait_text("checklist")
        u.tap_text("New chat")
        type_and_send("Whats next on the garden shed")
        u.wait_text("roof felt")
        u.tap_text("New chat")
        time.sleep(1)

        type_and_send("Whats on my list today")
        u.wait_text("tomatoes")
        time.sleep(1)
        type_and_send("Tick off the dentist and commit it")
        u.wait_text("Yes or no")
        time.sleep(2)
        save("question")
        u.tap_text("Yes")
        u.wait_text("Two to go")
        time.sleep(3)
        save("conversation")

        u.tap_text("Commands")
        time.sleep(1)
        save("commands")
        u.tap_text("Close")
        u.tap_text("Chats")
        time.sleep(1)
        save("chats")
        u.tap_text("Close")
        u.tap_text("Settings")
        time.sleep(1)
        save("settings")
        u.tap_text("Close")
        u.tap_text("Stop")
    finally:
        u.sh("am broadcast -a com.android.systemui.demo -e command exit")
        srv.close()
        if booted and "--keep" not in sys.argv:
            u.adb("emu", "kill", check=False)


if __name__ == "__main__":
    main()
