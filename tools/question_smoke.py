#!/usr/bin/env python3
"""Phone questions on the emulator, with the PC off at the times it would be.

    python3 tools/question_smoke.py          # about 4 minutes, half of it the emulator starting twice
    python3 tools/question_smoke.py --keep   # leave the emulator running

Uses the emulator only, never a connected phone: it sets a PIN and restarts
the device. Claude is faked (tests/server/fake_claude.py), the server is a
throwaway one, and the "notes" are a made-up repo. Needs a built APK
(android/gradlew assembleDebug, without -Pphone).

  1. a question saved on the PC reaches the phone's own copy
  2. the server stops ("the PC goes off"); the question still shows on time
  3. locked, with sensitive notifications hidden, its words aren't on screen
  4. a reply typed in the notification is kept, and says so
  5. the phone restarts: the reply is still there, and still says so
  6. the PC comes back: the reply is sent, the notes change, a commit is
     made, and the follow-up question appears
  7. tapping it opens the app with a box; that answer finishes the job
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ui_smoke as ui                        # noqa: E402
from ui_smoke import PKG, check, sh          # noqa: E402

SERVER_DIR = os.path.join(ui.REPO, "server")
QUESTION = "Is the shed roof fixed?"


class Pc:
    """The throwaway server, which can be switched off and on again with its state kept."""
    def __init__(self):
        self.state = tempfile.mkdtemp(prefix="jarvis-q-state-")
        self.notes = tempfile.mkdtemp(prefix="jarvis-q-notes-")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        desk = os.path.join(self.state, "desk-settings.json")
        with open(desk, "w") as fh:
            fh.write('{"model": "haiku"}')
        os.chmod(ui.FAKE_CLAUDE, 0o755)
        self.env = dict(os.environ, VOICE_AGENT_STATE_DIR=self.state, VOICE_AGENT_WORKDIR=self.notes,
                        VOICE_AGENT_CLAUDE=ui.FAKE_CLAUDE, VOICE_AGENT_CLAUDE_SETTINGS=desk,
                        VOICE_AGENT_PROJECTS_DIR=os.path.join(self.state, "projects"),
                        FAKE_CLAUDE_LOG=os.path.join(self.state, "fake-claude.jsonl"))
        with open(os.path.join(self.notes, "shed.md"), "w") as fh:
            fh.write("# Shed\n")
        for args in (["init", "-q"], ["config", "user.name", "Test"], ["config", "user.email", "t@example.com"],
                     ["add", "-A"], ["commit", "-q", "-m", "start"]):
            self.git(*args)
        self.proc = None

    def git(self, *args):
        return subprocess.run(["git", "-C", self.notes, *args], capture_output=True, text=True, check=True).stdout

    def on(self):
        self.proc = subprocess.Popen(["python3", ui.SERVER, "--port", str(self.port)], env=self.env,
                                     stdout=open(os.path.join(self.state, "server.log"), "a"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        ui.adb("reverse", "tcp:%d" % self.port, "tcp:%d" % self.port)
        time.sleep(1.5)

    def off(self):
        if self.proc:
            os.killpg(self.proc.pid, 15)
            self.proc.wait(timeout=5)
            self.proc = None

    def question(self, *args):
        return subprocess.run([sys.executable, os.path.join(SERVER_DIR, "phone-question.py"), *args],
                              env=self.env, capture_output=True, text=True, check=True).stdout

    def close(self):
        self.off()
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.notes, ignore_errors=True)


def book():
    """The phone's own copy of the questions."""
    xml = ui.adb("shell", "run-as %s cat shared_prefs/questions.xml" % PKG, check=False)
    m = re.search(r'<string name="book">(.*?)</string>', xml, re.S)
    return json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&")) if m else []


def wait(fn, secs, every=1):
    end = time.time() + secs
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return None


def notices():
    """Title and text of this app's notifications that are up."""
    out = sh("dumpsys notification --noredact")
    out = out[:out.find("mArchive=")] if "mArchive=" in out else out
    return [(m.group(1), m.group(2)) for m in re.finditer(
        r"NotificationRecord\([^\n]*pkg=%s.*?android\.title=String \((.*?)\)\n.*?android\.text=String \((.*?)\)\n"
        % re.escape(PKG), out, re.S)]


def shown(title, text=""):
    return any(title == t and text in x for t, x in notices())


def run_job(job):
    sh("cmd jobscheduler run -f %s %d" % (PKG, job))


def words():
    return " ".join("%s %s" % (n.get("text") or "", n.get("content-desc") or "") for n in ui.dump().iter("node"))


def open_shade():
    sh("cmd statusbar collapse")
    sh("cmd statusbar expand-notifications")
    time.sleep(2)


def unlock_pin():
    sh("input keyevent KEYCODE_WAKEUP")
    sh("wm dismiss-keyguard")
    time.sleep(1)
    sh("input text 1234")
    sh("input keyevent 66")
    time.sleep(2)


def booted():
    return wait(lambda: ui.adb("shell", "getprop sys.boot_completed", check=False).strip() == "1", 180)


def main():
    ours = ui.pick_device(True)
    if not ui.SERIAL.startswith("emulator-"):
        raise SystemExit("emulator only")
    ui.ensure_unlocked()
    pc = Pc()
    pin = False
    try:
        pc.on()
        ui.adb("install", "-r", "-g", ui.APK)
        sh("pm clear %s" % PKG)
        for perm in ("RECORD_AUDIO", "POST_NOTIFICATIONS", "BLUETOOTH_CONNECT"):
            sh("pm grant %s android.permission.%s" % (PKG, perm))
        ui.write_prefs("<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map>\n"
                       "    <string name=\"url\">http://127.0.0.1:%d/voice</string>\n"
                       "    <boolean name=\"askedOverlay\" value=\"true\" />\n</map>\n" % pc.port)

        # 1. The PC saves a question for the next whole minute but one; opening the app fetches it.
        now = int(sh("date +%s"))
        at = (now // 60 + 2) * 60
        pc.question("add", "--question", QUESTION, "--context", "Record it in shed.md.",
                    "--ask-at", time.strftime("%Y-%m-%d %H:%M", time.localtime(at)))
        sh("am start -W -n %s/.android.MainActivity" % PKG)
        check("the question reaches the phone", wait(book, 20) is not None and book()[0]["stage"] == "SCHEDULED", str(book()))
        check("it isn't shown early", not notices(), str(notices()))
        sh("input keyevent KEYCODE_HOME")
        jobs = sh("dumpsys jobscheduler %s" % PKG)
        check("the regular check is set up and survives restarts", "PERSISTED" in jobs or "persisted" in jobs.lower())

        # 2. The PC goes off, the phone is locked with sensitive notifications hidden.
        pc.off()
        sh("am kill %s" % PKG)                       # as Android does to apps in the background
        sh("settings put secure lock_screen_allow_private_notifications 0")
        sh("locksettings set-pin 1234")
        pin = True
        sh("input keyevent KEYCODE_SLEEP")
        ok = wait(lambda: shown("Jarvis has a question", QUESTION), at - int(sh("date +%s")) + 20)
        late = int(sh("date +%s")) - at
        check("with the PC off and the app not running, it shows on time", bool(ok) and 0 <= late <= 5, "%d s after its time" % late)

        # 3. The lock screen says there's a question, not what it is.
        sh("input keyevent KEYCODE_WAKEUP")
        time.sleep(2)
        seen = words()
        ui.shot("q3-locked")
        check("locked: says there's a question, but not what", "Jarvis has a question" in seen and "shed" not in seen, seen[-200:])
        unlock_pin()
        sh("locksettings clear --old 1234")
        pin = False

        # 4. Reply in the notification.
        open_shade()
        ui.shot("q4-question")
        tapped = ui.tap_text("Reply")
        time.sleep(1)
        sh("input text 'edit%sshed.md%sask%sagain'" % ("%s", "%s", "%s"))
        time.sleep(1)
        ui.shot("q4-typing")
        sh("input keyevent 66")
        ok = wait(lambda: shown("Reply saved on this phone", "edit shed.md ask again"), 10)
        open_shade()
        ui.shot("q4-saved")
        check("a reply typed with the PC off is kept, and says so", tapped and bool(ok), str(notices()))
        sh("cmd statusbar collapse")
        run_job(20)                                  # a check while the PC is off changes nothing
        time.sleep(3)
        check("a failed check doesn't lose it", book() and book()[0]["stage"] == "UNSENT", str(book()))
        reply_id = book()[0]["replyId"]

        # 5. The phone restarts.
        ui.adb("reboot")
        time.sleep(8)
        ui.adb("wait-for-device")
        booted()
        ok = wait(lambda: shown("Reply saved on this phone"), 90, 2)
        check("after a restart the reply is still there, and still says so",
              bool(ok) and book()[0]["replyId"] == reply_id, str(notices()))

        # 6. The PC comes back; the regular check sends the reply.
        pc.on()
        run_job(20)
        ok = wait(lambda: shown("Jarvis has a question", "And the mileage?"), 40)
        ui.ensure_unlocked()
        open_shade()
        ui.shot("q6-follow-up")
        check("the PC is back: reply sent, follow-up asked", bool(ok), str(notices()))
        check("the notes were changed and committed", "from the phone" in open(os.path.join(pc.notes, "shed.md")).read()
              and pc.git("log", "-1", "--format=%s").strip() == "Phone answer: " + QUESTION, pc.git("log", "--oneline"))

        # 7. Tap the follow-up: the app opens with a box for the answer.
        ui.tap_text("And the mileage?")
        time.sleep(3)
        box = ui.find(ui.dump(), **{"content-desc": "Answer", "package": PKG})
        check("tapping it opens the app with a box for the answer", box is not None)
        if box is not None:
            ui.tap(box)
            sh("input text '81000'")
            time.sleep(1)
            ui.shot("q7-app")
            root = ui.dump()
            sends = [n for n in root.iter("node") if n.get("text") == "Send" and n.get("package") == PKG]
            ui.tap(sends[-1])                        # the sheet's own Send, not the chat's behind it
        ok = wait(lambda: shown("Done", "Recorded: 81000"), 30)
        open_shade()
        ui.shot("q7-done")
        check("the confirmation comes back", bool(ok), str(notices()))
        check("and the phone forgets the question", book() == [], str(book()))
    finally:
        if pin:
            sh("locksettings clear --old 1234")
        sh("settings put secure lock_screen_allow_private_notifications 1")
        sh("cmd statusbar collapse")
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
