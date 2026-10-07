#!/usr/bin/env python3
"""Run the real app on a phone or emulator and check the things a person does first.

    python3 tools/ui_smoke.py              # a phone on USB if one is connected, else the emulator
    python3 tools/ui_smoke.py --emulator   # the emulator even when a phone is connected
    python3 tools/ui_smoke.py --keep       # leave the emulator running afterwards

Each run starts from a fresh install's screen (the app's data is cleared),
and the saved settings (the server URL) are put back afterwards: a debug build
lets `run-as` read and write them.

Written after v0.1 shipped with a server-URL box you couldn't type into (its
input type had no text class, so no keyboard opened). The unit and
integration tests never touched the screen, so nothing could have caught it.
This does, on a real Android system image:

  1. layout      the title isn't under the status bar; the URL box exists and is editable
  2. keyboard    tapping the URL box opens the keyboard          (the v0.1 bug)
  3. typing      text typed into it is what the box then holds
  4. connect     Start, against a throwaway server on this PC, reaches it
  5. talk        Talk -> listening -> gives up on silence (the emulator's mic is silent)
  6. away         Talk from the notification with the app in the background; the
                  line it produces is on screen when the app is opened again
  v0.7 (30 Sep 2026), with Claude faked on the server (fake_claude.py):
  7. typed       a message typed in the box and sent gets the reply on screen
  8. question    a yes/no question shows Yes/No buttons; tapping Yes answers it
  9. model       Settings -> Model -> Sonnet reaches the server
 10. new chat    New chat starts one; the old one is listed under Chats and reopens;
                 Compact runs /compact, and Usage -> Plan limits runs /usage
 11. hang up     as a phone call (forced, since the emulator has no headset), the
                 system's end-call key stops Jarvis, as the headset's button would

Screenshots of each step go to ~/.cache/jarvis-voice-tests/ui/.

Needs the Android SDK with an emulator and the system image below, and KVM.
The server comes from $VOICE_AGENT_SERVER (default: the notes-repo copy),
started on a spare port with a temp state dir -- never the live one. The
device reaches it through `adb reverse` (USB, or the emulator's link) as
127.0.0.1:<port>, so no network setup is needed on either.
"""
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

HOME = os.path.expanduser("~")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDK = os.environ.get("ANDROID_HOME") or os.path.join(HOME, "Android", "Sdk")
ADB = os.path.join(SDK, "platform-tools", "adb")
EMULATOR = os.path.join(SDK, "emulator", "emulator")
AVDMANAGER = os.path.join(SDK, "cmdline-tools", "latest", "bin", "avdmanager")
IMAGE = "system-images;android-36;google_apis;x86_64"
AVD = "jarvis-test"
PKG = "app.jarvisvoice"
APK = os.path.join(REPO, "android", "app", "build", "outputs", "apk", "debug", "app-debug.apk")
SERVER = os.environ.get("VOICE_AGENT_SERVER", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server", "voice_agent_server.py"))
# Claude is faked: a typed message on the emulator must never start a real turn.
FAKE_CLAUDE = os.path.join(os.path.dirname(SERVER), "tests", "voice_agent", "fake_claude.py")
SHOTS = os.path.join(HOME, ".cache", "jarvis-voice-tests", "ui")


SERIAL = None


def adb(*args, check=True, capture=True):
    pre = ["-s", SERIAL] if SERIAL and args[0] not in ("devices",) else []
    r = subprocess.run([ADB, *pre, *args], capture_output=capture, text=True, timeout=120)
    if check and r.returncode != 0:
        raise RuntimeError("adb %s: %s" % (" ".join(args), r.stderr.strip()))
    return r.stdout if capture else ""


def sh(cmd):
    return adb("shell", cmd)


# ---------------------------------------------------------------- emulator
def devices():
    """Serials of attached devices in the 'device' state (not 'unauthorized')."""
    return [l.split()[0] for l in adb("devices").splitlines()[1:] if l.strip().endswith("device")]


def pick_device(want_emulator):
    """A phone on USB if there is one (and --emulator wasn't given), else the emulator."""
    global SERIAL
    devs = devices()
    phones = [d for d in devs if not d.startswith("emulator-")]
    if phones and not want_emulator:
        SERIAL = phones[0]
        return False
    emus = [d for d in devs if d.startswith("emulator-")]
    if emus:
        SERIAL = emus[0]
        return False
    booted = boot()
    SERIAL = [d for d in devices() if d.startswith("emulator-")][0]
    return booted


def boot():
    avds = subprocess.run([EMULATOR, "-list-avds"], capture_output=True, text=True).stdout.split()
    if AVD not in avds:
        subprocess.run([AVDMANAGER, "create", "avd", "-n", AVD, "-k", IMAGE, "-d", "pixel_6", "--force"],
                       input="no\n", text=True, check=True, capture_output=True)
    subprocess.Popen([EMULATOR, "-avd", AVD, "-no-window", "-no-audio", "-no-boot-anim",
                      "-gpu", "swiftshader_indirect", "-no-snapshot"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(120):
        if any(d.startswith("emulator-") for d in devices()):
            break
        time.sleep(1)
    global SERIAL
    SERIAL = [d for d in devices() if d.startswith("emulator-")][0]
    for _ in range(240):
        if adb("shell", "getprop sys.boot_completed", check=False).strip() == "1":
            break
        time.sleep(1)
    else:
        raise RuntimeError("emulator didn't finish booting in 4 minutes")
    time.sleep(5)
    sh("settings put global window_animation_scale 0; settings put global transition_animation_scale 0; "
       "settings put global animator_duration_scale 0")
    return True


# ---------------------------------------------------------------- screen
def dump():
    sh("uiautomator dump /sdcard/ui.xml")
    xml = sh("cat /sdcard/ui.xml")
    return ET.fromstring(xml[xml.index("<?xml"):])


def bounds(node):
    x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds")))
    return x1, y1, x2, y2


def find(root, **attrs):
    for n in root.iter("node"):
        if all(n.get(k) == v for k, v in attrs.items()):
            return n
    return None


def tap(node):
    x1, y1, x2, y2 = bounds(node)
    sh("input tap %d %d" % ((x1 + x2) // 2, (y1 + y2) // 2))
    time.sleep(1)


def shot(name):
    os.makedirs(SHOTS, exist_ok=True)
    path = os.path.join(SHOTS, name + ".png")
    with open(path, "wb") as fh:
        fh.write(subprocess.run([ADB, "-s", SERIAL, "exec-out", "screencap", "-p"], capture_output=True, timeout=60).stdout)
    return path


def ensure_unlocked():
    """Wake the screen; stop early if a lock screen is still up (adb can't enter a PIN)."""
    sh("input keyevent KEYCODE_WAKEUP")
    time.sleep(1)
    locked = lambda: "isKeyguardShowing=true" in sh("dumpsys window")
    if locked():
        sh("wm dismiss-keyguard")                     # works when there's no PIN/pattern
        time.sleep(1)
    if locked():
        print("\nThe phone is locked. Unlock it (and keep the screen on), then run again.")
        print("Nothing was installed or changed.")
        sys.exit(2)
    sh("svc power stayon true")                       # don't let it sleep mid-run


def keyboard_shown():
    return bool(re.search(r"mInputShown=true|isInputViewShown=true", sh("dumpsys input_method")))


def status_bar_bottom():
    # The status bar's height in px from the framework's own dimension.
    density = int(re.search(r"(\d+)", sh("wm density").splitlines()[-1]).group(1))
    return int(24 * density / 160)


# ---------------------------------------------------------------- the server
class Server:
    def __init__(self):
        self.state = tempfile.mkdtemp(prefix="jarvis-ui-")
        self.fake_log = os.path.join(self.state, "fake-claude.jsonl")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.log_path = os.path.join(self.state, "server.log")
        desk = os.path.join(self.state, "desk-settings.json")
        with open(desk, "w") as fh:
            fh.write('{"model": "opus[1m]", "effortLevel": "high"}')
        os.chmod(FAKE_CLAUDE, 0o755)
        # Bound to 127.0.0.1 as always; the device reaches it through adb reverse.
        self.proc = subprocess.Popen(["python3", SERVER, "--port", str(self.port)],
                                     env=dict(os.environ, VOICE_AGENT_STATE_DIR=self.state,
                                              VOICE_AGENT_CLAUDE=FAKE_CLAUDE,
                                              VOICE_AGENT_PROJECTS_DIR=os.path.join(self.state, "projects"),
                                              VOICE_AGENT_CLAUDE_SETTINGS=desk,
                                              FAKE_CLAUDE_LOG=os.path.join(self.state, "fake-claude.jsonl")),
                                     stdout=open(self.log_path, "w"), stderr=subprocess.STDOUT, start_new_session=True)
        time.sleep(1.5)

    def api_state(self):
        import json, urllib.request
        return json.load(urllib.request.urlopen("http://127.0.0.1:%d/voice/api/state" % self.port, timeout=10))

    def events(self):
        with open(self.log_path) as fh:
            return re.findall(r'client: \{"event": "([\w-]+)"', fh.read())

    def log_lines(self):
        with open(self.log_path) as fh:
            return fh.read().splitlines()

    def close(self):
        try:
            os.killpg(self.proc.pid, 15)
        except OSError:
            pass
        shutil.rmtree(self.state, ignore_errors=True)


def write_prefs(xml):
    sh("am force-stop %s" % PKG)
    subprocess.run([ADB, "-s", SERIAL, "exec-in", "run-as", PKG, "sh", "-c",
                    "mkdir -p shared_prefs && cat > shared_prefs/jarvis.xml"], input=xml.encode(), check=True, timeout=30)


def screen_text():
    return " ".join(n.get("text") or "" for n in dump().iter("node") if n.get("package") == PKG)


def wait_text(want, secs=15):
    """Wait until [want] is somewhere on the app's screen."""
    until = time.time() + secs
    while time.time() < until:
        if want in screen_text():
            return True
        time.sleep(1)
    return False


def tap_text(text, secs=8):
    """Tap the node showing [text], any package (dialogs too), ignoring case: an
    exact match first, else one that starts with it ("Send" also starts
    "Sending…"). False if it never appears."""
    want = text.lower()
    until = time.time() + secs
    while time.time() < until:
        nodes = [n for n in dump().iter("node") if n.get("text")]
        hit = next((n for n in nodes if n.get("text").lower() == want), None)
        if hit is None:
            hit = next((n for n in nodes if n.get("text").lower().startswith(want)), None)
        if hit is not None:
            tap(hit)
            return True
        time.sleep(1)
    return False


def restore_prefs(xml):
    """Put the app's settings back (the server URL) after the run cleared them."""
    sh("am force-stop %s" % PKG)
    cmd = [ADB, "-s", SERIAL, "exec-in", "run-as", PKG, "sh", "-c",
           "mkdir -p shared_prefs && cat > shared_prefs/jarvis.xml"]
    subprocess.run(cmd, input=xml.encode(), check=True, timeout=30)
    same = lambda t: " ".join(t.split())              # adb may turn \n into \r\n
    for _ in range(3):
        time.sleep(0.5)
        back = adb("shell", "run-as %s cat shared_prefs/jarvis.xml" % PKG, check=False)
        if same(back) == same(xml):
            print("  settings restored", flush=True)
            return
    print("  WARNING: settings not restored; read back: %r" % back[-200:], flush=True)


# ---------------------------------------------------------------- the checks
results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print("  %s  %-44s %s" % ("ok  " if ok else "FAIL", name, detail), flush=True)
    return ok


def main():
    keep = "--keep" in sys.argv
    print("building…", flush=True)
    subprocess.run(["./gradlew", "--no-daemon", "-q", "assembleDebug"], cwd=os.path.join(REPO, "android"), check=True)
    print("device…", flush=True)
    booted = pick_device("--emulator" in sys.argv)
    model = sh("getprop ro.product.model").strip()
    print("  on %s (%s, Android %s)" % (model, SERIAL, sh("getprop ro.build.version.release").strip()), flush=True)
    ensure_unlocked()
    srv = Server()
    adb("reverse", "tcp:%d" % srv.port, "tcp:%d" % srv.port)
    try:
        saved = adb("shell", "run-as %s cat shared_prefs/jarvis.xml" % PKG, check=False)
        saved = saved if saved.lstrip().startswith("<?xml") else None
        adb("install", "-r", "-g", APK)                 # -g grants the runtime permissions
        sh("pm clear %s" % PKG)
        for perm in ("android.permission.RECORD_AUDIO", "android.permission.POST_NOTIFICATIONS",
                     "android.permission.BLUETOOTH_CONNECT"):
            sh("pm grant %s %s" % (PKG, perm))
        sh("appops set %s SYSTEM_ALERT_WINDOW allow" % PKG)   # the floating bubble's "Display over other apps"
        sh("am start -W -n %s/.android.MainActivity" % PKG)
        time.sleep(2)

        # 1. layout (v0.8: no URL box on the main screen; it's in Settings,
        #    and asked for on the first Start)
        root = dump()
        shot("1-start")
        title = find(root, text="Jarvis", package=PKG)
        check("title below the status bar", title is not None and bounds(title)[1] >= status_bar_bottom(),
              "top=%s" % (bounds(title)[1] if title is not None else None))
        check("no URL box on the main screen", find(root, **{"content-desc": "Server URL", "package": PKG}) is None)
        check("a Commands button", find(root, text="Commands", package=PKG) is not None)

        # 2. the first Start asks for the server URL, with a keyboard
        tap(find(root, text="Start", package=PKG))
        time.sleep(1)
        box = find(dump(), **{"content-desc": "Server URL", "package": PKG})
        check("first Start asks for the server URL", box is not None and box.get("enabled") == "true", "")
        if box is not None:
            tap(box)
        check("tapping the URL box opens the keyboard", keyboard_shown())
        shot("2-keyboard")

        # 3. typing
        url = "http://127.0.0.1:%d/voice" % srv.port
        sh("input text '%s'" % url)
        time.sleep(1)
        box = find(dump(), **{"content-desc": "Server URL", "package": PKG})
        check("typed text is in the box", box is not None and box.get("text") == url, repr(box.get("text") if box is not None else None))
        sh("input keyevent 111")                        # Escape: hide the keyboard
        time.sleep(1)
        shot("3-typed")

        # 4. Save connects
        tap_text("Save")
        time.sleep(6)
        shot("4-started")
        ev = srv.events()
        check("Save, then Jarvis starts and reaches the server", "app-start" in ev and "app-mic" in ev, ",".join(ev[:6]))
        root = dump()
        check("Stop appears and the orb reads Talk", find(root, text="Stop", package=PKG) is not None
              and find(root, text="Talk", package=PKG) is not None)

        # 5. talk (the emulator's mic is silent, so it should give up with a buzz)
        tap(find(root, text="Talk", package=PKG))
        time.sleep(11)
        shot("5-talk")
        ev = srv.events()
        check("Talk listens, then gives up on silence", "listening" in ev and "auto-end" in ev, ",".join(ev[-5:]))

        # 6. what happens while the app isn't on screen shows when you come back
        #    (25 Sep: lines from a locked phone never appeared), via the
        #    notification's own Talk button.
        sh("input keyevent KEYCODE_HOME")
        time.sleep(1)
        sh("cmd statusbar expand-notifications")
        time.sleep(2)
        # The notification is low-importance, so with others above it the
        # shade shows it collapsed and hides its buttons (29 Sep 2026: this
        # step failed on v0.5 and v0.6 alike). Expand it first.
        for row in dump().iter("node"):
            if row.get("resource-id") != "com.android.systemui:id/expandableNotificationRow":
                continue
            if find(row, text="Jarvis") is not None:
                expand = find(row, **{"content-desc": "Expand"})
                if expand is not None:
                    tap(expand)
                break
        talk = find(dump(), text="Talk")
        check("notification has a Talk button", talk is not None)
        if talk is not None:
            tap(talk)
        sh("cmd statusbar collapse")
        time.sleep(11)
        sh("am start -W -n %s/.android.MainActivity" % PKG)
        time.sleep(2)
        shot("6-back")
        root = dump()
        log_text = " ".join(n.get("text") or "" for n in root.iter("node") if n.get("package") == PKG)
        check("lines from while away are shown on return", log_text.count("didn't hear anything") >= 2,
              "%d of 2" % log_text.count("didn't hear anything"))

        # 7. typed: the text box, for when talking isn't possible (v0.7)
        msg = find(root, **{"content-desc": "Message", "package": PKG})
        check("the message box exists", msg is not None)
        tap(msg)
        sh("input text 'hello%sfrom%sthe%semulator'" % ("%s", "%s", "%s"))
        time.sleep(1)
        sh("input keyevent 111")
        time.sleep(1)
        tap_text("Send")
        check("a typed message gets its reply on screen", wait_text("Hello from the fake."), ",".join(srv.events()[-4:]))
        shot("7-typed")

        # 7b. messenger layout: yours on the right, Jarvis's on the left
        root = dump()
        texts = [n for n in root.iter("node") if n.get("package") == PKG and n.get("text")]
        mine = next((n for n in texts if n.get("text").lower() == "hello from the emulator"), None)
        theirs = next((n for n in texts if n.get("text") == "Hello from the fake."), None)
        width = int(sh("wm size").split()[-1].split("x")[0])
        check("your message on the right, Jarvis's on the left", mine is not None and theirs is not None
              and bounds(mine)[2] > width * 0.8 and bounds(theirs)[0] < width * 0.2,
              "%s %s" % (mine.get("bounds") if mine is not None else None, theirs.get("bounds") if theirs is not None else None))

        # 7c. voice commands: the button's list, and the spoken one
        tap_text("Commands")
        check("Commands lists the voice commands", wait_text("Compact this chat", 5) or "compact this chat" in
              " ".join(n.get("text") or "" for n in dump().iter("node")).lower())
        time.sleep(1)
        shot("7c-commands")
        tap_text("Close")
        tap(find(dump(), **{"content-desc": "Message", "package": PKG}))
        sh("input text 'voice%scommands'" % "%s")
        sh("input keyevent 111")
        time.sleep(1)
        calls = len(open(srv.fake_log).read().splitlines()) if os.path.exists(srv.fake_log) else 0
        tap_text("Send")
        check("saying \"voice commands\" answers with the list, not Claude", wait_text("Here's what you can say", 15)
              and (len(open(srv.fake_log).read().splitlines()) if os.path.exists(srv.fake_log) else 0) == calls)

        # 8. a yes/no question: Yes/No buttons, and a tap answers it
        tap(find(dump(), **{"content-desc": "Message", "package": PKG}))
        sh("input text 'please%sask%sme%sfirst'" % ("%s", "%s", "%s"))
        sh("input keyevent 111")
        time.sleep(1)
        tap_text("Send")
        asked = wait_text("Yes or no?")
        shot("8-question")
        check("a question shows Yes/No buttons", asked and find(dump(), text="Yes", package=PKG) is not None)
        if asked:
            tap(find(dump(), text="Yes", package=PKG))
        check("tapping Yes answers it", wait_text("You said yes."), ",".join(srv.events()[-4:]))

        # 9. the model, from Settings
        tap_text("Settings")
        time.sleep(1)
        shot("9a-settings")
        tapped = tap_text("Model")
        picked = tapped and tap_text("Sonnet")
        time.sleep(2)
        shot("9-model")
        check("Settings -> Model -> Sonnet reaches the server", picked and srv.api_state()["settings"]["model"] == "sonnet",
              str(srv.api_state()["settings"]["model"]))

        # 9b. the server URL and the headset mic are in Settings
        tap_text("Settings")
        text = " ".join(n.get("text") or "" for n in dump().iter("node"))
        check("Settings has the server URL and the headset mic", "Server URL" in text and "127.0.0.1" in text and "Headset mic" in text, "")
        tap_text("Close")

        # 10. a new chat, and the old one back from Chats
        first = srv.api_state()["session"]
        tap_text("New chat")
        time.sleep(2)
        check("New chat starts a fresh one", first and srv.api_state()["session"] is None and wait_text("new chat", 5))
        tap_text("Chats")
        listed = tap_text("hello from the emulator")
        time.sleep(3)
        shot("10-chats")
        check("the old chat is listed and reopens", listed and srv.api_state()["session"] == first and wait_text("continuing", 5))

        # 10b. Claude Code's built-ins from buttons: /compact, and /usage's plan limits
        tap_text("Chats")
        time.sleep(1)
        shot("10a-chats-sheet")
        asked = tap_text("Compact") and wait_text("Compact this chat?", 5)
        shot("10a-compact-confirm")
        asked = asked and tap_text("Compact")
        check("Chats -> Compact compacts the chat", asked and wait_text("compacted: was 1k tokens", 15),
              [l for l in srv.log_lines() if "compacted" in l][-1:])
        tap_text("Settings")
        time.sleep(1)
        sh("input swipe 540 2000 540 900 300")            # Usage is below the fold of the Settings sheet
        time.sleep(1)
        opened = tap_text("Usage") and tap_text("Plan limits")
        shot("10b-plan")
        check("Settings -> Usage -> Plan limits shows Claude Code's /usage", opened and wait_text("12% used", 15))
        tap_text("Close")

        # 10c. the floating bubble: leaving the app while Jarvis runs shows a
        #      small orb over other apps (an overlay window, "JarvisBubble");
        #      tapping it comes back. Without "Display over other apps" it falls
        #      back to picture-in-picture (v0.8).
        sh("input keyevent KEYCODE_HOME")
        time.sleep(3)
        frame = None
        for _ in range(6):
            m = re.search(r"u0 JarvisBubble\}.*? frame=\[(\d+),(\d+)\]\[(\d+),(\d+)\]", sh("dumpsys window windows"), re.S)
            if m:
                frame = [int(v) for v in m.groups()]
                break
            time.sleep(1)
        shot("10c-bubble")
        density = int(re.search(r"(\d+)", sh("wm density")).group(1)) / 160
        check("leaving the app shows a small floating bubble", frame is not None and frame[2] - frame[0] <= 90 * density,
              str(frame))
        if frame:
            sh("input tap %d %d" % ((frame[0] + frame[2]) // 2, (frame[1] + frame[3]) // 2))
            time.sleep(3)
        check("tapping the bubble opens Jarvis, and the bubble goes", find(dump(), text="Commands", package=PKG) is not None
              and "JarvisBubble" not in sh("dumpsys window windows"))
        sh("appops set %s SYSTEM_ALERT_WINDOW deny" % PKG)
        sh("input keyevent KEYCODE_HOME")                     # as when coming back from the system's page:
        time.sleep(1)
        sh("am start -W -n %s/.android.MainActivity" % PKG)   # onResume re-reads the permission
        time.sleep(1)
        sh("input keyevent KEYCODE_HOME")
        pinned = False
        for _ in range(8):
            # uiautomator doesn't see picture-in-picture windows: ask the window manager
            if re.search(r"A=\d+:%s[^\n]*mode=pinned" % re.escape(PKG), sh("dumpsys activity activities")):
                pinned = True
                break
            time.sleep(1)
        check("without the permission, picture-in-picture instead", pinned)
        sh("am start -W -n %s/.android.MainActivity" % PKG)
        time.sleep(3)
        check("back in the app, the full screen returns", find(dump(), text="Commands", package=PKG) is not None)

        tap(find(dump(), text="Stop", package=PKG))
        time.sleep(2)
        check("Stop stops", "app-stop" in srv.events() and find(dump(), text="Start", package=PKG) is not None)

        # 11. hang up: as a phone call, the end-call key ends Jarvis. The
        #     emulator has no Bluetooth headset, so the call is forced
        #     (callTest); the end-call key reaches it through Telecom the same
        #     way a headset's button does.
        write_prefs("<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map>\n"
                    "    <string name=\"url\">%s</string>\n    <boolean name=\"headsetMic\" value=\"true\" />\n"
                    "    <boolean name=\"callTest\" value=\"true\" />\n    <boolean name=\"askedOverlay\" value=\"true\" />\n</map>\n" % url)
        sh("am start -W -n %s/.android.MainActivity" % PKG)
        time.sleep(2)
        tap(find(dump(), text="Start", package=PKG))
        time.sleep(8)
        telecom = sh("dumpsys telecom")
        in_call = "app.jarvisvoice" in telecom and re.search(r"state[=:] ?ACTIVE", telecom) is not None
        shot("11-call")
        check("Start places Jarvis as a call", in_call, [l for l in srv.log_lines() if "app-mic" in l][-1:])
        sh("input keyevent KEYCODE_ENDCALL")
        time.sleep(4)
        ev = srv.events()
        check("the end-call key hangs up", "hangup" in ev and find(dump(), text="Start", package=PKG) is not None,
              ",".join(ev[-4:]))
    finally:
        sh("svc power stayon false")
        if saved:
            restore_prefs(saved)
        adb("reverse", "--remove", "tcp:%d" % srv.port, check=False)
        srv.close()
        if booted and not keep:
            adb("emu", "kill", check=False)
    failed = [n for n, ok in results if not ok]
    print("\n%d passed, %d failed. Screenshots: %s" % (len(results) - len(failed), len(failed), SHOTS))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
