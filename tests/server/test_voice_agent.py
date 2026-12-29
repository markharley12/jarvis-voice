#!/usr/bin/env python3
"""Regression tests for the voice agent (Jarvis). Run before and after any change.

    ~/.venvs/wakeword/bin/python3 tests/server/test_voice_agent.py
    ... test_voice_agent.py --fast          # skip the headless-browser scenarios
    ... test_voice_agent.py -k wake         # only tests whose name contains "wake"
    ... test_voice_agent.py --no-audio      # no piper, wake-word venv or Chrome here: skip what needs them

Why this exists (24 Sep 2026): several fixes that day each worked, and each
was found by a phone test that happened after it had shipped. Every test
below replays a real failure, named in its docstring, so a later change
can't quietly bring one back.

Three layers, cheapest first:
  1. logic      -- the yes/no classifier and the permission rules, imported directly
  2. server     -- a throwaway server on a spare port and a temp state dir:
                   HTTP guards, and /api/wake fed piper-spoken audio
  3. browser    -- headless Chrome with a fake mic playing a wav, driving the
                   real page (browser_scenario.cjs). /api/turn is faked there,
                   so Claude never runs and nothing costs a turn.

Test audio is spoken by piper and cached in ~/.cache/voice-agent-tests (it's
deterministic, so it is made once). Needs: the wakeword venv (numpy, scipy,
openwakeword), piper, node, and Google Chrome with playwright-core.
Nothing here touches the live service, its state or its session.
"""
import contextlib
import fcntl
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "server")
SERVER = os.path.join(SCRIPTS, "voice_agent_server.py")
WORKER = os.path.join(SCRIPTS, "wake_word_worker.py")
# A throwaway working folder, set before the import so the test process and
# the test servers it starts agree on it. Scripts/ stands for a deployment
# that keeps its own scripts in the working folder, asked about like .claude/.
os.environ["VOICE_AGENT_WORKDIR"] = tempfile.mkdtemp(prefix="voice-test-work-")
os.environ["VOICE_AGENT_ASK_DIRS"] = "Scripts,.claude"
os.environ["VOICE_AGENT_USER"] = "Sam"
# On a computer with no voice (GitHub's, or a cloud agent's) a buzz stands in for piper's speech.
NO_AUDIO = "--no-audio" in sys.argv
if NO_AUDIO:
    os.environ["VOICE_AGENT_PIPER"] = os.path.join(HERE, "fake_piper.py")
SCENARIO = os.path.join(HERE, "browser_scenario.cjs")
FAKE_CLAUDE = os.path.join(HERE, "fake_claude.py")
HOME = os.path.expanduser("~")
PIPER = os.environ.get("PIPER", os.path.join(HOME, ".local", "piper", "piper"))
VOICE = os.environ.get("PIPER_VOICE", os.path.join(HOME, ".local", "piper-voices", "en_GB-alan-medium.onnx"))
CACHE = os.environ.get("VOICE_TEST_CACHE", os.path.join(HOME, ".cache", "voice-agent-tests"))

sys.path.insert(0, SCRIPTS)
import voice_agent_server as vas            # noqa: E402  (the logic layer imports it)

PHRASES = {
    "hey_jarvis": "Hey Jarvis.",
    "weather": "Hey, what's the weather like this afternoon?",
    "git": "Can you check the git status of the notes repo for me please?",
    "chicken": "I'll have the chicken and a glass of water, thanks.",
    "jam": "Jar of jam, service is on, have this.",
}


# ---------------------------------------------------------------- audio fixtures
def np():
    import numpy
    return numpy


def speech(key):
    """A phrase spoken by piper, as float samples at 48 kHz, silence trimmed."""
    n = np()
    from scipy.signal import resample_poly
    os.makedirs(CACHE, exist_ok=True)
    raw = os.path.join(CACHE, key + ".raw.wav")
    if not os.path.exists(raw):
        subprocess.run([PIPER, "-m", VOICE, "-f", raw], input=PHRASES[key].encode(),
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with wave.open(raw) as w:
        x = n.frombuffer(w.readframes(w.getnframes()), n.int16).astype(float)
        rate = w.getframerate()
    y = resample_poly(x, 48000, rate)
    idx = n.where(n.abs(y) > 200)[0]
    return y[idx[0]:idx[-1]]


def noise(seconds, seed=0):
    return np().random.default_rng(seed).normal(0, 30, int(48000 * seconds))


def write_wav(name, parts, rate=48000):
    """Concatenate parts (float arrays at 48 kHz) into a wav; resample if rate != 48k."""
    n = np()
    z = n.concatenate(parts)
    if rate != 48000:
        from scipy.signal import resample_poly
        z = resample_poly(z, rate, 48000)
    path = os.path.join(CACHE, name + ".wav")
    with wave.open(path, "wb") as o:
        o.setnchannels(1)
        o.setsampwidth(2)
        o.setframerate(rate)
        o.writeframes(n.clip(z, -32768, 32767).astype(n.int16).tobytes())
    return path


def mic(name):
    """The fake-microphone recordings the browser scenarios play."""
    gap = lambda s: noise(s, seed=len(name))
    talk = [speech("git"), gap(0.1), speech("chicken"), gap(0.1), speech("weather")]
    if name == "wake-silence":        # "Hey Jarvis", then nothing
        parts = [gap(3), speech("hey_jarvis"), gap(20)]
    elif name == "wake-talk-on":      # "Hey Jarvis" and straight on talking, no pause
        parts = [gap(3), speech("hey_jarvis"), gap(0.15)] + talk + [gap(15)]
    elif name == "no-wake":           # ordinary speech, including a near miss
        parts = [gap(2)] + talk + [gap(0.5), speech("jam"), gap(8)]
    elif name == "talk":              # plain speech for push-to-talk
        parts = [gap(1)] + talk + [gap(10)]
    else:
        raise KeyError(name)
    return write_wav("mic-" + name, parts)


def pcm16k(key, pad=True):
    """A phrase as 16 kHz 16-bit PCM bytes, as the phone sends to /api/wake."""
    n = np()
    parts = ([noise(0.5)] if pad else []) + [speech(key)] + ([noise(1)] if pad else [])
    path = write_wav("pcm-" + key, parts, rate=16000)
    with wave.open(path) as w:
        return w.readframes(w.getnframes())


# ---------------------------------------------------------------- test server
class TestServer:
    def __init__(self, state=None):
        self.state = state or tempfile.mkdtemp(prefix="voice-test-state-")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.log_path = os.path.join(self.state, "server.log")
        # Claude is faked (fake_claude.py), so no test can ever start a real
        # turn; its transcripts go to a temp projects folder, and "Default"
        # reads a temp copy of the desk settings.
        self.projects = os.path.join(self.state, "projects")
        self.fake_log = os.path.join(self.state, "fake-claude.jsonl")
        desk = os.path.join(self.state, "desk-settings.json")
        with open(desk, "w") as fh:
            json.dump({"model": "opus[1m]", "effortLevel": "high"}, fh)
        os.chmod(FAKE_CLAUDE, 0o755)
        env = dict(os.environ, VOICE_AGENT_STATE_DIR=self.state, VOICE_AGENT_CLAUDE=FAKE_CLAUDE,
                   VOICE_AGENT_PROJECTS_DIR=self.projects, VOICE_AGENT_CLAUDE_SETTINGS=desk,
                   FAKE_CLAUDE_LOG=self.fake_log, VOICE_AGENT_ANSWER_RETRY="0.3",
                   FAKE_CLAUDE_TROUBLE=os.path.join(self.state, "trouble"),
                   JARVIS_INBOX_CONFIG=os.path.join(self.state, "inbox-conf.json"),   # never the user's own
                   JARVIS_BUILDER_CONFIG=os.path.join(self.state, "builder-conf.json"),
                   FAKE_DRIVE=os.path.join(self.state, "drive.json"))
        self.proc = subprocess.Popen(["python3", SERVER, "--port", str(self.port)], env=env,
                                     stdout=open(self.log_path, "w"), stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self.base = "http://127.0.0.1:%d" % self.port
        for _ in range(50):
            try:
                self.get("/voice/api/state")
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("test server didn't start:\n" + self.log())

    def get(self, path):
        return json.load(urllib.request.urlopen(self.base + path, timeout=10))

    def post(self, path, data=b"", headers=None):
        h = {"X-Voice-Agent": "1"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method="POST", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None

    def get_private(self, path):
        """A GET with the header the history endpoints need. Returns (code, body)."""
        req = urllib.request.Request(self.base + path, headers={"X-Voice-Agent": "1"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, None

    def turns(self):
        with open(os.path.join(self.state, "turns.jsonl")) as fh:
            return [json.loads(l) for l in fh]

    def fake_calls(self):
        """What the fake claude was run with: argv and the message, one per turn."""
        try:
            with open(self.fake_log) as fh:
                return [json.loads(l) for l in fh]
        except OSError:
            return []

    def write_transcript(self, project, sid, entries):
        folder = os.path.join(self.projects, project)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, sid + ".jsonl")
        with open(path, "w") as fh:
            for e in entries:
                fh.write(json.dumps(e, separators=(",", ":")) + "\n")
        return path

    def log(self):
        with open(self.log_path) as fh:
            return fh.read()

    def stop(self):
        try:
            os.killpg(self.proc.pid, 15)     # the server and its wake worker
        except OSError:
            pass
        self.proc.wait(timeout=5)

    def close(self):
        self.stop()
        shutil.rmtree(self.state, ignore_errors=True)


def stream_wake(srv, pcm, chunk=16000):
    """Send PCM to /api/wake in 0.5s chunks, as the page does. Returns the replies."""
    out = []
    for i in range(0, len(pcm), chunk):
        code, body = srv.post("/voice/api/wake", pcm[i:i + chunk],
                              {"Content-Type": "audio/l16", "X-Wake-Reset": "1" if i == 0 else "0"})
        assert code == 200, "HTTP %s" % code
        out.append(body)
    return out


def playwright_core():
    """$PLAYWRIGHT_CORE, else a global npm install (playwright-core itself, or
    the copy inside @playwright/cli), else leave it to node."""
    if os.environ.get("PLAYWRIGHT_CORE"):
        return os.environ["PLAYWRIGHT_CORE"]
    try:
        root = subprocess.run(["npm", "root", "-g"], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return "playwright-core"
    for sub in ("playwright-core", os.path.join("@playwright", "cli", "node_modules", "playwright-core")):
        if root and os.path.isdir(os.path.join(root, sub)):
            return os.path.join(root, sub)
    return "playwright-core"


def browser(srv, mic_name, scenario):
    r = subprocess.run(["node", SCENARIO, srv.base, mic(mic_name), scenario],
                       capture_output=True, text=True, timeout=120,
                       env=dict(os.environ, PLAYWRIGHT_CORE=playwright_core()))
    lines = [l for l in r.stdout.splitlines() if l.startswith("{")]
    assert lines, "no result from browser_scenario.cjs:\n" + r.stdout + r.stderr
    out = json.loads(lines[-1])
    assert "fatal" not in out, out.get("fatal")
    assert not out["errors"], "page errors: %s" % out["errors"]
    return out


def events(out, name):
    return [e for e in out["events"] if e.get("event") == name]


# ---------------------------------------------------------------- 1. logic
def test_classify_yes_no():
    """Only a short, clear yes approves; a no carries the user's words back (23 Sep)."""
    for said in ("yes", "Yeah go ahead", "ok", "Sure."):
        assert vas.classify(said)[1] == "yes", said
    for said in ("no", "", "yes but don't", "no, use the other file", "wait",
                 "yes yes yes this is a long sentence that is too long"):
        assert vas.classify(said)[1] == "no", said
    assert "use the other file" in vas.classify("no, use the other file")[0]["message"]


def test_classify_not_an_answer():
    """Words with no yes or no in them aren't an answer: on 24 Sep "This is a
    continuation of the long test", said ~50s after a missed question, was filed
    as "Not approved". Now it's "other", passed on as his message, and still
    never runs the action."""
    response, verdict = vas.classify("This is a continuation of the long test.")
    assert verdict == "other", verdict
    assert response["behavior"] == "deny"
    assert "continuation of the long test" in response["message"]
    assert "didn't answer" in response["message"]
    for said in ("no", "no, use the other file", "stop"):
        assert vas.classify(said)[1] == "no", said


def test_permission_rules():
    """Voice sessions: edits scoped to the working folder, ASK_DIRS asked,
    every shell command asked, sudo / git push / rm -r refused. Until 24 Sep a
    bare Edit allow let a voice session write anywhere in the home folder unasked."""
    assert "Edit" not in vas.ALLOWED_TOOLS and "Write" not in vas.ALLOWED_TOOLS
    for rule in vas.ALLOWED_TOOLS:
        if rule.startswith(("Edit(", "Write(")):
            assert vas.REPO in rule, rule
    for need in ("Bash", "WebFetch", "WebSearch"):
        assert need in vas.ASK_RULES, need
    for sub in ("/Scripts/**", "/.claude/**"):
        for tool in ("Edit", "Write"):
            assert any(r.startswith(tool + "(") and r.endswith(sub + ")") for r in vas.ASK_RULES), tool + sub
    for bad in ("sudo", "git push", "rm -r", "rm -rf"):
        assert "Bash(%s:*)" % bad in vas.DENY_RULES, bad
    for gone in ("Task", "Artifact", "CronCreate", "SendMessage"):
        assert gone in vas.DISALLOWED_TOOLS, gone


def test_command_levels():
    """Approval levels (16 Oct 2026, "the amount of things that you ask me,
    yes or no, is a bit high"): the level at which a shell command stops being
    asked about. 2 is a look at a file, 3 anything read-only, 4 the rest, and
    5 is never unasked. Anything the check can't follow counts as the rest."""
    cases = {
        2: ["cat notes.md", "head -n 20 Routine/Budget.md", "tail -5 log.txt", "grep -rn holiday .",
            "ls -la ~/Documents", "wc -l *.md", "grep -n foo a.md | head -5", "ls x 2>/dev/null",
            "cd /home/sam/notes && cat TODO.md", "sed -n '10,40p' notes.md", "tail -n 5 f 2>&1",
            "grep 'a|b' file", "cat a.md; wc -l a.md"],
        3: ["git status", "git -C /home/sam/notes log --oneline -5", "git diff HEAD~1",
            "git branch -a", "git remote -v", "git stash list", "date", "find . -name '*.md'",
            "du -sh Data", "systemctl --user status voice-agent", "journalctl --user -u voice-agent -n 50",
            "sort names.txt | head", "grep -c x f | sort -n", "jq .model state.json", "echo hello"],
        4: ["cat a > b", "cat a >> b", "tee out.txt", "python3 Scripts/catch_up.py", "rm notes.md",
            "git commit -m x", "git branch new-thing", "git tag v1", "git -c core.pager=evil log",
            "git diff --output=x", "find . -delete", "find . -exec cat {} ;", "sort -o out in",
            "sort -rno out in", "tail -f log", "journalctl -f", "journalctl --vacuum-size=1G",
            "echo $(cat x)", "cat `ls`", "ls &", "cat <(ls)", "ls\ncat x", "ls # ; touch x",
            "sed -i s/a/b/ f", "sed -n 'w out' f", "xargs cat", "FOO=1 cat x", "/bin/cat x",
            "awk '{print}' f", "ls | xargs touch", "systemctl --user restart voice-agent", "date -s 10:00",
            "cd a b", "uniq in out", "cat 'unterminated", "", "true"],
        5: ["bash -c 'sudo reboot'", "find . | xargs rm -r", "eval git push"],
    }
    for want, commands in cases.items():
        for c in commands:
            assert vas.command_level(c) == want, (c, vas.command_level(c), want)


def test_refused_at_every_level():
    """sudo, git push and rm -r never run, whatever the level, including the
    forms the deny rules' prefixes miss (`git -C dir push`, `rm -fr`)."""
    for c in ("sudo true", "git push", "git -C /x push origin main", "git --no-pager push", "rm -fr x",
              "rm -R x", "rm --recursive x", "rm -r x", "ls && sudo reboot", "cat a | sudo tee b"):
        assert vas.refused(c), c
        for level in (1, 2, 3, 4):
            got = vas.auto_decision({"tool_name": "Bash", "input": {"command": c}}, level)
            assert got and got["behavior"] == "deny" and "Refused" in got["message"], (c, level, got)
    for c in ("rm -f x", "git log --grep push", "grep -r sudo .", "git status", "echo rm -r"):
        assert not vas.refused(c), c
    for rule in ("Bash(rm -fr:*)", "Bash(rm -R:*)", "Bash(rm --recursive:*)"):
        assert rule in vas.DENY_RULES, rule


def test_auto_decision_by_level():
    """What each level answers without asking. Level 1 asks about everything,
    even a look at a file; 4 asks about nothing it can see plainly."""
    def decide(tool, level, **inp):
        got = vas.auto_decision({"tool_name": tool, "input": inp}, level)
        return got["behavior"] if got else "ask"

    table = [  # tool, input, levels 1..4
        ("Bash", {"command": "cat notes.md"}, ["ask", "allow", "allow", "allow"]),
        ("Bash", {"command": "git status"}, ["ask", "ask", "allow", "allow"]),
        ("Bash", {"command": "git commit -m x"}, ["ask", "ask", "ask", "allow"]),
        ("Bash", {"command": "bash -c 'sudo reboot'"}, ["ask", "ask", "ask", "ask"]),
        ("WebFetch", {"url": "https://example.com"}, ["ask", "ask", "allow", "allow"]),
        ("WebSearch", {"query": "weather"}, ["ask", "ask", "allow", "allow"]),
        ("Edit", {"file_path": "/home/x/.claude/settings.json"}, ["ask", "ask", "ask", "allow"]),
        ("mcp__claude_ai_Gmail__send_message", {}, ["ask", "ask", "ask", "allow"]),
    ]
    for tool, inp, want in table:
        got = [decide(tool, level, **inp) for level in (1, 2, 3, 4)]
        assert got == want, (tool, inp, got, want)
    allowed = vas.auto_decision({"tool_name": "Bash", "input": {"command": "ls"}}, 2)
    assert allowed["updatedInput"] == {"command": "ls"}, allowed
    assert vas.approval_level({}) == 2 and vas.approval_level({"approval": 9}) == 2
    assert vas.approval_level({"approval": 4}) == 4


def test_turn_command_approval_levels():
    """Levels 2-4 run with the same rules (the server answers what it may);
    level 1 adds ask rules for reads, edits and everything the desk settings
    allow outright, such as a Gmail tool, since those never reach the server."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"model": "opus[1m]", "permissions": {"allow": [
            "Bash(git status:*)", "mcp__claude_ai_Gmail__search_threads", "Skill(update-config)"]}}, fh)
    old = vas.CLAUDE_SETTINGS
    vas.CLAUDE_SETTINGS = fh.name

    def ask(state):
        cmd = vas.turn_command(state)
        return json.loads(cmd[cmd.index("--settings") + 1])["permissions"]

    try:
        for level in (2, 3, 4):
            assert ask({"approval": level}) == {"ask": vas.ASK_RULES, "deny": vas.DENY_RULES}, level
        assert ask({}) == ask({"approval": 2})
        rules = ask({"approval": 1})
        assert rules["deny"] == vas.DENY_RULES
        for need in vas.ASK_RULES + ["Read", "Glob", "Grep", "Edit", "Write", "Skill",
                                     "mcp__claude_ai_Gmail__search_threads", "Skill(update-config)"]:
            assert need in rules["ask"], need
        assert "Bash(git status:*)" not in rules["ask"], "Bash is already asked about as a whole"
    finally:
        vas.CLAUDE_SETTINGS = old
        os.unlink(fh.name)


def test_page_constants():
    """Guards on numbers that were each set by a failure."""
    page = vas.PAGE
    assert "const n = 240000" in page, "keep-alive loop must stay 30s: at 5s the headset button never arrived (23 Sep)"
    assert "Date.now() - lastAutoSend < 2000" in page, "a Send tap just after auto-send must not interrupt (24 Sep)"
    assert "wake.floor" in page, "the recording must start from the wake listener's noise floor (24 Sep)"
    assert "wakeStarting" in page, "a second 👂 tap while starting must be ignored (24 Sep)"
    assert "requestPictureInPicture" in page, "the 🖼 floating window (screen-off experiment, 24 Sep)"
    assert "question-reminder" in page and "❓ Yes or no?" in page, \
        "a waiting question must repeat its beep and show in the floating window (24 Sep)"
    assert "verdict === 'other'" in page, "the page must show a not-an-answer verdict (24 Sep)"


def test_page_script_parses():
    """The page's JavaScript is valid (a syntax error kills the whole page)."""
    import re
    js = re.search(r"<script>(.*)</script>", vas.PAGE, re.S).group(1)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(js)
    try:
        r = subprocess.run(["node", "--check", fh.name], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    finally:
        os.unlink(fh.name)


def test_turn_command_model_and_effort():
    """Default passes the desk's own model explicitly: a resumed chat otherwise
    keeps the model it last ran with (model-config docs), so one message on
    Sonnet would have stuck (30 Sep 2026). Effort is only passed when chosen."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"model": "opus[1m]", "effortLevel": "high"}, fh)
    old = vas.CLAUDE_SETTINGS
    vas.CLAUDE_SETTINGS = fh.name
    try:
        cmd = vas.turn_command({})
        assert cmd[cmd.index("--model") + 1] == "opus[1m]", cmd
        assert cmd[cmd.index("--effort") + 1] == "medium" and "--resume" not in cmd
        cmd = vas.turn_command({"model": "sonnet", "effort": "low", "session_id": "abc"})
        assert cmd[cmd.index("--model") + 1] == "sonnet"
        assert cmd[cmd.index("--effort") + 1] == "low"
        assert cmd[cmd.index("--resume") + 1] == "abc"
        vas.CLAUDE_SETTINGS = fh.name + ".missing"
        cmd = vas.turn_command({})
        assert cmd[cmd.index("--model") + 1] == "default", "no desk setting: the account default"
    finally:
        vas.CLAUDE_SETTINGS = old
        os.unlink(fh.name)
    assert [m for m, _ in vas.MODELS] == ["", "opus", "sonnet", "fable", "haiku"]
    assert [e for e, _ in vas.EFFORTS] == ["", "low", "medium", "high", "xhigh", "max"]


def test_transcript_reading():
    """The history shows what was said, not the machinery: tool calls and
    results, thinking, subagents, meta lines and command output are left out;
    a slash command shows as one line; the voice reminder put in front of a
    desk chat's messages is hidden; a name given beats Claude's own title."""
    lines = [
        {"type": "user", "message": {"content": "What's on today?"}, "timestamp": "t1", "cwd": "/x"},
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Two things."}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "file"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Gym and groceries."}]}},
        {"type": "user", "isMeta": True, "message": {"content": "meta"}},
        {"type": "user", "isSidechain": True, "message": {"content": "subagent prompt"}},
        {"type": "user", "message": {"content": "<local-command-caveat>Caveat: ...</local-command-caveat>"}},
        {"type": "user", "message": {"content": "<command-name>/model</command-name>\n"
                                                "<command-message>model</command-message>\n"
                                                "<command-args>sonnet</command-args>"}},
        {"type": "user", "message": {"content": "<local-command-stdout>Set model</local-command-stdout>"}},
        {"type": "user", "message": {"content": vas.VOICE_REMINDER + "\n\nAnd tomorrow?"}},
        {"type": "user", "isCompactSummary": True, "message": {"content": "summary..."}},
        {"type": "custom-title", "customTitle": "Plans"},
        {"type": "ai-title", "aiTitle": "Daily plans"},
        {"type": "cost-state", "totalCostUSD": 1.5},
        {"type": "assistant", "message": {"model": "claude-x", "content": [{"type": "text", "text": "Nothing yet."}],
                                          "usage": {"input_tokens": 5, "cache_read_input_tokens": 100,
                                                    "cache_creation_input_tokens": 20}}},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
        for l in lines:
            fh.write(json.dumps(l, separators=(",", ":")) + "\n")
    try:
        got = [(m["who"], m["text"]) for m in vas.read_transcript(fh.name)]
        assert got == [("you", "What's on today?"), ("claude", "Two things.\n\nGym and groceries."),
                       ("tool", "/model sonnet"), ("you", "And tomorrow?"),
                       ("tool", "(earlier conversation summarised)"), ("claude", "Nothing yet.")], got
        meta = vas.session_meta(fh.name)
        assert meta["title"] == "Plans", meta
        assert meta["first"] == "What's on today?" and meta["prompts"] == 2, meta
        assert meta["context"] == 125 and meta["cost"] == 1.5 and meta["model"] == "claude-x", meta
    finally:
        os.unlink(fh.name)


# ---------------------------------------------------------------- 2. server
def text_turn(srv, text):
    """A typed turn, as the app's text box sends it. Returns the streamed events."""
    req = urllib.request.Request(srv.base + "/voice/api/turn", data=json.dumps({"text": text}).encode(),
                                 method="POST", headers={"X-Voice-Agent": "1",
                                                         "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return [json.loads(l) for l in r.read().decode().splitlines() if l.strip()]


def json_body(obj):
    return json.dumps(obj).encode()


def test_worker_scores_phrases():
    """The detector alone: "Hey Jarvis" scores high, ordinary speech low."""
    py = vas.WAKE_PYTHON
    for key, want_hit in (("hey_jarvis", True), ("weather", False), ("jam", False)):
        pcm16k(key)
        path = os.path.join(CACHE, "pcm-%s.wav" % key)
        r = subprocess.run([py, WORKER, "--file", path], capture_output=True, text=True, timeout=60)
        score = json.loads(r.stdout.strip().splitlines()[-1])["score"]
        assert (score >= 0.5) == want_hit, "%s scored %.3f" % (key, score)


def test_http_guards(srv):
    """POSTs need X-Voice-Agent (stops another web page driving the agent)."""
    req = urllib.request.Request(srv.base + "/voice/api/wake", data=b"xx", method="POST")
    try:
        urllib.request.urlopen(req, timeout=5)
        raise AssertionError("POST without the header was accepted")
    except urllib.error.HTTPError as e:
        assert e.code == 403, e.code
    code, _ = srv.post("/voice/api/wake", b"\0" * (vas.MAX_WAKE_BYTES + 2), {"Content-Type": "audio/l16"})
    assert code == 413, code
    state = srv.get("/voice/api/state")
    assert state["wake"] is (not NO_AUDIO) and state["busy"] is False


def test_next_message_right_after_a_reply(srv):
    """A message sent the moment the last reply ended was sometimes refused with
    "still working on the last one" (28 Dec 2026): the turn was still being closed."""
    for _ in range(60):
        text_turn(srv, "Which chat is this?")


def test_wake_endpoint_hits_once(srv):
    """One "Hey Jarvis" is exactly one hit, sent in 0.5s chunks as the page does."""
    time.sleep(vas.WAKE_COOLDOWN)
    replies = stream_wake(srv, pcm16k("hey_jarvis"))
    assert sum(r["hit"] for r in replies) == 1, replies


def test_wake_endpoint_ignores_speech(srv):
    """Ordinary sentences, including the near miss "Jar of jam", never hit."""
    for key in ("weather", "git", "chicken", "jam"):
        replies = stream_wake(srv, pcm16k(key))
        assert not any(r["hit"] for r in replies), (key, replies)


def test_wake_empty_warmup(srv):
    """The page's warm-up call (an empty body) is accepted: 5 chunks were dropped
    while the model loaded on the first phone test (24 Sep)."""
    code, body = srv.post("/voice/api/wake", b"", {"Content-Type": "audio/l16", "X-Wake-Reset": "1"})
    assert code == 200 and body["hit"] is False, (code, body)


def test_history_reads_need_the_header(srv):
    """Past conversations are only served with X-Voice-Agent, like every POST:
    a page on another site can't send it without a preflight."""
    for path in ("/voice/api/chats", "/voice/api/projects", "/voice/api/usage",
                 "/voice/api/sessions", "/voice/api/transcript?id=x"):
        try:
            urllib.request.urlopen(srv.base + path, timeout=5)
            raise AssertionError(path + " was served without the header")
        except urllib.error.HTTPError as e:
            assert e.code == 403, (path, e.code)


def test_settings_choose_model_and_effort(srv):
    """Model and effort chosen on the phone reach the next turn's command
    line (30 Sep 2026); anything the CLI wouldn't take is refused, and
    Default goes back to the desk's own model."""
    state = srv.get("/voice/api/state")
    assert "settings" in state["features"], state
    assert state["settings"]["default_model"] == "opus[1m]", state["settings"]
    code, body = srv.post("/voice/api/settings", json_body({"model": "sonnet", "effort": "low"}))
    assert code == 200 and body["model"] == "sonnet" and body["effort"] == "low", (code, body)
    for bad in ({"model": "gpt-5"}, {"effort": "ultra"}, [1, 2]):
        code, _ = srv.post("/voice/api/settings", json_body(bad))
        assert code == 400, bad
    events = text_turn(srv, "Tell me a fact.")
    done = [e for e in events if e["type"] == "done"]
    assert done and done[0]["model"] == "claude-sonnet-fake", events
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet" and argv[argv.index("--effort") + 1] == "low", argv
    srv.post("/voice/api/settings", json_body({"model": "", "effort": ""}))
    text_turn(srv, "And now?")
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "opus[1m]" and argv[argv.index("--effort") + 1] == "medium", argv


def test_voice_commands(srv):
    """Spoken phrases Jarvis handles itself (1 Oct 2026: "how can I run
    a compact... what are the voice commands... can I ask for them by voice").
    Only a whole message that is a command counts: anything longer, and any
    typed /command, still goes to Claude."""
    vc = vas.voice_command
    assert vc("Voice commands.") == ("help", None) and vc("Jarvis, what can I say?") == ("help", None)
    assert vc("New chat.") == ("new", None) and vc("Start a new conversation please") == ("new", None)
    assert vc("Compact this chat.") == ("compact", None) and vc("compact") == ("compact", None)
    assert vc("Use Sonnet.") == ("model", "sonnet") and vc("switch to the default model") == ("model", "")
    assert vc("Set effort to high.") == ("effort", "high") and vc("Max effort") == ("effort", "max")
    assert vc("Switch to the holiday chat.") == ("switch", "holiday")
    assert vc("Go back to the last chat") == ("previous", None)
    assert vc("How much have I used today?") == ("usage", None)
    for normal in ("/compact", "Can you compact the reading list into one table?", "Help me plan the holiday budget",
                   "I think we should start a new chat about money", "use the other one", "", "use the car",
                   "That took a lot of effort", "set the timer to ten", "new chat about the holiday",
                   "how much have I got left in the budget", "use whatever you think"):
        assert vc(normal) is None, normal
    # Near misses (1 Oct: whisper heard "set effort to low" as "learn", then "love"):
    # taken as the nearest command, with what was heard kept so Jarvis can say so.
    assert vc("Set effort to learn.") == ("effort", "low", "learn") and vc("set effort to love") == ("effort", "low", "love")
    assert vc("Set effect to hi.")[:2] == ("effort", "high") and vc("set effort to medum")[:2] == ("effort", "medium")
    assert vc("Use Sonic.")[:2] == ("model", "sonnet") and vc("use octopus")[:2] == ("model", "opus")
    assert vc("New chap.")[:2] == ("new", None) and vc("Compact this chap")[:2] == ("compact", None)

    def said(events):
        return " ".join(e["text"] for e in events if e["type"] == "say")

    calls = len(srv.fake_calls())
    events = text_turn(srv, "What can I say?")
    done = events[-1]
    assert "Compact this chat" in said(events) and done["type"] == "done" and done["command"] == "help" \
        and not done["chat_changed"], events
    assert len(srv.fake_calls()) == calls, "a command must not reach Claude"

    text_turn(srv, "New chat.")
    text_turn(srv, "Planning the holiday packing.")
    holiday = srv.get("/voice/api/state")["session"]
    events = text_turn(srv, "Which chat is this?")
    assert "holiday packing" in said(events).lower() and "medium" not in said(events), events
    text_turn(srv, "New chat")
    assert srv.get("/voice/api/state")["session"] is None
    text_turn(srv, "Checking the train times.")
    car = srv.get("/voice/api/state")["session"]
    events = text_turn(srv, "Switch to the holiday chat.")
    assert srv.get("/voice/api/state")["session"] == holiday and events[-1]["chat_changed"], events
    events = text_turn(srv, "Go back to the last chat.")
    assert srv.get("/voice/api/state")["session"] == car, events
    events = text_turn(srv, "Switch to the badminton chat.")
    assert "couldn't find" in said(events) and srv.get("/voice/api/state")["session"] == car, events

    text_turn(srv, "Use Haiku.")
    events = text_turn(srv, "Set effort to learn.")
    assert "heard learn, and took it as low" in said(events), events
    assert srv.get("/voice/api/state")["settings"]["model"] == "haiku"
    text_turn(srv, "Tell me a fact.")
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "haiku" and argv[argv.index("--effort") + 1] == "low", argv
    srv.post("/voice/api/settings", json_body({"model": "", "effort": ""}))

    events = text_turn(srv, "Compact this chat")
    assert srv.fake_calls()[-1]["content"] == "/compact" and "Done" in said(events), events
    events = text_turn(srv, "How much have I used?")
    assert "Today" in said(events) and "cents" in said(events), events


def test_turn_records_cost_and_context(srv):
    """Each turn logs its own cost: the result's running total (restored on
    resume since Claude Code v2.1.277) minus the chat's total before it, so
    two turns of 5 cents read 0.05 and 0.05, not 0.05 and 0.10. And how big
    the chat has grown, since every turn re-reads all of it (the voice chat
    of 23-30 Sep had reached 430k tokens, about $0.27 a turn)."""
    srv.post("/voice/api/new")
    text_turn(srv, "First message of a new chat.")
    events = text_turn(srv, "Second message.")
    done = [e for e in events if e["type"] == "done"][0]
    assert done["cost"] == 0.05 and done["context"] == 1210, done
    turns = srv.turns()[-2:]
    assert [t["cost"] for t in turns] == [0.05, 0.05], turns
    assert turns[0]["session"] == turns[1]["session"] and turns[1]["cost_total"] == 0.1, turns
    assert turns[1]["context"] == 1210 and turns[1]["tokens"]["output_tokens"] == 7, turns[1]
    code, usage = srv.get_private("/voice/api/usage")
    assert code == 200 and usage["chat"]["turns"] == 2 and abs(usage["chat"]["cost"] - 0.1) < 1e-9, usage
    assert usage["last_turn"]["cost"] == 0.05 and usage["chat"]["context"] == 1210, usage
    state = srv.get("/voice/api/state")
    assert state["chat"]["context"] == 1210 and state["chat"]["id"] == turns[1]["session"], state


def test_api_retries_said_and_logged(srv):
    """Claude Code backing off from a failing API is said once, so the wait
    doesn't sound like a hang, and logged with the turn's duration (7 Oct: a
    two-minute reply with nothing in any log to say why)."""
    events = text_turn(srv, "Please api retry.")
    says = [e for e in events if e["type"] == "say"]
    assert len(says) == 2 and "retrying" in says[0]["text"], says
    t = srv.turns()[-1]
    assert [r["attempt"] for r in t["retries"]] == [1, 2] and t["retries"][0]["error_status"] == 529, t
    assert t["secs"] is not None and t["stderr"] is None, t
    plain = text_turn(srv, "No trouble this time.")
    assert srv.turns()[-1]["retries"] is None, srv.turns()[-1]
    assert not any("retrying" in e.get("text", "") for e in plain if e["type"] == "say"), plain


def test_chats_history_and_reopen(srv):
    """One chat at a time, with a history to go back to (30 Sep): New
    starts a fresh chat, the old one stays listed, opening it makes the next
    turn resume it, and it can be renamed."""
    srv.post("/voice/api/new")
    text_turn(srv, "Plan the garden shed.")
    first = srv.get("/voice/api/state")["session"]
    srv.post("/voice/api/new")
    assert srv.get("/voice/api/state")["session"] is None
    text_turn(srv, "Something else entirely.")
    second = srv.get("/voice/api/state")["session"]
    assert first and second and first != second
    code, chats = srv.get_private("/voice/api/chats")
    ids = [c["id"] for c in chats["chats"]]
    assert ids.index(second) < ids.index(first), "newest first"
    row = next(c for c in chats["chats"] if c["id"] == first)
    assert row["title"] == "Plan the garden shed." and not row["current"] and row["context"] == 1210, row
    code, body = srv.post("/voice/api/chats/open", json_body({"id": first}))
    assert code == 200 and body["id"] == first, (code, body)
    assert [m["who"] for m in body["messages"]] == ["you", "claude"], body["messages"]
    assert srv.get("/voice/api/state")["session"] == first
    text_turn(srv, "Back to the shed.")
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == first, argv
    code, _ = srv.post("/voice/api/chats/rename", json_body({"id": first, "name": "Garden shed"}))
    assert code == 200
    row = next(c for c in srv.get_private("/voice/api/chats")[1]["chats"] if c["id"] == first)
    assert row["title"] == "Garden shed" and row["current"] and row["turns"] == 2, row
    for bad in (str(uuid.uuid4()), "../../etc/passwd", ""):
        code, _ = srv.post("/voice/api/chats/open", json_body({"id": bad}))
        assert code == 404, (bad, code)


def test_desk_session_continued_by_voice(srv):
    """A notes-repo session started at the desk can be carried on by voice.
    Its recorded system prompt has no voice rules (a resumed chat keeps the
    prompt of its first request), so each message carries the reminder. One
    that changed in the last few minutes is refused: it may be open in a
    terminal, and two writers would fork the transcript."""
    sid = str(uuid.uuid4())
    path = srv.write_transcript(vas.REPO_PROJECT, sid, [
        {"type": "user", "cwd": vas.REPO, "message": {"content": "Desk question"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Desk answer"}]}},
        {"type": "custom-title", "customTitle": "Desk work"},
        {"type": "cost-state", "totalCostUSD": 2.0}])
    code, body = srv.post("/voice/api/chats/open", json_body({"id": sid}))
    assert code == 409 and "desk" in body["error"], (code, body)
    assert sid not in [c["id"] for c in srv.get_private("/voice/api/chats")[1]["chats"]], \
        "a refused open must leave no trace in the history"
    old = time.time() - 600
    os.utime(path, (old, old))
    code, body = srv.post("/voice/api/chats/open", json_body({"id": sid}))
    assert code == 200 and body["title"] == "Desk work", (code, body)
    events = text_turn(srv, "Carry on by voice.")
    call = srv.fake_calls()[-1]
    assert call["argv"][call["argv"].index("--resume") + 1] == sid
    assert call["content"].startswith(vas.VOICE_REMINDER) and call["content"].endswith("Carry on by voice.")
    done = [e for e in events if e["type"] == "done"][0]
    assert done["cost"] == 0.05 and done["cost_total"] == 2.05, done
    code, tr = srv.get_private("/voice/api/transcript?id=" + sid)
    assert [(m["who"], m["text"]) for m in tr["messages"]][-2:] == [("you", "Carry on by voice."),
                                                                   ("claude", "Hello from the fake.")], tr
    turn = srv.turns()[-1]
    assert turn["prompt"] == "Carry on by voice.", "the log keeps what was said, not the reminder"


def test_question_answered_by_a_button(srv):
    """The spoken yes/no end to end: Claude Code's permission request becomes
    a confirm event, a Yes tap (the app's v0.7 buttons send {"decision"})
    goes back to it as an allow, and the turn carries on. Until now no test
    covered this path, only the classifier behind it."""
    import http.client
    srv.post("/voice/api/new")
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
    conn.request("POST", "/voice/api/turn", body=json.dumps({"text": "please ask me first"}),
                 headers={"X-Voice-Agent": "1", "Content-Type": "application/json"})
    resp = conn.getresponse()
    events = []
    while True:
        line = resp.readline()
        if not line:
            break
        if not line.strip():
            continue
        ev = json.loads(line)
        events.append(ev)
        if ev["type"] == "confirm":
            assert ev["question"] == "I'd like to run a harmless test command. Yes or no?", ev
            assert srv.get("/voice/api/state")["pending_question"] == ev["id"]
            code, body = srv.post("/voice/api/answer", json_body({"id": ev["id"], "decision": "yes"}))
            assert code == 200 and body["verdict"] == "yes", (code, body)
    conn.close()
    kinds = [e["type"] for e in events]
    assert "confirmed" in kinds and kinds[-1] == "done", kinds
    assert [e for e in events if e["type"] == "confirmed"][0]["verdict"] == "yes"
    assert any(e["type"] == "say" and "You said yes" in e["text"] for e in events), events
    assert srv.turns()[-1]["confirms"][0]["verdict"] == "yes"


def test_approval_levels(srv):
    """Approval levels end to end (16 Oct 2026): chosen in Settings or by
    voice, kept for the next turn, and Claude Code's permission request is
    answered without a question when the level allows it, logged as auto."""
    def said(events):
        return " ".join(e["text"] for e in events if e["type"] == "say")

    srv.post("/voice/api/new")
    view = srv.get("/voice/api/state")["settings"]
    assert view["approval"] == 2 and [a["id"] for a in view["approvals"]] == [1, 2, 3, 4], view
    for bad in ({"approval": 5}, {"approval": 0}, {"approval": "high"}, {"approval": True}):
        code, _ = srv.post("/voice/api/settings", json_body(bad))
        assert code == 400, bad

    # Level 2: a look at a file just runs, logged as auto-allow; git status is asked.
    events = text_turn(srv, "please ask me: cat notes.md")
    assert not [e for e in events if e["type"] == "confirm"] and "You said yes" in said(events), events
    assert srv.turns()[-1]["confirms"] == [{"tool": "Bash", "detail": "cat notes.md", "verdict": "auto-allow",
                                            "level": 2}], srv.turns()[-1]
    # Refused at every level, with no question.
    code, body = srv.post("/voice/api/settings", json_body({"approval": "4"}))
    assert code == 200 and body["approval"] == 4, (code, body)
    events = text_turn(srv, "please ask me: git -C . push")
    assert not [e for e in events if e["type"] == "confirm"] and "You said no" in said(events), events
    assert srv.turns()[-1]["confirms"][0]["verdict"] == "auto-deny"
    events = text_turn(srv, "please ask me: git commit -m tidy")
    assert "You said yes" in said(events), events

    # By voice; level 1 asks even about a look at a file.
    vc = vas.voice_command
    assert vc("Set approvals to three.") == ("approval", 3) and vc("Approval level 1") == ("approval", 1)
    assert vc("ask for everything") == ("approval", 1) and vc("Ask nothing.") == ("approval", 4)
    assert vc("Standard approvals") == ("approval", 2) and vc("only ask before changes") == ("approval", 3)
    assert vc("set approvals to too") == ("approval", 2) and vc("level four approvals") == ("approval", 4)
    for normal in ("level four", "ask nothing about the budget", "what approvals do I need for the loan",
                   "set approvals to"):
        assert vc(normal) is None, normal
    events = text_turn(srv, "Ask for everything.")
    assert "Approval level 1" in said(events) and srv.get("/voice/api/state")["settings"]["approval"] == 1, events
    assert "level 1" in said(text_turn(srv, "Which chat is this?"))
    calls = len(srv.fake_calls())
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=60)
    conn.request("POST", "/voice/api/turn", body=json.dumps({"text": "please ask me: cat notes.md"}),
                 headers={"X-Voice-Agent": "1", "Content-Type": "application/json"})
    resp, asked = conn.getresponse(), []
    for line in resp:
        ev = json.loads(line) if line.strip() else None
        if ev and ev["type"] == "confirm":
            asked.append(ev)
            srv.post("/voice/api/answer", json_body({"id": ev["id"], "decision": "no"}))
    conn.close()
    assert len(asked) == 1 and asked[0]["detail"] == "cat notes.md", asked
    argv = srv.fake_calls()[calls]["argv"]
    assert "Read" in json.loads(argv[argv.index("--settings") + 1])["permissions"]["ask"], argv
    srv.post("/voice/api/settings", json_body({"approval": 2}))


def test_compact_the_chat(srv):
    """Claude Code's /compact, from a button (asked for as "hook up the built-in
    commands", 30 Sep): the chat is summarised, so later messages don't
    re-read all of it. Sent as the message itself, never behind the voice
    reminder (it must start the message to be a command). Typed as a message,
    its result, which isn't streamed, is still spoken."""
    srv.post("/voice/api/new")
    code, body = srv.post("/voice/api/chats/compact")
    assert code == 400, "nothing to compact in a new chat"
    text_turn(srv, "Something worth summarising.")
    code, body = srv.post("/voice/api/chats/compact")
    assert code == 200 and body["compacted"] and body["before"] == 1210, (code, body)
    assert body["result"] == "Compacted.", body
    assert srv.fake_calls()[-1]["content"] == "/compact"
    events = text_turn(srv, "/compact")
    assert any(e["type"] == "say" and e["text"] == "Compacted." for e in events), events
    # A desk chat: the reminder goes in front of words, not in front of a command.
    sid = str(uuid.uuid4())
    path = srv.write_transcript(vas.REPO_PROJECT, sid, [
        {"type": "user", "cwd": vas.REPO, "message": {"content": "Desk question"}}])
    os.utime(path, (time.time() - 600, time.time() - 600))
    assert srv.post("/voice/api/chats/open", json_body({"id": sid}))[0] == 200
    code, body = srv.post("/voice/api/chats/compact")
    assert code == 200 and srv.fake_calls()[-1]["content"] == "/compact", srv.fake_calls()[-1]


def test_plan_usage_from_claude_code(srv):
    """Plan limits aren't in any turn's output; Claude Code's own /usage has
    them. Run on its own: no session saved, no tools, not in a chat; the
    terminal's colour codes stripped."""
    code, body = srv.get_private("/voice/api/usage/plan")
    assert code == 200 and body["text"] == "Current session: 12% used\nCurrent week: 30% used", (code, body)
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[-1] == "/usage" and "--no-session-persistence" in argv and "--resume" not in argv, argv
    assert argv[argv.index("--tools") + 1] == "", argv


def test_session_browser_all_projects(srv):
    """Every project's sessions can be listed and read (the session browser
    idea, 30 Sep 2026); only the working folder's can be continued, since a
    voice run works there under its permission rules."""
    where = os.path.join(HOME, "git", "Example")
    other, sid = vas.project_key(where), str(uuid.uuid4())
    srv.write_transcript(other, sid, [
        {"type": "user", "cwd": where, "message": {"content": "Fix the build"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed."}]}},
        {"type": "ai-title", "aiTitle": "Build fix"}])
    code, got = srv.get_private("/voice/api/projects")
    by = {p["project"]: p for p in got["projects"]}
    assert by[vas.REPO_PROJECT]["resumable"] and not by[other]["resumable"], by
    assert by[other]["label"] == "~/git/Example" and by[other]["sessions"] == 1, by[other]
    code, got = srv.get_private("/voice/api/sessions?project=" + other)
    assert code == 200 and got["sessions"][0]["id"] == sid and got["sessions"][0]["title"] == "Build fix", got
    code, tr = srv.get_private("/voice/api/transcript?project=%s&id=%s" % (other, sid))
    assert [m["who"] for m in tr["messages"]] == ["you", "claude"] and not tr["resumable"], tr
    code, _ = srv.post("/voice/api/chats/open", json_body({"id": sid}))
    assert code == 404, "a session from another project must not be continued here"
    for bad in ("../../etc", vas.project_key(os.path.join(HOME, "nothing-here"))):
        code, _ = srv.get_private("/voice/api/sessions?project=" + bad)
        assert code == 404, (bad, code)


# ---------------------------------------------------------------- 3. browser
def test_browser_wake_then_silence(srv):
    """ "Hey Jarvis" then nothing: listens, gives up after 8s, sends no turn."""
    out = browser(srv, "wake-silence", "wake")
    assert len(events(out, "wake-on")) == 1
    assert len(events(out, "wake")) == 1, out["events"]
    assert len(events(out, "listening")) >= 1
    ends = events(out, "auto-end")
    assert ends and ends[0]["heard"] is False, ends
    assert not out["turns"], out["turns"]
    assert not events(out, "wake-drop"), "chunks dropped (cold model?)"


def test_browser_wake_then_talk_straight_on(srv):
    """ "Hey Jarvis" and straight on talking must send the message. It gave up
    with "Didn't hear anything" on the phone with the screen off (24 Sep): the
    recording's noise floor started from a frame of speech."""
    out = browser(srv, "wake-talk-on", "wake")
    ends = events(out, "auto-end")
    assert ends and ends[0]["heard"] is True, ends
    assert len(out["turns"]) == 1, out["turns"]
    assert out["turns"][0]["type"] == "audio/wav"
    assert out["turns"][0]["bytes"] > 5 * 32000, "recording shorter than 5s: %s" % out["turns"]


def test_browser_no_wake_on_speech(srv):
    """Ordinary speech near the phone never triggers."""
    out = browser(srv, "no-wake", "wake")
    assert not events(out, "wake"), events(out, "wake")
    assert not out["turns"]


def test_browser_double_tap_starts_once(srv):
    """A second 👂 tap while the model loads must not start a second listener:
    on 24 Sep the orphan swallowed a "Hey Jarvis" and couldn't be turned off."""
    out = browser(srv, "wake-silence", "wake-double-tap")
    assert len(events(out, "wake-on")) == 1, events(out, "wake-on")
    assert len(events(out, "wake-tap-while-starting")) == 1


def test_browser_tap_after_autosend(srv):
    """A habitual Send tap just after auto-send must not cancel the message
    (24 Sep: a tap 0.7s later arrived as Interrupt)."""
    out = browser(srv, "wake-talk-on", "wake-then-tap")
    assert len(out["turns"]) == 1, out["turns"]
    assert out["stops"] == 0, "the tap interrupted the turn"
    assert len(events(out, "tap-after-autosend-ignored")) == 1
    assert out["texts"]["busy"] == "Interrupt"


def test_browser_push_to_talk(srv):
    """Plain Talk / Send with no headset mode: records, sends one wav turn."""
    out = browser(srv, "talk", "push-to-talk")
    assert out["texts"]["recording"] == "Send", out["texts"]
    assert len(out["turns"]) == 1 and out["turns"][0]["type"] == "audio/wav", out["turns"]
    assert out["turns"][0]["bytes"] > 3 * 32000


def test_browser_pip_keeps_wake_working(srv):
    """🖼 opens the floating window, starts the wake word, and "Hey Jarvis" is
    still heard with it up. (Whether it keeps the mic live off the main screen
    is the phone test; this guards that the feature itself still works.)"""
    out = browser(srv, "wake-silence", "pip")
    assert events(out, "pip-on") and not events(out, "pip-fail"), out["events"]
    assert out["texts"]["pip"] == "true"
    assert len(events(out, "wake-on")) == 1 and len(events(out, "wake")) == 1, out["events"]


def test_browser_typed_turn_and_interrupt_label(srv):
    """While Claude works the big button reads Interrupt, and Talk after (23 Sep:
    it read Stop and silently killed two turns)."""
    out = browser(srv, "talk", "typed")
    assert out["turns"] and out["turns"][0]["type"] == "application/json"
    assert out["texts"]["busy"] == "Interrupt", out["texts"]
    assert out["texts"]["after"] == "Talk", out["texts"]


def test_browser_model_and_chats(srv):
    """The page's v0.7 controls: the model picker changes the server's
    setting, Chats lists past chats and opens one, and every session can be
    browsed by folder."""
    srv.post("/voice/api/new")
    text_turn(srv, "Oldest chat for the page.")
    oldest = srv.get("/voice/api/state")["session"]
    srv.post("/voice/api/new")
    text_turn(srv, "Newest chat for the page.")
    srv.post("/voice/api/settings", json_body({"model": ""}))
    out = browser(srv, "talk", "settings-and-chats")
    t = out["texts"]
    assert t["models"] == ",opus,sonnet,fable,haiku", t
    assert srv.get("/voice/api/state")["settings"]["model"] == "sonnet"
    assert t["items"][0].startswith("＋ New chat") and t["items"][2].startswith("🗜 Compact this chat"), t["items"]
    assert t["items"][3].startswith("● Newest chat for the page."), t["items"]
    assert t["panelHidden"] == "true" and srv.get("/voice/api/state")["session"] == oldest
    assert "continuing “Oldest chat for the page.”" in out["log"], out["log"]
    assert any(i.startswith(vas.REPO.replace(HOME, "~", 1)) and "can continue" in i for i in t["projects"]), t["projects"]
    srv.post("/voice/api/settings", json_body({"model": ""}))


# ---------------------------------------------------------------- phone questions (28 Dec 2026)
def git(*args):
    return subprocess.run(["git", "-C", vas.REPO, *args], capture_output=True, text=True, check=True).stdout


def notes_repo():
    """The throwaway working folder as a git repo with a few notes in it."""
    if not os.path.isdir(os.path.join(vas.REPO, ".git")):
        git("init", "-q")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        os.makedirs(os.path.join(vas.REPO, "Scripts"), exist_ok=True)
        for name in ("shed.md", "tasks.md", "Scripts/tool.py"):
            with open(os.path.join(vas.REPO, name), "w") as fh:
                fh.write("start\n")
        git("add", "-A")
        git("commit", "-q", "-m", "start")


def question_cli(srv, *args, stdin=None, ok=True):
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, "phone-question.py"), *args], input=stdin,
                       capture_output=True, text=True, env=dict(os.environ, VOICE_AGENT_STATE_DIR=srv.state))
    assert (r.returncode == 0) == ok, r.stdout + r.stderr
    return r.stdout + r.stderr


def ask_question(srv, question="Is the shed roof fixed?", context="Record it in shed.md.", when="now"):
    return question_cli(srv, "add", "--question", question, "--context", context, "--ask-at", when).split()[1].rstrip(":")


def questions(srv):
    code, body = srv.get_private("/voice/api/questions")
    assert code == 200, code
    return {q["id"]: q for q in body["questions"]}


def send_reply(srv, qid, text, round_=1, reply_id=None, replied_at=None):
    return srv.post("/voice/api/questions/reply", json_body({
        "id": qid, "round": round_, "reply_id": reply_id or uuid.uuid4().hex, "text": text,
        "replied_at": replied_at or int(time.time() * 1000)}))


def settled(srv, qid, secs=10, until=lambda q: q["status"] != "working"):
    end = time.time() + secs
    while time.time() < end:
        q = questions(srv)[qid]
        if until(q):
            return q
        time.sleep(0.1)
    raise AssertionError("still %s\n%s" % (q, srv.log()))


def stored(srv, qid):
    return json.loads(question_cli(srv, "show", qid))


def test_question_command(srv):
    """Saving, changing, listing and cancelling a question; bad input is
    refused with a reason. The file is readable by the user alone."""
    sid = "01234567-89ab-cdef-0123-456789abcdef"
    out = question_cli(srv, "add", "--question", "Has the parcel come?", "--context", "-",
                       "--ask-at", "2099-03-05 14:00", "--session", sid, stdin="Tick it in tasks.md.\n")
    qid = out.split()[1].rstrip(":")
    q = stored(srv, qid)
    assert (q["context"], q["asked_by"], q["status"]) == ("Tick it in tasks.md.", sid, "waiting"), q
    assert q["ask_at"].startswith("2099-03-05T14:00:00"), q
    question_cli(srv, "edit", qid, "--ask-at", "2099-03-05 17:00")
    assert stored(srv, qid)["ask_at"].startswith("2099-03-05T17:00:00")
    assert qid in question_cli(srv, "list")
    assert os.stat(os.path.join(srv.state, "questions.json")).st_mode & 0o77 == 0
    question_cli(srv, "cancel", qid)
    assert qid not in question_cli(srv, "list") and qid in question_cli(srv, "list", "--all")
    assert questions(srv)[qid]["status"] == "cancelled"
    code, body = send_reply(srv, qid, "yes")
    assert code == 409 and "withdrawn" in body["error"], body
    for bad in (["--ask-at", "tomorrow"], ["--ask-at", "2020-01-01 10:00"], ["--ask-at", "2099-03-05"],
                ["--context", " "], ["--question", "x" * 400], ["--session", "nope"]):
        args = {"--question": "Q?", "--context": "c", **dict([bad])}
        question_cli(srv, "add", *[x for kv in args.items() for x in kv], ok=False)


def test_question_file_never_overwritten_when_broken():
    """A questions file that can't be read is left alone, not started afresh: answers are in it."""
    class Srv:
        state = tempfile.mkdtemp(prefix="voice-test-state-")
    path = os.path.join(Srv.state, "questions.json")
    with open(path, "w") as fh:
        fh.write('{"questions": [oops')
    assert "isn't valid JSON" in question_cli(Srv, "add", "--question", "Q?", "--context", "c", ok=False)
    assert open(path).read() == '{"questions": [oops'
    shutil.rmtree(Srv.state)


def test_question_phone_view_is_private(srv):
    """The phone gets the question and its time, never the context, and only
    with the header that another web page can't send."""
    qid = ask_question(srv, context="SECRET-CONTEXT", when="2099-01-01 09:00")
    req = urllib.request.Request(srv.base + "/voice/api/questions")
    try:
        urllib.request.urlopen(req, timeout=5)
        raise AssertionError("no header, but answered")
    except urllib.error.HTTPError as e:
        assert e.code == 403, e.code
    code, body = srv.get_private("/voice/api/questions")
    assert "SECRET" not in json.dumps(body)
    assert set(questions(srv)[qid]) == {"id", "round", "status", "question", "ask_at", "message"}
    question_cli(srv, "cancel", qid)


def test_question_answered_and_committed(srv):
    """The whole way round: the answer starts a session with the question, the
    context and when it was written; its edit becomes one commit of that file
    alone, with other people's staged and unsaved work left as it was."""
    notes_repo()
    with open(os.path.join(vas.REPO, "tasks.md"), "a") as fh:
        fh.write("someone else's half-written line\n")
    git("add", "tasks.md")
    voice_chat = srv.get("/voice/api/state")["session"]
    qid = ask_question(srv)
    two_days_ago = int((time.time() - 2 * 86400) * 1000)
    rid = uuid.uuid4().hex
    code, body = send_reply(srv, qid, "yes, edit shed.md", reply_id=rid, replied_at=two_days_ago)
    assert code == 200, body
    assert send_reply(srv, qid, "yes, edit shed.md", reply_id=rid)[0] == 200, "sending it twice must be safe"
    q = settled(srv, qid)
    assert q["status"] == "done" and q["message"] == "Recorded: yes, edit shed.md", q
    assert git("show", "--name-only", "--format=%s", "HEAD").split("\n")[:3] == \
        ["Phone answer: Is the shed roof fixed?", "", "shed.md"]
    assert git("status", "--porcelain").strip() == "M  tasks.md", git("status", "--porcelain")
    call = srv.fake_calls()[-1]
    for need in ("Is the shed roof fixed?", "Record it in shed.md.", "yes, edit shed.md",
                 time.strftime("%a %d %b", time.localtime(two_days_ago / 1000))):
        assert need in call["content"], need
    assert len(stored(srv, qid)["rounds"]) == 1
    code, body = send_reply(srv, qid, "no, wait")
    assert code == 409 and "already been answered" in body["error"], body
    assert srv.get("/voice/api/state")["session"] == voice_chat, "the voice chat must not change"
    assert not any(c["id"] == stored(srv, qid)["answer_session"]
                   for c in srv.get_private("/voice/api/chats")[1]["chats"])
    git("reset", "-q", "--hard")


def test_question_file_with_other_changes_is_not_committed(srv):
    """A file that already had uncommitted changes is edited but left for the user to commit, and they're told."""
    notes_repo()
    with open(os.path.join(vas.REPO, "shed.md"), "a") as fh:
        fh.write("unfinished\n")
    head = git("rev-parse", "HEAD")
    qid = ask_question(srv)
    send_reply(srv, qid, "edit shed.md")
    q = settled(srv, qid)
    assert "Not committed: shed.md" in q["message"], q
    assert git("rev-parse", "HEAD") == head
    git("reset", "-q", "--hard")


def test_question_session_has_no_shell_or_web(srv):
    """Nobody is there to approve anything, so the voice approval level must
    not matter: file tools only, everything else refused, ask-about folders off limits."""
    notes_repo()
    srv.post("/voice/api/settings", json_body({"approval": 4}))
    try:
        qid = ask_question(srv)
        send_reply(srv, qid, "shell and blocked Scripts/tool.py")
        q = settled(srv, qid)
    finally:
        srv.post("/voice/api/settings", json_body({"approval": 2}))
    assert q["message"] == "The shell was refused.", q
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write" and "--strict-mcp-config" in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["disableAllHooks"] is True
    for rule in ("Edit(/%s/Scripts/**)", "Write(/%s/.claude/**)"):
        assert rule % vas.REPO in settings["permissions"]["deny"], rule
    assert stored(srv, qid)["rounds"][0]["edited"] == [], "a refused edit isn't an edit"


def test_question_follow_up(srv):
    """A follow-up goes back to the phone as the next round, and its answer to the session that asked it."""
    notes_repo()
    qid = ask_question(srv)
    send_reply(srv, qid, "ask again")
    q = settled(srv, qid)
    assert (q["status"], q["round"], q["question"]) == ("waiting", 2, "And the mileage?"), q
    assert send_reply(srv, qid, "late", round_=1)[0] == 409, "a late reply can't answer the follow-up"
    assert send_reply(srv, qid, "81,000", round_=2)[0] == 200
    assert settled(srv, qid)["message"] == "Recorded: 81,000"
    argv = srv.fake_calls()[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == stored(srv, qid)["answer_session"]
    costs = [t["cost"] for t in srv.turns() if t.get("phone_question") == qid]
    assert costs == [0.05, 0.05], costs


def test_question_failures_keep_the_answer(srv):
    """A crash is tried three times, then the user is told and the answer kept;
    "retry" has another go. Being signed out (28 Dec: the PC's login had
    expired and nothing said so) isn't counted: it's reported and waited out."""
    notes_repo()
    trouble = os.path.join(srv.state, "trouble")
    open(trouble, "w").close()
    qid = ask_question(srv)
    send_reply(srv, qid, "crash")
    q = settled(srv, qid)
    assert q["status"] == "failed" and "kept on the computer" in q["message"], q
    r = stored(srv, qid)["rounds"][0]
    assert r["answer"] == "crash" and r["failures"] == 3, r
    other = ask_question(srv)
    send_reply(srv, other, "signed out")
    q = settled(srv, other, until=lambda q: q["message"])
    assert q["status"] == "working" and "needs signing in" in q["message"], q
    time.sleep(1.5)
    assert questions(srv)[other]["status"] == "working", "signed out must not use up the attempts"
    os.remove(trouble)
    assert settled(srv, other)["status"] == "done"
    question_cli(srv, "retry", qid)
    send_reply(srv, ask_question(srv), "nudge")          # wakes the worker sooner than its minute
    assert settled(srv, qid)["status"] == "done"


def test_question_survives_the_computer_going_off():
    """The server is killed part-way through an answer that has already edited
    a file. The next start finishes the job, tells Claude it was cut off, and
    still commits the first attempt's edit."""
    notes_repo()
    srv = TestServer()
    try:
        trouble = os.path.join(srv.state, "trouble")
        open(trouble, "w").close()
        qid = ask_question(srv)
        send_reply(srv, qid, "slow edit shed.md")
        end = time.time() + 10
        while not stored(srv, qid)["rounds"][0].get("edited") and time.time() < end:
            time.sleep(0.1)
        time.sleep(0.3)
        srv.stop()
        subprocess.run(["pkill", "-f", "fake_claude.py.*json-schema"])   # it has its own process group
        assert "shed.md" in git("status", "--porcelain")
        os.remove(trouble)
        srv2 = TestServer(state=srv.state)
        try:
            assert settled(srv2, qid)["status"] == "done"
            assert "cut off part-way" in srv2.fake_calls()[-1]["content"]
            assert git("status", "--porcelain").strip() == "", git("status", "--porcelain")
        finally:
            srv2.stop()
    finally:
        srv.close()


# ---------------------------------------------------------------- the inbox
class Inbox:
    """inbox.py with a fake Drive, a stand-in app and its own state folder."""
    def __init__(self):
        self.state = tempfile.mkdtemp(prefix="voice-test-inbox-")
        self.folder, self.files, self.trouble = "folder-0123456789", {}, None
        self.posts, self.states = [], {}
        self.http_error = None
        box = self

        class App(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, code, body):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                nid = self.path.split("id=")[1]
                known = nid in box.states
                self.answer(200 if known else 404, dict({"id": nid}, **box.states.get(nid, {"error": "?"})))

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                box.posts.append(body)
                if box.http_error:
                    self.answer(box.http_error, {"error": "no good"})
                    return
                box.states.setdefault(body["id"], {"state": "building", "message": "Queued.", "reason": None})
                self.answer(200, dict({"id": body["id"]}, **box.states[body["id"]]))

        self.app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.write("conf.json", {"folder": self.folder, "apps": {
            "course": {"name": "Rabbit Hole", "url": "http://127.0.0.1:%d" % self.app.server_port}}})

    def write(self, name, data):
        with open(os.path.join(self.state, name), "w") as fh:
            json.dump(data, fh)

    def add(self, fid, text, **more):
        self.files[fid] = dict({"title": fid, "text": text, "mimeType": "text/plain"}, **more)

    def run(self, *args, ok=True):
        self.write("drive.json", {"folder": self.folder, "files": self.files, "trouble": self.trouble})
        env = self.env = dict(
                   os.environ, VOICE_AGENT_STATE_DIR=self.state, VOICE_AGENT_CLAUDE=FAKE_CLAUDE,
                   JARVIS_INBOX_CONFIG=os.path.join(self.state, "conf.json"),
                   JARVIS_BUILDER_CONFIG=os.path.join(self.state, "builder-conf.json"),
                   FAKE_DRIVE=os.path.join(self.state, "drive.json"),
                   FAKE_CLAUDE_LOG=os.path.join(self.state, "calls.jsonl"))
        done = subprocess.run(["python3", os.path.join(SCRIPTS, "inbox.py"), *(args or ("run",))], env=env,
                              capture_output=True, text=True, timeout=60)
        assert (done.returncode == 0) == ok, done.stdout + done.stderr
        return done.stdout + done.stderr

    def notes(self):
        with open(os.path.join(self.state, "inbox.json")) as fh:
            return json.load(fh)["notes"]

    def calls(self):
        with open(os.path.join(self.state, "calls.jsonl")) as fh:
            return [json.loads(l) for l in fh]

    def close(self):
        self.app.shutdown()
        self.app.server_close()
        shutil.rmtree(self.state, ignore_errors=True)


@contextlib.contextmanager
def inbox():
    box = Inbox()
    try:
        yield box
    finally:
        box.close()


COURSE = "Topic: Sums\nHint: make a course\nSummary: adding up."


def test_inbox_routes_by_hint():
    """A course note goes to the app word for word; an idea stays; a note with
    no hint is sorted by a model. Other folders, bins and folders are skipped."""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.add("note-bbbbbbbb", "Topic: Shed\nHint: idea\nSummary: a course of bricks.")
        box.add("note-cccccccc", "Topic: Old\nSummary: Suggested course: primes.")
        box.add("note-dddddddd", COURSE, parentId="elsewhere")
        box.add("note-eeeeeeee", COURSE, trashed=True)
        box.add("note-ffffffff", COURSE, mimeType="application/vnd.google-apps.folder")
        box.run()
        assert [(p["id"], p["text"]) for p in box.posts] == [
            ("note-aaaaaaaa", COURSE), ("note-cccccccc", box.files["note-cccccccc"]["text"])], box.posts
        assert "retry" not in box.posts[0]
        got = {k: (n["title"], n["kind"], n["status"]) for k, n in box.notes().items()}
        assert got == {"note-aaaaaaaa": ("Sums", "course", "sent"), "note-bbbbbbbb": ("Shed", "idea", "kept"),
                       "note-cccccccc": ("Old", "course", "sent")}, got
        assert os.stat(os.path.join(box.state, "inbox.json")).st_mode & 0o77 == 0
        assert "Shed" in box.run("list")
        assert "looked at" not in box.run()        # Drive's nextPageToken is there even on the last page


def test_inbox_sessions_can_only_read():
    """No session gets a built-in tool, and only Drive's search or read is approved."""
    with inbox() as box:
        box.add("note-aaaaaaaa", "Topic: Sums\nSummary: hm.")
        box.run()
        calls = box.calls()
        assert len(calls) == 3, calls
        for call in calls:
            argv = call["argv"]
            assert argv[argv.index("--tools") + 1] == "" and "disableAllHooks" in " ".join(argv)
            if "--json-schema" in argv:
                assert "--allowedTools" not in argv and "--strict-mcp-config" in argv
            else:
                assert argv[argv.index("--allowedTools") + 1].endswith(("search_files", "read_file_content"))
                assert argv[argv.index("--allowedTools") + 2] == "--disallowedTools"


def test_inbox_note_is_built_once():
    """Later runs ask how it's going and neither read nor send the note again."""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.run()
        box.run()
        box.states["note-aaaaaaaa"] = {"state": "done", "message": "Ready.", "title": "Sums", "link": "#x"}
        assert "Sums: Ready." in box.run()
        box.run()
        note = box.notes()["note-aaaaaaaa"]
        assert (note["status"], note["made"], note["link"]) == ("done", "Sums", "#x"), note
        assert len(box.posts) == 1 and len(box.calls()) == 5, box.calls()      # 4 lists, 1 read


def test_inbox_waits_for_the_app():
    """The app being off, or in trouble, loses nothing; nor does it forgetting the note."""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.http_error = 503
        assert "Waiting for Rabbit Hole" in box.run()
        assert box.notes()["note-aaaaaaaa"]["status"] == "ready"
        box.http_error = None
        box.run()
        assert box.notes()["note-aaaaaaaa"]["status"] == "sent"
        box.states.clear()
        box.run()
        assert len(box.posts) == 3 and "retry" not in box.posts[-1]


def test_inbox_failures():
    """An error is retried, three goes in all, then by hand; not-maths and a refusal are final."""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.states["note-aaaaaaaa"] = {"state": "failed", "reason": "error", "message": "Oops."}
        for _ in range(5):
            box.run()
        assert [p.get("retry") for p in box.posts] == [None, True, True], box.posts
        assert box.notes()["note-aaaaaaaa"]["status"] == "failed"
        box.run("retry", "note-aaaaaaaa")
        box.states["note-aaaaaaaa"] = {"state": "building"}
        box.run()
        assert box.posts[-1]["retry"] is True and box.notes()["note-aaaaaaaa"]["status"] == "sent"
        box.add("note-bbbbbbbb", COURSE)
        box.states["note-bbbbbbbb"] = {"state": "failed", "reason": "not-maths", "message": "It's about bread."}
        box.run()
        assert box.notes()["note-bbbbbbbb"]["status"] == "failed"
        box.add("note-cccccccc", COURSE)
        box.http_error = 400
        assert "refused it: no good" in box.run()


def test_inbox_drive_trouble_is_reported():
    """Drive failing is an error the timer's log shows, and what is already waiting still goes."""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.http_error = 503
        box.run()
        box.http_error, box.trouble = None, "Not logged in"
        assert "Not logged in" in box.run(ok=False)
        assert box.notes()["note-aaaaaaaa"]["status"] == "sent"


def test_inbox_kind_corrected_by_hand():
    with inbox() as box:
        box.add("note-aaaaaaaa", "Topic: Sums\nHint: idea\nSummary: adding.")
        box.run()
        box.run("as", "note-aaaaaaaa", "course")
        box.run()
        assert len(box.posts) == 1
        assert "already been passed on" in box.run("as", "note-aaaaaaaa", "idea", ok=False)


def test_inbox_paused():
    """Paused, a check does nothing at all, however often the timer runs it.
    Resumed, it picks up what was saved meanwhile. Before this, pausing meant
    stopping the timer by hand, and "check my inbox" still ran (28 Dec)."""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.http_error = 503
        box.run()                              # read, but the app couldn't take it
        box.http_error = None
        before, calls, posts = box.notes(), len(box.calls()), len(box.posts)
        box.add("note-bbbbbbbb", COURSE)
        box.run("pause")
        mark = os.path.join(box.state, "inbox-paused")
        since = open(mark).read()
        box.run("pause")                       # a second time changes nothing
        assert open(mark).read() == since and os.stat(mark).st_mode & 0o77 == 0
        for _ in range(2):
            assert "paused" in box.run()
        assert (box.notes(), len(box.calls()), len(box.posts)) == (before, calls, posts)
        open(mark, "w").close()                # cut off while writing it: still paused
        assert "paused" in box.run()
        box.run("resume")
        box.run("resume")
        box.run()
        assert {n["status"] for n in box.notes().values()} == {"sent"} and len(box.notes()) == 2, box.notes()


def test_inbox_paused_during_a_check():
    """A check that is running when the switch is turned stops at its next note, and loses none."""
    code = """
import inbox
read = inbox.read_note
def then_pause(file_id):
    text = read(file_id)
    inbox.set_paused(True)
    return text
inbox.read_note = then_pause
print(inbox.check())"""
    with inbox() as box:
        box.add("note-aaaaaaaa", COURSE)
        box.add("note-bbbbbbbb", COURSE)
        box.run("list")                        # writes the fake Drive
        done = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS, env=box.env, capture_output=True, text=True, check=True)
        assert "check stopped there" in done.stdout, done.stdout
        assert [n["status"] for n in box.notes().values()] == ["ready"] and not box.posts
        box.run("resume")
        box.run()
        assert len(box.posts) == 2, box.posts


def test_inbox_switch(srv):
    """The Waiting screen's switch stops the button and the voice command too, and says so."""
    def switch(body):
        return srv.post("/voice/api/waiting/pause", json.dumps(body).encode())

    def shown():
        return srv.get_private("/voice/api/waiting")[1]["inbox"]

    assert shown() == {"paused": False, "label": "On. Checks for new notes every hour"}
    for bad in ({}, {"paused": "false"}, {"paused": 1}):
        assert switch(bad)[0] == 400, bad
    assert shown()["paused"] is False
    try:
        code, said = switch({"paused": True})
        assert code == 200 and said["label"].startswith("Paused since ") and said == shown(), said
        assert "The inbox is paused" in srv.post("/voice/api/waiting/check")[1]["message"]
        said = [e["text"] for e in text_turn(srv, "Check my inbox") if e["type"] == "say"]
        assert said[0].startswith("The inbox is paused") and "Checking" not in " ".join(said), said
    finally:
        assert switch({"paused": False}) == (200, {"paused": False, "label": "On. Checks for new notes every hour"})
    assert "paused" not in srv.post("/voice/api/waiting/check")[1].get("message", "")


def test_inbox_checked_by_voice(srv):
    """"Check my inbox" runs the same check as the timer, without a Claude
    turn, and says what it found. Two checks can't overlap."""
    vc = vas.voice_command
    for phrase in ("Check my inbox.", "Jarvis, check the inbox now please", "check the Jarvis inbox", "Anything new in my inbox?"):
        assert vc(phrase) == ("inbox", None), phrase
    for normal in ("check my inbox for anything from the bank", "check my email", "empty my inbox"):
        assert vc(normal) is None, normal

    def said():
        return " ".join(e["text"] for e in text_turn(srv, "Check my inbox") if e["type"] == "say")

    assert "I couldn't check it: there are no settings yet" in said()
    for name, data in (("inbox-conf.json", {"folder": "folder-0123456789", "apps": {}}),
                       ("drive.json", {"folder": "folder-0123456789", "files": {
                           "note-aaaaaaaa": {"title": "x", "mimeType": "text/plain", "text": "Topic: Shed\nHint: idea"}}})):
        with open(os.path.join(srv.state, name), "w") as fh:
            json.dump(data, fh)
    assert "New: Shed (idea)." in said()
    assert "Nothing new" in said()
    assert srv.post("/voice/api/waiting/check")[1]["message"] == "Nothing new in the inbox."
    assert [n["label"] for n in srv.get_private("/voice/api/waiting")[1]["notes"]] == ["Idea, kept in Drive"]
    with open(os.path.join(srv.state, "inbox.lock")) as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert "already being read" in said()


FEATURE = "Topic: Dark mode\nHint: new feature\nRepo: Rabbit Hole\nSaved: 2026-03-02\n\nSummary:\nEasier at night.\n## Not a heading"


def test_inbox_feature_goes_in_the_queue():
    """A feature is added under its project once, quoted, and committed; no app
    or coding session hears of it. An entry deleted when built stays deleted."""
    with inbox() as box:
        notes_repo()
        path = os.path.join(vas.REPO, "queue.md")
        box.write("conf.json", dict(json.load(open(os.path.join(box.state, "conf.json"))), feature_queue=path))
        box.add("note-aaaaaaaa", FEATURE)
        box.add("note-bbbbbbbb", "Topic: Louder\nHint: new feature\nSummary: a small one, more volume.")
        box.add("note-cccccccc", FEATURE.replace("Dark mode", "Search").replace("Rabbit Hole", "rabbit-hole"))
        assert "Queued for rabbit-hole" in box.run()
        text = open(path).read()
        assert [l for l in text.split("\n") if l.startswith("#")] == [
            "# Feature queue", "## rabbit-hole", "### Dark mode", "### Search", "## project-not-given", "### Louder"], text
        assert "Size: large · Saved 2026-03-02\n\n> Summary:\n> Easier at night.\n> ## Not a heading\n<!--" in text, text
        assert "Hint" not in text and box.posts == []
        asked = json.load(open(os.path.join(box.state, "questions.json")))["questions"]
        assert [q["question"] for q in asked] == [
            '"Dark mode" is queued for rabbit-hole. It looks like a large job, so one for a Claude project. Right, or is it small?',
            '"Louder" is queued for project-not-given. It looks like a small job. Right, or is it large?',
            '"Search" is queued for rabbit-hole. It looks like a large job, so one for a Claude project. Right, or is it small?'], asked
        assert not any("Easier at night" in q["context"] for q in asked)
        assert git("status", "--porcelain").strip() == "" and "Feature queued: Louder" in git("log", "--format=%s")
        with open(path, "w") as fh:
            fh.write("# Mine\n\n## rabbit-hole\n\n## zebra\n\nleft alone\n")
        box.run()
        assert "Dark" not in open(path).read()
        assert len(json.load(open(os.path.join(box.state, "questions.json")))["questions"]) == 3
        box.add("note-dddddddd", FEATURE.replace("Dark mode", "Fonts"))
        box.run()
        text = open(path).read()
        assert text.index("### Fonts") < text.index("## zebra") and text.endswith("left alone\n"), text
        assert "queue.md" in git("status", "--porcelain")      # it had edits of the user's, so they are not committed
        assert all(n["status"] == "done" for n in box.notes().values())
        git("add", "-A")
        git("commit", "-q", "-m", "tidy")


def test_inbox_feature_size_and_long_title():
    """A Size line is believed without asking a model, and a long title still fits in a notification."""
    with inbox() as box:
        path = os.path.join(box.state, "queue.md")
        box.write("conf.json", dict(json.load(open(os.path.join(box.state, "conf.json"))), feature_queue=path))
        box.add("note-aaaaaaaa", FEATURE.replace("Dark mode", "x" * 400).replace("Saved:", "Size: small\nSaved:"))
        box.run()
        assert "Size: small · " in open(path).read() and len(box.calls()) == 2, box.calls()
        q = json.load(open(os.path.join(box.state, "questions.json")))["questions"][0]
        assert len(q["question"]) <= 300 and "small job" in q["question"], q


def test_inbox_feature_replaces_an_earlier_one():
    """"Replaces:" swaps the one entry with that heading; if there isn't exactly one, both are kept and it says so."""
    with inbox() as box:
        path = os.path.join(box.state, "queue.md")
        box.write("conf.json", dict(json.load(open(os.path.join(box.state, "conf.json"))), feature_queue=path))
        box.add("note-aaaaaaaa", FEATURE)
        box.run()
        box.add("note-bbbbbbbb", FEATURE.replace("Dark mode", "Night mode").replace("Saved:", "Replaces: dark  mode\nSaved:"))
        assert "couldn't tell" not in box.run()
        text = open(path).read()
        assert "### Night mode" in text and "Dark mode" not in text and "Replaces" not in text and text.count("## rabbit") == 1, text
        box.add("note-cccccccc", FEATURE.replace("Dark mode", "Sepia").replace("Saved:", "Replaces: something else\nSaved:"))
        assert "couldn't tell which" in box.run()
        assert "### Night mode" in open(path).read() and "### Sepia" in open(path).read()


def test_inbox_feature_without_a_queue_is_kept():
    with inbox() as box:
        box.add("note-aaaaaaaa", FEATURE)
        box.run()
        note = box.notes()["note-aaaaaaaa"]
        assert (note["kind"], note["status"]) == ("feature", "kept") and box.posts == [], note


def test_inbox_file_never_overwritten_when_broken():
    with inbox() as box:
        with open(os.path.join(box.state, "inbox.json"), "w") as fh:
            fh.write("{oops")
        assert "isn't valid JSON" in box.run(ok=False)
        assert open(os.path.join(box.state, "inbox.json")).read() == "{oops"


# ---------------------------------------------------------------- the builder
import test_builder                         # noqa: E402
import test_cloud                           # noqa: E402
for _module in (test_builder, test_cloud):
    globals().update({n: f for n, f in vars(_module).items() if n.startswith("test_") and callable(f)})


# ---------------------------------------------------------------- runner
def main():
    args = sys.argv[1:]
    fast = "--fast" in args
    pick = args[args.index("-k") + 1] if "-k" in args else ""
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    tests = [(n, f) for n, f in tests if pick in n and not (fast and n.startswith("test_browser"))]
    if NO_AUDIO:
        tests = [(n, f) for n, f in tests if not n.startswith(("test_browser", "test_wake", "test_worker"))]
    srv = None
    passed, failed = 0, []
    t_all = time.time()
    try:
        for name, fn in tests:
            needs_srv = fn.__code__.co_argcount == 1
            if needs_srv and srv is None:
                srv = TestServer()
            t0 = time.time()
            try:
                fn(srv) if needs_srv else fn()
                passed += 1
                print("  ok    %-45s %5.1fs" % (name[5:], time.time() - t0), flush=True)
            except Exception as exc:
                failed.append(name)
                print("  FAIL  %-45s %5.1fs\n        %s" % (name[5:], time.time() - t0,
                      "".join(traceback.format_exception_only(type(exc), exc)).strip()[:800]), flush=True)
    finally:
        if srv:
            srv.close()
    print("\n%d passed, %d failed in %.0fs" % (passed, len(failed), time.time() - t_all))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
