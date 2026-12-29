#!/usr/bin/env python3
"""Talk to Claude Code from the phone: push-to-talk in, spoken replies out.

    phone mic --> [speech-to-text] --> claude -p (headless, resumed session)
                                              |
    phone plays <-- piper, one chunk at a time <-- reply text, as it streams

Meant to be served on a tailnet (e.g. https://my-pc.my-tailnet.ts.net/voice)
through a Tailscale proxy mount (`tailscale serve --set-path=/voice`); the
process itself binds 127.0.0.1 only. See the README.

Speech-to-text, in order of preference:
  1. whisper.cpp on this PC -- audio never leaves the tailnet. Used whenever
     WHISPER_BIN and WHISPER_MODEL both exist.
  2. The phone browser's own speech recognition (Chrome sends that audio to
     Google). The page falls back to it when (1) is missing, and says so.

Text-to-speech is piper, with the voice and speed from an optional speak.conf
(VOICE_AGENT_SPEAK_CONF), so the phone can sound like a desk read-aloud setup. It is synthesised here and played on the
phone; nothing is played through the PC's speakers.

Permissions. Reading, searching and editing inside the working folder just
happen. Anything else -- every shell command, web fetches --
is asked about ON THE PHONE: spoken as a yes/no question, answered by voice or
by a tap, with a short plain "yes" the only thing that approves. The run uses
--permission-prompt-tool stdio, so Claude Code sends each permission request
to this server instead of a screen. An "ask" rule for Bash makes this apply
even to commands the desk settings pre-approve; sudo, git push and recursive rm
are denied outright. Hooks are disabled for these runs, otherwise a desk
read-aloud hook would also speak every reply through the PC.

That is approval level 2, Standard, plus one thing: a shell command that only
looks at a file (cat, grep, ls...) isn't asked about. Settings and the
"set approvals to N" voice command choose another level (APPROVALS): 1 asks
about everything, 3 lets read-only commands and web lookups through too, 4
asks nothing. sudo, git push and recursive rm are refused at every level.

    VOICE_AGENT_WORKDIR=~/notes python3 server/voice_agent_server.py   # port 8767
    python3 server/voice_agent_server.py --port N

Configuration (environment):
    VOICE_AGENT_WORKDIR    the folder Claude works in (default: the current one)
    VOICE_AGENT_USER       the name Claude calls you by (default: "the user")
    VOICE_AGENT_ASK_DIRS   subfolders whose edits need a spoken yes (default: .claude)

Normal use: the systemd user unit voice-agent.service.
"""
import html
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import cloud
import inbox
import phone_answers
import phone_questions
import waiting

HOME = os.path.expanduser("~")
# The folder Claude works in: its CLAUDE.md applies, and files in it may be
# read and edited without asking.
REPO = os.path.abspath(os.path.expanduser(os.environ.get("VOICE_AGENT_WORKDIR") or os.getcwd()))
# Who Claude is talking to, in the voice prompt and the yes/no answers.
USER = os.environ.get("VOICE_AGENT_USER") or "the user"
USER_CAP = USER[:1].upper() + USER[1:]
# Subfolders where an edit needs a spoken yes even though it's in the working
# folder. .claude holds the permission rules; a deployment that keeps this
# server inside the working folder should list that folder too.
ASK_DIRS = [d.strip().strip("/") for d in
            (os.environ.get("VOICE_AGENT_ASK_DIRS") or ".claude").split(",") if d.strip()]
# Overridable so the tests can put a fake in its place: they never run Claude.
CLAUDE = os.environ.get("VOICE_AGENT_CLAUDE") or os.path.join(HOME, ".local", "bin", "claude")
# The desk settings, read (never written) to show what "Default" model and effort mean.
CLAUDE_SETTINGS = os.environ.get("VOICE_AGENT_CLAUDE_SETTINGS") or os.path.join(HOME, ".claude", "settings.json")
# Where Claude Code keeps every session's transcript: one folder per working
# directory (the path with each non-alphanumeric character turned into "-"),
# one <session id>.jsonl per session. The chat history and the session
# browser read these; only the working folder's own sessions can be resumed.
PROJECTS_DIR = os.environ.get("VOICE_AGENT_PROJECTS_DIR") or os.path.join(HOME, ".claude", "projects")
PIPER = os.environ.get("VOICE_AGENT_PIPER") or os.path.join(HOME, ".local", "piper", "piper")
SPEAK_CONF = os.environ.get("VOICE_AGENT_SPEAK_CONF") or os.path.join(HOME, ".claude", "speak.conf")
DEFAULT_VOICE = os.environ.get("VOICE_AGENT_VOICE") or os.path.join(HOME, ".local", "piper-voices", "en_GB-alan-medium.onnx")
# GPU build first (GTX 1060, CUDA 12.9, built 24 Sep 2026): 1.2s against 5.8s
# on the CPU for the same 16s recording, with an identical transcript. The CPU
# build stays as the fallback, used when the GPU one is missing or fails -- e.g.
# after a background driver update, which broke nvidia-smi until a reboot on 11 Sep.
WHISPER_SRC = os.environ.get("VOICE_AGENT_WHISPER_SRC") or os.path.join(HOME, ".local", "src", "whisper.cpp")
WHISPER_GPU_BIN = os.path.join(WHISPER_SRC, "build-cuda", "bin", "whisper-cli")
WHISPER_BIN = os.path.join(WHISPER_SRC, "build", "bin", "whisper-cli")
WHISPER_MODEL = os.environ.get("VOICE_AGENT_WHISPER_MODEL") or os.path.join(HOME, ".local", "share", "whisper", "ggml-base.en.bin")

# Overridable so a test instance doesn't resume (and add to) the real conversation.
STATE_DIR = os.environ.get("VOICE_AGENT_STATE_DIR") or os.path.join(HOME, ".claude", "voice-agent")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
TURN_LOG = os.path.join(STATE_DIR, "turns.jsonl")
AUDIO_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(),
                         "voice-agent-audio")

MAX_WAV_BYTES = 12 * 1024 * 1024      # ~6 min of 16kHz mono 16-bit
TURN_TIMEOUT = 300                    # seconds before a claude run is killed
AUDIO_KEEP_SECONDS = 3600

# The last few incoming recordings are kept so a bad transcript can be checked
# against what the mic actually heard (pocket mode, 24 Sep 2026).
RECORDINGS_DIR = os.path.join(STATE_DIR, "recordings")
RECORDINGS_KEEP = 20

# Edits are scoped to the working folder by path. A bare "Edit"/"Write" covers
# every working directory, and desk settings may add the whole home folder as
# one, so a probe on 24 Sep 2026 wrote ~/voice-edit-probe.txt without being
# asked. `//` makes the path absolute in a permission rule.
ALLOWED_TOOLS = ["Read", "Glob", "Grep",
                 "Edit(/" + REPO + "/**)", "Write(/" + REPO + "/**)"]
# Asked about by voice every time, even commands the desk settings pre-approve:
# an "ask" rule outranks an "allow" rule (verified 23 Sep 2026 -- `git status`,
# allowed in .claude/settings.json, still came to the host as a question).
# ASK_DIRS are asked about too: a voice session once edited this very file,
# which is fine with a yes but shouldn't happen without one -- it could
# otherwise rewrite its own permission rules.
ASK_RULES = ["Bash", "WebFetch", "WebSearch"] + [
    rule for d in ASK_DIRS for rule in ("Edit(/" + REPO + "/" + d + "/**)", "Write(/" + REPO + "/" + d + "/**)")]
# Never, whatever is said into the phone or the approval level. Deny outranks
# everything. Forms these prefixes miss (`git -C dir push`, `cd x && sudo y`)
# are caught by refused() below.
DENY_RULES = ["Bash(sudo:*)", "Bash(git push:*)", "Bash(rm -rf:*)", "Bash(rm -r:*)",
              "Bash(rm -fr:*)", "Bash(rm -R:*)", "Bash(rm --recursive:*)"]

# Approval levels (16 Oct 2026, per the user: too many yes/no questions).
# Chosen in Settings or by voice, kept in state.json, applied from the next
# message. Levels 2-4 run with the same rules above; the server answers the
# questions it may answer itself (auto_decision) and asks the rest. Level 1
# adds ask rules, since what's allowed outright never reaches the server.
APPROVALS = [(1, "Ask for everything", "Every file read and edit, shell command and web lookup"),
             (2, "Standard", "Reads, edits in the working folder and quick looks at a file (cat, grep...) "
                             "just happen; other shell commands and the web are asked about"),
             (3, "Ask before changes", "Read-only shell commands and web lookups just happen too; "
                                       "anything that changes things is asked about"),
             (4, "Ask nothing", "Everything just happens; sudo, git push and rm -r are still refused")]
DEFAULT_APPROVAL = 2
# Level 1: these as well as ASK_RULES, and every non-shell rule the desk
# settings allow outright (Gmail, calendar, skills...).
ASK_EVERYTHING = ["Read", "Glob", "Grep", "Edit", "Write", "Skill"]

# Shell commands that only take a look at a file (16 Oct 2026, per the user):
# never asked about at level 2 and up. Also cd, and sed printing line ranges.
LOOK_COMMANDS = {"cat", "head", "tail", "grep", "ls", "wc"}
# Read-only too, never asked about at level 3 and up. A command not listed
# here is asked about, however harmless. git, systemctl and journalctl are
# checked separately (read_only_git and friends).
READ_COMMANDS = LOOK_COMMANDS | {
    "pwd", "date", "whoami", "id", "uname", "uptime", "df", "du", "free", "stat", "file", "find",
    "sort", "cut", "tr", "diff", "cmp", "comm", "basename", "dirname", "realpath", "readlink",
    "which", "nl", "column", "tree", "md5sum", "sha256sum", "jq", "echo", "ps", "pgrep", "lsblk"}
# Options that write a file, run another program or never finish. Two
# characters is a short option, matched inside a cluster (-fn5); longer is a
# prefix (--vacuum covers --vacuum-size=1G).
BAD_OPTIONS = {"tail": ("-f", "-F", "--follow", "--retry"),
               "sort": ("-o", "--output", "--compress-program"),
               "find": ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fls"),
               "date": ("-s", "--set"), "tree": ("-o",), "file": ("-C", "--compile"),
               "journalctl": ("-f", "--follow", "--vacuum", "--rotate", "--flush", "--sync",
                              "--relinquish-var", "--smart-relinquish-var", "--setup-keys",
                              "--update-catalog"),
               "git": ("--output", "-O", "--open-files-in-pager")}
GIT_READ = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "describe",
            "shortlog", "grep"}
# Subcommands that also make or delete things, read-only only with these options.
GIT_LISTS = {"branch": {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "--list",
                        "--show-current", "--no-color"},
             "remote": {"-v", "--verbose"}, "tag": {"-l", "--list", "-n"}}
SYSTEMCTL_READ = {"status", "is-active", "is-enabled", "is-failed", "list-units", "list-timers",
                  "list-unit-files", "show", "cat"}
# A line range printed by sed: 5p, 10,20p, 100,$p, $p.
SED_PRINT = re.compile(r"(\d+(,(\d+|\$))?|\$)p")
# At level 4 a command that mentions one of the refused three anywhere is
# still asked about: `bash -c "sudo ..."` or `xargs rm -r` hide it from both
# the deny rules and refused().
REFUSED_MENTION = re.compile(r"\bsudo\b|\bgit\b.*\bpush\b|\brm\b.*\s(-[A-Za-z]*[rR][A-Za-z]*|--recursive)\b")
# Tools with no business in a voice turn; removing them avoids odd questions.
DISALLOWED_TOOLS = ["Task", "Artifact", "ArtifactComments", "ArtifactData", "DesignSync",
                    "CronCreate", "CronDelete", "CronList", "RemoteTrigger", "ScheduleWakeup",
                    "PushNotification", "SendMessage", "ListAgents", "EnterWorktree",
                    "ExitWorktree", "ReportFindings", "Monitor", "TaskStop", "NotebookEdit"]
CONFIRM_TIMEOUT = 120                 # seconds to wait for a spoken yes/no

# Wake word ("Hey Jarvis"), 24 Sep 2026. Not wired into daily use yet: the page
# only offers it when the worker and its venv exist. The detector is
# openWakeWord in its own venv (this server stays stdlib-only), run as a child
# process by WakeWorker below. The page streams sound from pocket mode's held
# mic, only while it's above the room's noise floor, to POST /api/wake.
WAKE_PYTHON = os.environ.get("VOICE_AGENT_WAKE_PYTHON") or os.path.join(HOME, ".venvs", "wakeword", "bin", "python3")
WAKE_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wake_word_worker.py")
WAKE_THRESHOLD = float(os.environ.get("WAKE_THRESHOLD", "0.5"))
WAKE_COOLDOWN = 2.0                   # seconds; one "Hey Jarvis" is one hit
MAX_WAKE_BYTES = 256 * 1024           # ~8s of 16 kHz PCM per request

VOICE_PROMPT = """\
VOICE MODE. {who} is talking to you from a phone, often while walking about, \
through headphones. Their words reach you through speech-to-text, and every \
word you write is read aloud to them by a text-to-speech voice. So:
- Speak, don't format. Short plain sentences. Lead with the answer. No tables, \
headings, bullet lists, code blocks, emoji or URLs. Don't read out file paths \
unless asked; name the thing instead ("the reading list").
- Keep it brief: a few sentences is usually right. They can ask for more.
- Say little or nothing before a tool call; narration is spoken aloud too.
- Transcription makes mistakes, especially with numbers, names and units. If \
something said is ambiguous or implausible, ask before acting. After logging \
anything, read back what you wrote in one sentence.
- Reading, searching and editing files in the working folder needs no \
permission. Shell commands and web access may, depending on the approval level \
{whom} has chosen: each one that needs it is read aloud to {whom} \
as a yes-or-no question, using the Bash tool's description field, so make that \
description a short, specific, plain-English action ("check which files have \
changed", "commit the reading list"). One command per call, no chains, so each \
question means one thing. If the answer is no, don't retry the same thing; ask \
what they want. sudo, git push and recursive rm are blocked outright in voice mode.
- Jarvis handles some spoken phrases itself, and they never reach you: new \
chat, compact this chat, check my inbox, list my chats, switch to a chat, use a model, set \
effort, set approvals, usage, and "voice commands" for the list. If asked what can be said, \
suggest saying "voice commands".
The working folder's CLAUDE.md rules still apply.""".format(who=USER_CAP, whom=USER)

# Added when a project is set up for cloud agents (cloud.py), 28 Dec 2026.
CLOUD_PROMPT = """
- Large changes to {whom}'s software projects can go to a cloud agent, which works on its own branch, \
opens a pull request with a plan, and builds it once {whom} approves. When {whom} asks for one, run \
"{command} repos" to see the repos; those marked "set up as" can have an agent. Pick the one that fits, and ask \
which if two could. Settle anything unclear about the feature in a question or two. Then run exactly this, with \
nothing before or after it:
{command} start --repo NAME --title "a few words" --text "what to build and why"
Jarvis reads the title and text out and asks yes or no itself, so don't ask first. Keep them under 700 characters \
together, in plain words on one line, without quotes, backslashes, backticks or dollar signs inside. The work is public: \
leave out everything private, above all anything from the notes that isn't about the feature. For how an agent is \
getting on, run "{command} list"."""


def voice_prompt():
    try:
        ready = cloud.projects()
    except (inbox.InboxError, OSError):
        ready = {}
    return VOICE_PROMPT + (CLOUD_PROMPT.format(whom=USER, command=cloud.COMMAND) if ready else "")


# A conversation keeps the system prompt recorded on its first request, even
# when resumed with different --append-system-prompt text (Claude Code
# v2.1.265+, "System prompt flags in resumed conversations" in the CLI
# reference). So a desk session reopened by voice never sees VOICE_PROMPT, and
# would answer in tables and code blocks to be read aloud. For those chats the
# gist goes in front of each message instead.
VOICE_REMINDER = ("(Voice mode: " + USER + " is talking to you through Jarvis, a phone voice "
                  "agent, and every word you write is read aloud. Reply in a few short plain "
                  "sentences: no tables, lists, headings, code blocks or URLs. Shell commands "
                  "and web access may be asked about on the phone as yes-or-no questions, using "
                  "the Bash tool's description as the question, so keep it short and specific.)")

# Model and effort, chosen from the phone (30 Sep 2026). "" means Default:
# the desk settings' own choice, passed explicitly because a resumed session
# otherwise keeps the model it last ran with (model-config docs, "Resuming
# sessions with a different model"), so one message on Sonnet would stick.
# Opus 5.5, Sonnet 5.5 and Fable all have a 1M-token window natively; Haiku
# has 200k, so a long chat compacts to fit when switched to it (the voice
# chat of 23-30 Sep had reached 430k tokens).
MODELS = [("", "Default"), ("opus", "Opus"), ("sonnet", "Sonnet"), ("fable", "Fable"),
          ("haiku", "Haiku (small context)")]
# Jarvis's own default effort (1 Oct 2026): medium, quicker to answer
# aloud than the desk's high. Always passed, like the model.
VOICE_EFFORT = "medium"
EFFORTS = [("", "Default"), ("low", "Low"), ("medium", "Medium"), ("high", "High"),
           ("xhigh", "Extra high"), ("max", "Max")]

SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# A desk session whose transcript changed this recently is probably still open
# in a terminal; two processes writing one transcript would fork it.
IN_USE_SECONDS = 180

SENTENCE_END = re.compile(r"(?<=[.!?:;])\s+|\n+")

_turn_lock = threading.Lock()
_current = {"proc": None, "cancelled": False}
# state.json is read-modify-written by turns and by settings/chat requests,
# which can arrive while a turn runs.
_state_lock = threading.RLock()


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(data):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, STATE_FILE)


def update_state(fn):
    """Read, change and write state.json as one step. fn(state) edits it in place."""
    with _state_lock:
        state = load_state()
        result = fn(state)
        save_state(state)
        return result


def desk_defaults():
    """The desk's own model and effort (settings.json), which "Default" means."""
    try:
        with open(CLAUDE_SETTINGS) as fh:
            s = json.load(fh)
        return str(s.get("model") or ""), str(s.get("effortLevel") or "")
    except (OSError, ValueError, AttributeError):
        return "", ""


def approval_level(state):
    level = state.get("approval")
    return level if level in dict((n, l) for n, l, _ in APPROVALS) else DEFAULT_APPROVAL


def settings_view(state=None):
    state = load_state() if state is None else state
    model, _ = desk_defaults()
    return {"model": state.get("model", ""), "effort": state.get("effort", ""),
            "models": [{"id": k, "label": v} for k, v in MODELS],
            "efforts": [{"id": k, "label": v} for k, v in EFFORTS],
            "default_model": model, "default_effort": VOICE_EFFORT,
            "approval": approval_level(state),
            "approvals": [{"id": n, "label": l, "detail": d} for n, l, d in APPROVALS]}


def log_turn(entry):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        entry["at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(TURN_LOG, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


class WakeWorker:
    """The wake-word child process: started on first use, restarted if it dies.

    One phone, one stream, so one worker and a lock. The protocol is in
    wake_word_worker.py's docstring."""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.last_hit = 0.0
        self.window = {"start": time.time(), "chunks": 0, "bytes": 0, "max": 0.0}

    @staticmethod
    def available():
        return os.access(WAKE_PYTHON, os.X_OK) and os.path.exists(WAKE_WORKER)

    def _start(self):
        self.proc = subprocess.Popen([WAKE_PYTHON, WAKE_WORKER], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ready = json.loads(self.proc.stdout.readline() or b"{}")
        if not ready.get("ready"):
            self._stop()
            raise RuntimeError("wake-word worker did not start")
        sys.stderr.write("wake: worker ready (%s)\n" % ready.get("model"))

    def _stop(self):
        if self.proc:
            try:
                self.proc.kill()
            except OSError:
                pass
        self.proc = None

    def _ask(self, kind, payload=b""):
        self.proc.stdin.write(kind + len(payload).to_bytes(4, "big") + payload)
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline() or b"{}")

    def feed(self, pcm, reset):
        """Score a chunk of 16 kHz PCM. Returns (hit, score)."""
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.proc is None or self.proc.poll() is not None:
                        self._start()
                    if reset:
                        self._ask(b"R")
                    got = self._ask(b"A", pcm)
                    break
                except (OSError, ValueError):
                    self._stop()          # a dead or confused worker: once more, fresh
                    if attempt == 2:
                        raise
            score = float(got.get("score") or 0.0)
            now = time.time()
            # One journal line per 10s of streaming, so "the phone stopped
            # sending" and "it sent, but nothing scored" can be told apart.
            win = self.window
            win["chunks"] += 1
            win["bytes"] += len(pcm)
            win["max"] = max(win["max"], score)
            if now - win["start"] >= 10:
                sys.stderr.write("wake: %.0fs: %d chunks, %.1fs of sound, max score %.3f\n"
                                 % (now - win["start"], win["chunks"], win["bytes"] / 32000, win["max"]))
                self.window = {"start": now, "chunks": 0, "bytes": 0, "max": 0.0}
            hit = score >= WAKE_THRESHOLD and now - self.last_hit >= WAKE_COOLDOWN
            if hit:
                self.last_hit = now
                self._ask(b"R")           # don't let the same words score twice
            return hit, score


_wake = WakeWorker()


def whisper_available():
    return os.access(WHISPER_BIN, os.X_OK) and os.path.isfile(WHISPER_MODEL)


def speak_settings():
    """Voice and pace from speak.conf -- the same file the desk read-aloud uses."""
    conf = {"SPEAK_SPEED": "1.15", "SPEAK_SENTENCE_SILENCE": "0.15",
            "SPEAK_MODEL": DEFAULT_VOICE}
    try:
        with open(SPEAK_CONF) as fh:
            for line in fh:
                m = re.match(r"\s*([A-Z_]+)\s*=\s*(.*?)\s*$", line)
                if m and not line.lstrip().startswith("#"):
                    conf[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    try:
        speed = min(max(float(conf["SPEAK_SPEED"]), 0.5), 2.5)
    except ValueError:
        speed = 1.15
    try:
        silence = min(max(float(conf["SPEAK_SENTENCE_SILENCE"]), 0.0), 1.0)
    except ValueError:
        silence = 0.15
    model = conf["SPEAK_MODEL"] if os.path.isfile(conf["SPEAK_MODEL"]) else DEFAULT_VOICE
    return model, 1.0 / speed, silence


def prune_audio():
    cutoff = time.time() - AUDIO_KEEP_SECONDS
    try:
        for name in os.listdir(AUDIO_DIR):
            p = os.path.join(AUDIO_DIR, name)
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
    except OSError:
        pass


# --------------------------------------------------------------------------
# speech-to-text
# --------------------------------------------------------------------------

def keep_recording(wav_bytes):
    """Save a copy of an incoming recording; prune to the newest RECORDINGS_KEEP."""
    try:
        os.makedirs(RECORDINGS_DIR, exist_ok=True)
        name = time.strftime("%Y%m%d-%H%M%S") + ".wav"
        with open(os.path.join(RECORDINGS_DIR, name), "wb") as fh:
            fh.write(wav_bytes)
        old = sorted(f for f in os.listdir(RECORDINGS_DIR) if f.endswith(".wav"))
        for f in old[:-RECORDINGS_KEEP]:
            os.remove(os.path.join(RECORDINGS_DIR, f))
    except OSError as e:
        print(f"keep_recording failed: {e}", flush=True)


def transcribe(wav_bytes):
    keep_recording(wav_bytes)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as fh:
        fh.write(wav_bytes)
        path = fh.name
    out = None
    try:
        for name, binary in (("gpu", WHISPER_GPU_BIN), ("cpu", WHISPER_BIN)):
            if not os.access(binary, os.X_OK):
                continue
            t0 = time.time()
            try:
                out = subprocess.run(
                    [binary, "-m", WHISPER_MODEL, "-f", path, "-l", "en",
                     "-t", str(min(os.cpu_count() or 4, 8)), "-nt", "-np"],
                    capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                out = None
            ok = out is not None and out.returncode == 0
            sys.stderr.write("whisper: %s %.1fs%s\n" % (name, time.time() - t0, "" if ok else " FAILED"))
            if ok:
                break
    finally:
        os.remove(path)
    if out is None or out.returncode != 0:
        raise RuntimeError("whisper failed: " + (out.stderr.strip()[-300:] if out else "timed out"))
    text = " ".join(out.stdout.split())
    # Whisper's placeholders for silence and noise are not speech.
    # Its labels vary in spacing and case: "[BLANK_AUDIO]", "[ Silence ]",
    # "(wind blowing)" -- and a recording that is only a label was sent to Claude
    # as a prompt on 23 Sep. Any bracketed span is a label, never speech.
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text).strip()
    return text


# --------------------------------------------------------------------------
# text-to-speech
# --------------------------------------------------------------------------

def clean_for_speech(text):
    """Same idea as ~/.claude/speak-extract.py: strip markdown the voice would read."""
    t = re.sub(r"```.*?```", " code omitted. ", text, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s*(?:[-*+]|\d+\.)\s+", "", t, flags=re.M)
    t = re.sub(r"\*\*|\*|__|~~|\|", " ", t)
    return re.sub(r"\s+", " ", t).strip()


class Speaker:
    """One warm piper process per turn: a line in, a wav file out."""

    def __init__(self, emit):
        self.emit = emit
        model, length, silence = speak_settings()
        os.makedirs(AUDIO_DIR, exist_ok=True)
        self.proc = subprocess.Popen(
            [PIPER, "-m", model, "-d", AUDIO_DIR, "-q",
             "--length_scale", "%.4f" % length, "--sentence_silence", str(silence)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1)
        self.pending = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def say(self, text):
        spoken = clean_for_speech(text)
        if not re.search(r"[A-Za-z0-9]", spoken):
            return
        self.pending.put(text)
        try:
            self.proc.stdin.write(spoken + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    def _read(self):
        for line in self.proc.stdout:
            path = line.strip()
            try:
                text = self.pending.get_nowait()
            except queue.Empty:
                text = ""
            if path.endswith(".wav") and os.path.dirname(path) == AUDIO_DIR:
                self.emit({"type": "say", "text": text,
                           "audio": "/voice/audio/" + os.path.basename(path)})

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        self.reader.join(timeout=60)
        if self.proc.poll() is None:
            self.proc.kill()


class Chunker:
    """Turns a stream of text deltas into speakable chunks.

    The first chunk goes as soon as one sentence is complete, so speech starts
    quickly; after that sentences are batched to ~160 chars, which sounds more
    natural and means fewer files.
    """

    def __init__(self, speaker):
        self.speaker = speaker
        self.buf = ""
        self.sent_any = False

    def feed(self, delta):
        self.buf += delta
        while True:
            threshold = 160 if self.sent_any else 1
            cut = None
            for m in SENTENCE_END.finditer(self.buf):
                if m.end() >= threshold:
                    cut = m.end()
                    break
            if cut is None:
                return
            chunk, self.buf = self.buf[:cut], self.buf[cut:]
            self.speaker.say(chunk)
            self.sent_any = True

    def flush(self):
        if self.buf.strip():
            self.speaker.say(self.buf)
        self.buf = ""


# --------------------------------------------------------------------------
# a turn
# --------------------------------------------------------------------------

def describe_tool(block):
    name = block.get("name", "?")
    inp = block.get("input") or {}
    target = inp.get("file_path") or inp.get("pattern") or inp.get("path") or ""
    if target.startswith(REPO + "/"):
        target = target[len(REPO) + 1:]
    return {"type": "tool", "name": name, "detail": str(target)[:120]}


# --------------------------------------------------------------------------
# spoken permission
# --------------------------------------------------------------------------
#
# The headless run is started with --permission-prompt-tool stdio, so when a
# tool needs permission Claude Code writes a `can_use_tool` control_request to
# stdout and waits for a control_response on stdin. The question is spoken on
# the phone; the answer arrives on a separate request (/api/answer), which
# hands it over through _pending.

_pending = {"id": None, "event": None, "decision": None, "lock": threading.Lock()}

YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok|okay|go ahead|do it|go for it|please do|"
                 r"confirm|confirmed|fine|approve|approved|affirmative)\b", re.I)
NO = re.compile(r"\b(no|nope|nah|don'?t|do not|stop|cancel|wait|hold on|never|negative)\b", re.I)


def classify(heard):
    """A short, unambiguous yes allows. Anything else denies, carrying his words.

    Passing his words back means "no, use the other file" works naturally:
    Claude gets the correction instead of a bare refusal.

    Three outcomes, not two. Words with neither a yes nor a no in them aren't
    an answer at all: on 24 Sep, "This is a continuation of the long test",
    said ~50s after a question he hadn't noticed, was filed as "Not approved".
    Those are passed back as his next message ("other"). The action still
    doesn't run, since only a yes runs anything.
    """
    heard = (heard or "").strip()
    if YES.search(heard) and not NO.search(heard) and len(heard.split()) <= 6:
        return {"behavior": "allow"}, "yes"
    if not heard:
        return {"behavior": "deny", "message": USER_CAP + " said no."}, "no"
    if not YES.search(heard) and not NO.search(heard):
        return ({"behavior": "deny",
                 "message": USER_CAP + ' didn\'t answer the yes/no question, probably missed it, '
                            'and said this instead, as the next message: "%s". The action did '
                            "not run. Respond to what was said; if the action still matters, "
                            "ask again, and say it's a question." % heard},
                "other")
    return ({"behavior": "deny",
             "message": 'Not approved. ' + USER_CAP + ' said: "%s". Act on what was said; '
                        "don't retry the same action unless asked to." % heard},
            "no")


def cloud_request(inp):
    """What a shell command asks a cloud agent to do, if it is that and the repo is set up; else None."""
    r = cloud.request(inp.get("command"))
    try:
        return r if r and cloud.named(r["repo"]) else None
    except (inbox.InboxError, OSError):
        return None


def describe_request(req):
    """The spoken question and the on-screen detail for a permission request."""
    tool = req.get("tool_name") or "a tool"
    inp = req.get("input") or {}
    if tool == "Bash" and cloud_request(inp):
        # Its own words, not Claude's description of them: this yes starts work that others can see.
        return cloud.spoken(cloud_request(inp)), "\n".join(cloud_request(inp).values())
    if tool == "Bash":
        action = inp.get("description") or req.get("description") or "run a command"
        detail = inp.get("command", "")
    elif tool == "WebFetch":
        url = inp.get("url", "")
        action = "fetch a web page from " + (re.sub(r"^https?://([^/]+).*", r"\1", url) or "the web")
        detail = url
    elif tool == "WebSearch":
        action = "search the web for " + inp.get("query", "something")
        detail = inp.get("query", "")
    else:
        target = inp.get("file_path") or inp.get("path") or inp.get("skill") or ""
        action = "use %s%s" % (tool, (" on " + os.path.basename(str(target))) if target else "")
        detail = json.dumps(inp)[:300]
    action = action.strip().rstrip(".")
    action = action[:1].lower() + action[1:]
    return "I'd like to %s. Yes or no?" % action, str(detail)[:600]


def shell_segments(command):
    """The simple commands in a shell command, as lists of words.

    None if it uses anything but pipes, && / || / ; chains and output thrown
    away to /dev/null: substitution, subshells, background jobs, other
    redirects, more than one line. Quoted operators come out as operators,
    which only ever makes a command look less safe than it is."""
    if re.search(r"[\n\r`]|\$\(|\$\{", command):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return None
    segments, cur, i = [], [], 0
    while i < len(words):
        w = words[i]
        if w in ("|", "&&", "||", ";"):
            if not cur:
                return None
            segments.append(cur)
            cur = []
        elif w in (">", ">>", "&>", "&>>", ">&"):
            target = words[i + 1] if i + 1 < len(words) else None
            if not (target == "/dev/null" or (w == ">&" and target in ("1", "2"))):
                return None
            if cur and cur[-1].isdigit():
                cur.pop()                 # the 2 of 2>/dev/null
            i += 1
        elif w and set(w) <= set("|&;<>()"):
            return None
        else:
            cur.append(w)
        i += 1
    if not cur:
        return None
    segments.append(cur)
    return segments


def _bad_option(cmd, args):
    for opt in BAD_OPTIONS.get(cmd, ()):
        for a in args:
            if len(opt) == 2 and a.startswith("-") and not a.startswith("--") and opt[1] in a[1:]:
                return True
            if len(opt) > 2 and a.startswith(opt):
                return True
    return False


def read_only_git(args):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            i += 2
        elif args[i] in ("--no-pager", "-P"):
            i += 1
        else:
            return False                  # -c can set a pager or an editor to run
    if i == len(args) or _bad_option("git", args[i + 1:]):
        return False
    sub, rest = args[i], args[i + 1:]
    if sub in GIT_READ:
        return True
    if sub in GIT_LISTS:
        return all(a in GIT_LISTS[sub] for a in rest)
    return sub == "stash" and rest[:1] in (["list"], ["show"])


def segment_level(words):
    """The lowest approval level at which one simple command runs unasked: 2, 3 or 4."""
    cmd, args = words[0], words[1:]
    if cloud.reading(words):
        return 2                          # `cloud-agent.py repos` and `list` only look
    if cmd == "cd":
        return 2 if len(args) <= 1 else 4
    if cmd in LOOK_COMMANDS:
        return 2 if not _bad_option(cmd, args) else 4
    if cmd == "sed":
        opts = [a for a in args if a.startswith("-")]
        rest = [a for a in args if not a.startswith("-")]
        if set(opts) <= {"-n", "--quiet", "--silent", "-E", "-r", "-s"} and rest and SED_PRINT.fullmatch(rest[0]):
            return 2
        return 4
    if cmd in READ_COMMANDS:
        return 3 if not _bad_option(cmd, args) else 4
    if cmd == "git":
        return 3 if read_only_git(args) else 4
    if cmd == "systemctl":
        rest = [a for a in args if a not in ("--user", "--no-pager", "--full", "-l", "--all", "-a")]
        return 3 if rest and rest[0] in SYSTEMCTL_READ else 4
    if cmd == "journalctl":
        return 3 if not _bad_option(cmd, args) else 4
    return 4


def command_level(command):
    """The lowest approval level at which a shell command runs without a question.

    2: only looks at files. 3: read-only. 4: anything else. 5 (asked at
    every level): not read-only, and mentions sudo, git push or rm -r."""
    segments = shell_segments(command or "")
    level = max(segment_level(s) for s in segments) if segments else 4
    if level == 4 and REFUSED_MENTION.search(command or ""):
        return 5
    return level


def refused(command):
    """sudo, git push or rm -r as a command in its own right, in a form the
    deny rules' prefixes miss: `git -C dir push`, `rm -fr`, `ls && sudo x`."""
    for words in shell_segments(command or "") or []:
        cmd, args = words[0], words[1:]
        if cmd == "sudo":
            return True
        if cmd == "git":
            subs = [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] not in ("-C", "-c"))]
            if subs[:1] == ["push"]:
                return True
        if cmd == "rm" and any(a == "--recursive" or (a.startswith("-") and not a.startswith("--")
                                                       and ("r" in a or "R" in a)) for a in args):
            return True
    return False


def auto_decision(req, level):
    """The answer to a permission request that needn't be asked, or None to ask.

    Claude Code has already applied the deny rules and allowed what the
    --allowedTools let through; what's left comes here."""
    tool = req.get("tool_name")
    inp = req.get("input") or {}
    if tool == "Bash" and refused(inp.get("command")):
        return {"behavior": "deny", "message": "Refused: sudo, git push and recursive rm never run from "
                                               "Jarvis, at any approval level. Don't try another way round."}
    if level <= 1 or (tool == "Bash" and cloud_request(inp)):
        return None                       # a cloud agent needs a spoken yes even at level 4
    if tool == "Bash":
        allow = command_level(inp.get("command")) <= level
    elif tool in ("WebFetch", "WebSearch"):
        allow = level >= 3
    else:
        allow = level >= 4
    return {"behavior": "allow", "updatedInput": inp} if allow else None


def answer_pending(confirm_id, heard=None, decision=None):
    """Called from /api/answer or Stop. Returns what was decided, or None if stale."""
    with _pending["lock"]:
        if not _pending["event"] or (confirm_id and confirm_id != _pending["id"]):
            return None
        if decision == "yes":
            response, verdict = {"behavior": "allow"}, "yes"
        elif decision == "no":
            response, verdict = {"behavior": "deny", "message": USER_CAP + " said no."}, "no"
        else:
            response, verdict = classify(heard)
        _pending["decision"] = response
        _pending["event"].set()
        return verdict


def ask_permission(req, speaker, chunker, emit, confirms):
    """Speak the question, wait for the answer, return the permission response."""
    question, detail = describe_request(req)
    confirm_id = uuid.uuid4().hex[:12]
    event = threading.Event()
    with _pending["lock"]:
        _pending.update(id=confirm_id, event=event, decision=None)
    chunker.flush()
    speaker.say(question)
    emit({"type": "confirm", "id": confirm_id, "question": question, "detail": detail,
          "tool": req.get("tool_name")})
    deadline = time.time() + CONFIRM_TIMEOUT
    # Keep the stream visibly alive while waiting, so no proxy in between
    # decides the connection is idle.
    while not event.wait(15):
        if time.time() > deadline or _current["cancelled"]:
            break
        emit({"type": "ping"})
    with _pending["lock"]:
        response = _pending["decision"]
        _pending.update(id=None, event=None, decision=None)
    if response is None:
        response = {"behavior": "deny",
                    "message": "No answer from " + USER + " within %d seconds, so this did not run. "
                               "Ask again if it still matters." % CONFIRM_TIMEOUT}
    if response["behavior"] == "allow":
        inp = req.get("input") or {}
        if req.get("tool_name") == "Bash" and cloud_request(inp):
            inp = dict(inp, command=cloud.approve(cloud_request(inp)))
        response = {"behavior": "allow", "updatedInput": inp}
    verdict = "yes" if response["behavior"] == "allow" else "no"
    if response.get("message", "").startswith(USER_CAP + " didn't answer"):
        verdict = "other"
    emit({"type": "confirmed", "id": confirm_id, "verdict": verdict})
    confirms.append({"tool": req.get("tool_name"), "detail": detail, "verdict": verdict,
                     "message": response.get("message")})
    return response


def desk_allow_rules():
    """The non-shell rules the desk settings allow outright (user and project).
    Level 1 asks about each: an ask rule outranks an allow rule."""
    rules = []
    for path in (CLAUDE_SETTINGS, os.path.join(REPO, ".claude", "settings.json"),
                 os.path.join(REPO, ".claude", "settings.local.json")):
        try:
            with open(path) as fh:
                allow = (json.load(fh).get("permissions") or {}).get("allow") or []
        except (OSError, ValueError, AttributeError):
            continue
        rules += [r for r in allow if isinstance(r, str) and not r.startswith("Bash") and r not in rules]
    return rules


def turn_command(state):
    """The claude command line for one voice turn, from the saved settings."""
    ask = ASK_RULES
    if approval_level(state) == 1:
        ask = ASK_RULES + ASK_EVERYTHING + [r for r in desk_allow_rules() if r not in ASK_EVERYTHING]
    settings = {"disableAllHooks": True,
                "permissions": {"ask": ask, "deny": DENY_RULES}}
    cmd = [CLAUDE, "-p",
           "--input-format", "stream-json",
           "--output-format", "stream-json", "--verbose", "--include-partial-messages",
           "--permission-mode", "default", "--permission-prompt-tool", "stdio",
           "--allowedTools", *ALLOWED_TOOLS,
           "--disallowedTools", *DISALLOWED_TOOLS,
           "--settings", json.dumps(settings),
           "--append-system-prompt", voice_prompt()]
    # Always a model: without one a resumed chat keeps whatever it last ran on.
    desk_model, _ = desk_defaults()
    cmd += ["--model", state.get("model") or desk_model or "default"]
    cmd += ["--effort", state.get("effort") or VOICE_EFFORT]
    if state.get("session_id"):
        cmd += ["--resume", state["session_id"]]
    return cmd


class _Mute:
    """A Speaker that says nothing: for turns nobody is listening to (/compact from a button)."""
    def say(self, text):
        pass

    def close(self):
        pass


def run_turn(text, emit, speak=True):
    """Run one prompt through claude -p, emitting events as they happen."""
    state = load_state()
    cmd = turn_command(state)
    sid_before = state.get("session_id")
    chat = (state.get("chats") or {}).get(sid_before) or {}
    # Claude Code restores a resumed session's running cost (v2.1.277+), so a
    # turn's own cost is the difference from the session's total before it.
    cost_before = chat.get("cost_total")
    if cost_before is None and sid_before:
        path = transcript_path(sid_before)
        cost_before = ((session_meta(path) if path else None) or {}).get("cost")
    content = text
    # Not in front of a command: "/compact" must stay at the start to be one.
    if chat.get("origin") == "desk" and not text.startswith("/"):
        content = VOICE_REMINDER + "\n\n" + text

    speaker = Speaker(emit) if speak else _Mute()
    chunker = Chunker(speaker)
    # stderr to a file, not a pipe: a pipe nobody reads until the end can fill
    # and stall the run.
    errfile = tempfile.TemporaryFile(mode="w+")
    proc = subprocess.Popen(cmd, cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=errfile, text=True, bufsize=1,
                            start_new_session=True)
    _current["proc"] = proc

    def send(obj):
        try:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            pass

    # The same handshake the Agent SDK opens with; without it no permission
    # request is ever sent to us.
    send({"type": "control_request", "request_id": "init",
          "request": {"subtype": "initialize", "hooks": None}})
    send({"type": "user", "message": {"role": "user", "content": content}})

    killer = threading.Timer(TURN_TIMEOUT, lambda: _kill(proc))
    killer.start()
    result, session_id, reply, confirms, retries = None, None, [], [], []
    started = time.time()
    model, last_usage, compacted = None, None, None
    try:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "control_request":
                req = ev.get("request") or {}
                if req.get("subtype") == "can_use_tool":
                    response = auto_decision(req, approval_level(state))
                    if response:
                        # Logged like an answer, so what ran unasked can be checked later.
                        detail = describe_request(req)[1]
                        confirms.append({"tool": req.get("tool_name"), "detail": detail,
                                         "verdict": "auto-" + response["behavior"],
                                         "level": approval_level(state)})
                        sys.stderr.write("permission: level %d, %s %s: %s\n" % (
                            approval_level(state), response["behavior"], req.get("tool_name"), detail[:200]))
                    else:
                        # The turn clock stops while waiting for an answer.
                        killer.cancel()
                        response = ask_permission(req, speaker, chunker, emit, confirms)
                        killer = threading.Timer(TURN_TIMEOUT, lambda: _kill(proc))
                        killer.start()
                    send({"type": "control_response",
                          "response": {"subtype": "success", "request_id": ev.get("request_id"),
                                       "response": response}})
                else:
                    send({"type": "control_response",
                          "response": {"subtype": "error", "request_id": ev.get("request_id"),
                                       "error": "not supported by the voice agent"}})
            elif kind == "system" and ev.get("subtype") == "init":
                session_id = ev.get("session_id") or session_id
                model = ev.get("model") or model
            elif kind == "stream_event":
                e = ev.get("event") or {}
                if e.get("type") == "content_block_delta":
                    d = e.get("delta") or {}
                    if d.get("type") == "text_delta":
                        chunker.feed(d.get("text", ""))
                        reply.append(d.get("text", ""))
                elif e.get("type") == "content_block_stop":
                    chunker.flush()
            elif kind == "assistant":
                msg = ev.get("message") or {}
                # The last request's prompt size is how big the chat has grown.
                if msg.get("usage") and not ev.get("parent_tool_use_id"):
                    last_usage = msg["usage"]
                for block in msg.get("content") or []:
                    if block.get("type") == "tool_use":
                        emit(describe_tool(block))
            elif kind == "system" and ev.get("subtype") == "api_retry":
                # Anthropic's API failing and Claude Code backing off: silent
                # until now, so a 2-minute wait (7 Oct) looked like a hang.
                retries.append({k: ev.get(k) for k in ("attempt", "max_retries", "retry_delay_ms",
                                                        "error_status", "error")})
                sys.stderr.write("claude: api retry %s\n" % json.dumps(retries[-1])[:300])
                if len(retries) == 1:
                    chunker.flush()
                    speaker.say("The API is struggling, so I'm retrying. Bear with me.")
            elif kind == "system" and ev.get("subtype") == "compact_boundary":
                compacted = (ev.get("compact_metadata") or {}).get("pre_tokens") or True
            elif kind == "result":
                result = ev
                session_id = ev.get("session_id") or session_id
                # A built-in command (/compact, /model sonnet...) answers in the
                # result alone, with nothing streamed: say that instead of nothing.
                if not "".join(reply).strip() and not ev.get("is_error") and isinstance(ev.get("result"), str):
                    chunker.feed(ev["result"])
                    chunker.flush()
                    reply.append(ev["result"])
                # One prompt per run: closing stdin lets the process exit.
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill(proc)
            proc.wait()
    finally:
        killer.cancel()
        chunker.flush()
        speaker.close()
        _current["proc"] = None

    total = (result or {}).get("total_cost_usd")
    cost = None
    if isinstance(total, (int, float)):
        before = cost_before or 0.0
        # Less than before means the running total wasn't restored: all of it is this turn's.
        cost = round(total - before if total >= before else total, 6)
    if not model:
        model = next(iter((result or {}).get("modelUsage") or {}), None)
    u = last_usage or {}
    context = ((u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
               + (u.get("cache_creation_input_tokens") or 0)) or None

    def remember(state):
        if session_id:
            state["session_id"] = session_id
            info = state.setdefault("chats", {}).setdefault(session_id, {})
            info.setdefault("origin", "voice")
            if isinstance(total, (int, float)):
                info["cost_total"] = total
            if context:
                info["context"] = context
            if compacted:
                # The next turn will measure the summary; until then, no size.
                info.pop("context", None)
                info["compacted"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "from": compacted}
            if model:
                info["model"] = model
    update_state(remember)
    errfile.seek(0)
    stderr = errfile.read()
    errfile.close()
    tokens = (result or {}).get("usage") or {}
    log_turn({"prompt": text, "reply": "".join(reply), "session": session_id,
              "exit": proc.returncode, "cancelled": _current["cancelled"],
              "confirms": confirms, "retries": retries or None,
              "secs": round(time.time() - started, 1),
              "api_ms": (result or {}).get("duration_api_ms"),
              "stderr": stderr.strip()[-500:] or None, "model": model, "effort": state.get("effort") or VOICE_EFFORT,
              "cost": cost, "cost_total": total, "context": context,
              "tokens": {k: tokens.get(k) for k in ("input_tokens", "output_tokens",
                                                    "cache_read_input_tokens",
                                                    "cache_creation_input_tokens")} if tokens else None})
    if _current["cancelled"]:
        emit({"type": "done", "cancelled": True, "session": session_id})
    elif result is None or result.get("is_error"):
        msg = (result or {}).get("result") or stderr.strip()[-300:] or "claude exited %s" % proc.returncode
        emit({"type": "error", "message": msg})
    else:
        emit({"type": "done", "session": session_id, "ms": result.get("duration_ms"),
              "cost": cost, "cost_total": total, "context": context, "model": model,
              "compacted": compacted})


def _kill(proc):
    if proc and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass


# --------------------------------------------------------------------------
# chats, the session browser, usage (30 Sep 2026)
# --------------------------------------------------------------------------
#
# A chat is a Claude Code session. The voice chats are the sessions in the
# turn log, plus any the phone has opened; the session browser shows every
# session of every project under PROJECTS_DIR, read-only. Only sessions of
# the working folder can be continued: a voice run's working directory and
# its permission rules are the working folder's, and a session from another
# project resumed here would run in the wrong place.
#
# One chat is active at a time: the one in state.json.

def project_key(path):
    """Claude Code's folder name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


REPO_PROJECT = project_key(REPO)
_PROJECT = re.compile(r"^-[A-Za-z0-9-]+$")


def transcript_path(sid, project=REPO_PROJECT):
    """A session's .jsonl, or None if the names aren't safe or it doesn't exist."""
    if not SESSION_ID.match(sid or "") or not _PROJECT.match(project or ""):
        return None
    path = os.path.join(PROJECTS_DIR, project, sid + ".jsonl")
    return path if os.path.isfile(path) else None


def _prompt_text(message):
    """The text of a user message: a string, or the text blocks of a list."""
    c = (message or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c
                         if isinstance(b, dict) and b.get("type") == "text" and b.get("text"))
    return ""


def classify_prompt(text):
    """What a user entry is: ("you", text), ("tool", text) or (None, None) to skip.

    Transcripts also carry slash commands, their output, scheduled runs and
    task notifications as user messages, wrapped in tags."""
    t = (text or "").strip()
    if t.startswith(VOICE_REMINDER):
        t = t[len(VOICE_REMINDER):].strip()
    if not t:
        return None, None
    if not t.startswith("<"):
        return "you", t
    m = re.match(r"<command-name>\s*(/\S+)\s*</command-name>(?:.*?<command-args>(.*?)</command-args>)?", t, re.S)
    if m:
        return "tool", (m.group(1) + " " + (m.group(2) or "")).strip()
    m = re.search(r"<command-name>\s*(/\S+)\s*</command-name>", t)
    if m:
        return "tool", m.group(1)
    m = re.match(r'<scheduled-task name="([^"]+)"', t)
    if m:
        return "tool", "scheduled task: " + m.group(1)
    m = re.match(r"<bash-input>(.*?)</bash-input>", t, re.S)
    if m:
        return "tool", "! " + m.group(1).strip()
    return None, None


_meta_cache = {}          # path -> ((mtime, size), meta)


def session_meta(path):
    """Title, first prompt, context size and cost of one transcript. Cached by
    mtime and size: a full scan of every transcript takes about a second."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime, st.st_size)
    hit = _meta_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    custom = ai = first = first_tool = cwd = None
    last_assistant = last_cost = None
    prompts = 0
    with open(path, errors="replace") as fh:
        for line in fh:
            if '"custom-title"' in line or '"ai-title"' in line:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("type") == "custom-title":
                    custom = j.get("customTitle") or custom
                elif j.get("type") == "ai-title":
                    ai = j.get("aiTitle") or ai
            elif '"type":"assistant"' in line:
                last_assistant = line
            elif '"cost-state"' in line:
                last_cost = line
            elif '"type":"user"' in line and '"tool_result"' not in line:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("type") != "user" or j.get("isMeta") or j.get("isSidechain") \
                        or j.get("isCompactSummary"):
                    continue
                cwd = cwd or j.get("cwd")
                who, text = classify_prompt(_prompt_text(j.get("message")))
                if who == "you":
                    prompts += 1
                    first = first or text
                elif who:
                    first_tool = first_tool or text
    context, model, cost = None, None, None
    if last_assistant:
        try:
            m = json.loads(last_assistant).get("message") or {}
            u = m.get("usage") or {}
            context = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) \
                + (u.get("cache_creation_input_tokens") or 0)
            model = m.get("model")
        except ValueError:
            pass
    if last_cost:
        try:
            cost = json.loads(last_cost).get("totalCostUSD")
        except ValueError:
            pass
    meta = {"title": custom or ai, "first": first or first_tool, "cwd": cwd, "prompts": prompts,
            "context": context or None, "model": model if model != "<synthetic>" else None,
            "cost": cost, "mtime": st.st_mtime, "size": st.st_size}
    _meta_cache[path] = (key, meta)
    return meta


def short(text, n=70):
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n - 1].rstrip() + "…"


def read_transcript(path, limit=120):
    """The conversation in a transcript, as [{who, text, at}], newest last.

    "you" and "claude" are what was said; "tool" lines are slash commands,
    scheduled runs and a summary marker. Tool calls, their results, thinking
    and subagent (sidechain) messages are left out."""
    out = []
    with open(path, errors="replace") as fh:
        for line in fh:
            if '"type":"user"' not in line and '"type":"assistant"' not in line:
                continue
            try:
                j = json.loads(line)
            except ValueError:
                continue
            kind = j.get("type")
            if kind not in ("user", "assistant") or j.get("isSidechain"):
                continue
            at = j.get("timestamp")
            if kind == "user":
                if j.get("isCompactSummary"):
                    out.append({"who": "tool", "text": "(earlier conversation summarised)", "at": at})
                    continue
                if j.get("isMeta"):
                    continue
                who, text = classify_prompt(_prompt_text(j.get("message")))
                if who:
                    out.append({"who": who, "text": text[:4000], "at": at})
            else:
                blocks = (j.get("message") or {}).get("content") or []
                text = "\n".join(b.get("text", "") for b in blocks
                                 if isinstance(b, dict) and b.get("type") == "text").strip()
                if not text:
                    continue
                # One reply streams in as several entries: join them up.
                if out and out[-1]["who"] == "claude":
                    out[-1]["text"] = (out[-1]["text"] + "\n\n" + text)[:4000]
                else:
                    out.append({"who": "claude", "text": text[:4000], "at": at})
    return out[-limit:]


def turn_log():
    """Every logged voice turn, oldest first."""
    out = []
    try:
        with open(TURN_LOG, errors="replace") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def list_chats(limit=40):
    """The voice chats, newest first: every session in the turn log, plus any
    the phone opened from the browser (in state.json's "chats")."""
    state = load_state()
    known = state.get("chats") or {}
    chats = {}
    for i, t in enumerate(turn_log()):
        sid = t.get("session")
        if not sid or t.get("phone_question"):
            continue
        c = chats.setdefault(sid, {"id": sid, "first": t.get("prompt"), "started": t.get("at"),
                                   "turns": 0})
        c["turns"] += 1
        c["last"] = t.get("at")
        c["order"] = i                   # the log is in time order: breaks ties within a second
    for sid, info in known.items():
        c = chats.setdefault(sid, {"id": sid, "first": None, "started": info.get("opened"),
                                   "turns": 0, "order": -1})
        c["last"] = max(c.get("last") or "", info.get("opened") or "") or None
    current = state.get("session_id")
    rows = []
    for sid, c in chats.items():
        info = known.get(sid) or {}
        path = transcript_path(sid)
        meta = session_meta(path) if path else None
        # The transcript knows best: a chat begun at the desk started before its first voice turn.
        title = info.get("name") or (meta or {}).get("title") or (meta or {}).get("first") \
            or c.get("first") or "(no messages yet)"
        rows.append({"id": sid, "title": short(title), "first": short(c.get("first") or (meta or {}).get("first"), 120),
                     "started": c.get("started"), "last": c.get("last"), "turns": c["turns"],
                     "context": (meta or {}).get("context"), "cost": (meta or {}).get("cost"),
                     "model": (meta or {}).get("model"), "current": sid == current,
                     "exists": path is not None, "origin": info.get("origin", "voice"),
                     "_order": c.get("order", -1)})
    rows.sort(key=lambda r: (r.get("last") or "", r["_order"]), reverse=True)
    for r in rows:
        del r["_order"]
    return {"current": current, "chats": rows[:limit]}


def list_projects():
    """Every project folder with sessions in it, most recently used first."""
    out = []
    try:
        names = os.listdir(PROJECTS_DIR)
    except OSError:
        return out
    for name in names:
        folder = os.path.join(PROJECTS_DIR, name)
        if not _PROJECT.match(name) or not os.path.isdir(folder):
            continue
        files = [f for f in os.listdir(folder) if f.endswith(".jsonl") and SESSION_ID.match(f[:-6])]
        if not files:
            continue
        newest = max(files, key=lambda f: os.path.getmtime(os.path.join(folder, f)))
        meta = session_meta(os.path.join(folder, newest)) or {}
        path = meta.get("cwd") or name
        out.append({"project": name, "path": path, "label": path.replace(HOME, "~", 1) if path.startswith(HOME) else path,
                    "sessions": len(files), "last": os.path.getmtime(os.path.join(folder, newest)),
                    "resumable": name == REPO_PROJECT})
    out.sort(key=lambda p: p["last"], reverse=True)
    return out


def list_sessions(project, limit=60):
    """The sessions of one project, newest first. None if the project is unknown."""
    if not _PROJECT.match(project or ""):
        return None
    folder = os.path.join(PROJECTS_DIR, project)
    if not os.path.isdir(folder):
        return None
    voice = {t.get("session") for t in turn_log() if not t.get("phone_question")}
    current = load_state().get("session_id")
    files = [f for f in os.listdir(folder) if f.endswith(".jsonl") and SESSION_ID.match(f[:-6])]
    files.sort(key=lambda f: os.path.getmtime(os.path.join(folder, f)), reverse=True)
    rows = []
    for f in files[:limit]:
        sid = f[:-6]
        meta = session_meta(os.path.join(folder, f)) or {}
        rows.append({"id": sid, "title": short(meta.get("title") or meta.get("first") or "(empty)"),
                     "first": short(meta.get("first"), 120), "last": meta.get("mtime"),
                     "prompts": meta.get("prompts"), "context": meta.get("context"),
                     "cost": meta.get("cost"), "voice": sid in voice, "current": sid == current})
    return {"project": project, "resumable": project == REPO_PROJECT, "sessions": rows}


def open_chat(sid, held=False):
    """Make a working-folder session the active voice chat. Returns (code, body).
    held: the caller already holds the turn lock (a spoken "switch to ...")."""
    path = transcript_path(sid)
    if not path:
        return 404, {"error": "no such chat in the working folder"}
    if not held and _turn_lock.locked():
        return 409, {"error": "a turn is running"}
    voice = sid in {t.get("session") for t in turn_log() if not t.get("phone_question")}

    def change(state):
        chats = state.setdefault("chats", {})
        info = chats.get(sid) or {}              # only kept once the open succeeds
        if sid != state.get("session_id"):
            age = time.time() - os.path.getmtime(path)
            if not voice and info.get("origin") != "voice" and age < IN_USE_SECONDS:
                return 409, {"error": "that session changed %d seconds ago, so it may be open at the "
                                      "desk; try again in a few minutes" % age}
            if state.get("session_id"):
                state["previous_session_id"] = state["session_id"]
            state["session_id"] = sid
        info.setdefault("origin", "voice" if voice else "desk")
        info["opened"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        chats[sid] = info
        return 200, None

    code, err = update_state(change)
    if code != 200:
        return code, err
    meta = session_meta(path) or {}
    return 200, {"ok": True, "id": sid, "title": short(meta.get("title") or meta.get("first") or ""),
                 "context": meta.get("context"), "messages": read_transcript(path, limit=40)}


def plan_usage():
    """Claude Code's own /usage: session cost and, on a subscription, the plan
    limits, which no headless turn reports otherwise. Built-in commands that
    need no terminal can be sent as the prompt (Agent SDK docs, "Commands in
    Agent SDK sessions", where "usage" is among them). Run on its own: no
    session saved, no tools, at most one turn."""
    cmd = [CLAUDE, "-p", "--no-session-persistence", "--output-format", "json", "--tools", "",
           "--max-turns", "1", "--settings", json.dumps({"disableAllHooks": True}), "/usage"]
    out = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=90)
    try:
        j = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError((out.stderr or out.stdout).strip()[-300:] or "claude exited %s" % out.returncode)
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", str(j.get("result") or "")).strip()
    return {"text": text, "is_error": bool(j.get("is_error"))}


def usage_summary():
    """Estimated spend of the voice turns (API list prices, as Claude Code
    reports them; on a subscription it's a measure of use, not a bill)."""
    turns = turn_log()
    now = time.time()
    today = time.strftime("%Y-%m-%d")
    week_ago = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 7 * 86400))
    current = load_state().get("session_id")

    def add(bucket, t):
        bucket["turns"] += 1
        bucket["cost"] = round(bucket["cost"] + float(t.get("cost") or 0), 4)
        if t.get("cost") is None:
            bucket["unpriced"] += 1

    out = {k: {"turns": 0, "cost": 0.0, "unpriced": 0} for k in ("today", "week", "chat")}
    for t in turns:
        at = t.get("at") or ""
        if at.startswith(today):
            add(out["today"], t)
        if at >= week_ago:
            add(out["week"], t)
        if current and t.get("session") == current:
            add(out["chat"], t)
    path = transcript_path(current) if current else None
    meta = (session_meta(path) if path else None) or {}
    out["chat"]["context"] = meta.get("context")
    out["chat"]["total"] = meta.get("cost")
    last = next((t for t in reversed(turns) if t.get("cost") is not None), None)
    out["last_turn"] = {k: last.get(k) for k in ("at", "cost", "model", "context")} if last else None
    out["note"] = ("Estimates at API list prices, as Claude Code reports them. Turns logged "
                   "before v0.7 (30 Sep 2026) weren't priced. A subscription's own limits "
                   "can't be read from a headless run.")
    return out


# --------------------------------------------------------------------------
# Voice commands (1 Oct 2026): things Jarvis does itself, without Claude
# --------------------------------------------------------------------------
# Asked for (30 Sep): how do I compact by voice, what can I say, and can I ask
# for the list by voice when I forget. A slash command can't be spoken (the
# transcript of "slash compact" isn't "/compact"), and chat or model changes
# aren't Claude's to make. So a message that is *only* one of these phrases is
# handled here; anything longer goes to Claude as usual, so normal speech is
# never taken for a command.

def new_chat():
    """Start afresh: the next message begins a new session. Returns the old one."""
    def fresh(state):
        old = state.pop("session_id", None)
        if old:
            state["previous_session_id"] = old
        return old
    return update_state(fresh)


_FILLER = re.compile(r"^(?:(?:hey |ok |okay )?jarvis|please|can you|could you|would you|will you|"
                     r"i want to|i'd like to|let's|lets|ok|okay|right|so)\s+")
_TRAILER = re.compile(r"\s+(?:please|thanks|thank you|jarvis|now)$")
_MODEL_WORDS = {"opus": "opus", "sonnet": "sonnet", "fable": "fable", "haiku": "haiku", "default": ""}
_EFFORT_WORDS = {"low": "low", "medium": "medium", "high": "high", "extra high": "xhigh",
                 "max": "max", "maximum": "max", "default": ""}
_COMMANDS = [
    ("help", r"help|voice commands|commands|what can i say|what can i ask|what do i say|"
             r"(?:what|which) (?:voice )?commands (?:are there|can i (?:use|say)|do you (?:have|know)|do i have)|"
             r"what are (?:the|your|my) (?:voice )?commands|(?:list|tell me|read me|give me) (?:the |your |my )?(?:voice )?commands"),
    ("new", r"(?:start |open |begin |make )?(?:a )?(?:new|fresh) (?:chat|conversation|session)"),
    ("compact", r"compact(?: (?:this|the|my) (?:chat|conversation|session))?|compress (?:this|the) (?:chat|conversation)"),
    ("chats", r"(?:list|show|read|tell me)(?: me)? (?:my |the |all )?(?:chats|conversations)|"
              r"(?:what|which) (?:chats|conversations) (?:do i have|are there)"),
    ("previous", r"(?:switch|go|change|swap|move)(?: back)? to (?:the )?(?:previous|last|other|old) (?:chat|conversation)|"
                 r"(?:previous|last) (?:chat|conversation)"),
    ("model", r"(?:use|switch to|change to|swap to|go to|set the model to|change the model to|switch the model to) "
              r"(?:the )?(opus|sonnet|fable|haiku|default)(?: model)?"),
    ("effort", r"(?:set |change |switch )?(?:the )?effort(?: level)? (?:to )?(low|medium|high|extra high|max|maximum|default)|"
               r"(?:use |switch to )?(low|medium|high|extra high|max|maximum|default) effort"),
    ("approval", r"(?:set |change |switch |use )?(?:the |my )?approval(?:s|'s)?(?: level)?(?: to| at)? (?P<n>one|two|three|four|[1-4]|won|too|free|fore)|"
                 r"(?:use )?level (?P<m>one|two|three|four|[1-4]|won|too|free|fore) approval(?:s|'s)?|"
                 r"(?P<p1>ask (?:me )?(?:for|about|before) everything)|(?P<p2>(?:standard|normal|default) approval(?:s|'s)?)|"
                 r"(?P<p3>(?:only )?ask (?:me )?(?:before|about|for) changes)|(?P<p4>ask (?:me )?nothing)"),
    ("inbox", r"check (?:my |the |your )?(?:jarvis )?inbox|(?:is there )?anything (?:new )?in (?:my |the )?(?:jarvis )?inbox"),
    ("agents", r"(?:how are|how's|how is|what are|what's) (?:my |the |your )?(?:cloud )?(?:agents?|builds?)(?: doing| getting on| going| up to)?|"
               r"what(?:'s| is) (?:being built|waiting(?: for me)?)"),
    ("usage", r"usage|(?:what(?:'s| is) )?(?:my|the) usage|how much (?:have i|did i) (?:used|use|spent|spend)(?: today| this week)?|"
              r"how much (?:has|is) (?:this|it) cost(?:ing)?(?: me)?"),
    ("status", r"(?:what|which) chat (?:is this|am i (?:in|on))|(?:what|which) model (?:is this|are you(?: using| on)?|am i (?:using|on))|"
               r"status|where am i"),
    ("switch", r"(?:switch|go|change|swap|move)(?: back)? to (?:the |my )?(?P<q>.+?) (?:chat|conversation)|"
               r"(?:open|resume|continue|reopen) (?:the |my )?(?P<q2>.+?) (?:chat|conversation)"),
]
_COMMANDS = [(name, re.compile(r"(?:%s)" % pattern)) for name, pattern in _COMMANDS]
_APPROVAL_WORDS = {"one": 1, "won": 1, "two": 2, "too": 2, "three": 3, "free": 3, "four": 4, "fore": 4,
                   "1": 1, "2": 2, "3": 3, "4": 4}
# What each level means, said when it's chosen.
APPROVAL_SPOKEN = {1: "I'll ask before everything, file reads included.",
                   2: "Standard: I'll ask before shell commands and the web, except a quick look at a file.",
                   3: "I'll only ask before anything that changes things.",
                   4: "I won't ask at all. Sudo, git push and recursive delete are still refused."}

HELP_TEXT = ("Here's what you can say, on its own. New chat. Compact this chat. List my chats. "
             "Switch to the, then a word from its name, chat. Or go back to the last chat. "
             "Use Sonnet, Opus, Fable, Haiku, or the default model. Set effort to low, medium, high or max. "
             "Set approvals to one, two, three or four: one asks before everything, four asks nothing. "
             "Check my inbox, for notes saved from Claude chats. How are my agents, for what's being built. How much have I used. Which chat is this. And voice commands, for this list again. "
             "When I ask a question, say yes or no. Anything else goes to Claude, "
             "and the hang-up button ends me.")


def _normal(text):
    t = re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(3):
        t = _TRAILER.sub("", _FILLER.sub("", t))
    return t


def voice_command(text):
    """(name, argument) if the whole message is one of the voice commands, else None."""
    if (text or "").lstrip().startswith("/"):
        return None              # a typed Claude Code command goes to Claude Code
    t = _normal(text)
    if not t or len(t) > 80:
        return None
    for name, rx in _COMMANDS:
        m = rx.fullmatch(t)
        if not m:
            continue
        if name == "model":
            return name, _MODEL_WORDS[m.group(1)]
        if name == "effort":
            return name, _EFFORT_WORDS[m.group(1) or m.group(2)]
        if name == "approval":
            n = m.group("n") or m.group("m")
            return name, _APPROVAL_WORDS[n] if n else next(int(k[1]) for k in ("p1", "p2", "p3", "p4") if m.group(k))
        if name == "switch":
            q = (m.group("q") or m.group("q2") or "").strip()
            if q in ("new", "a new", "fresh", "a fresh"):
                return "new", None
            return name, q
        return name, None
    return _near_miss(t)


# Near misses (1 Oct 2026: whisper heard "set effort to low" as "set
# effort to learn", then "love"). Two kinds are accepted, and Jarvis says what
# it took them as, so a wrong guess is heard at once:
# - a known command frame with a misheard value ("set effort to learn", "use
#   sonic"): the value goes to the nearest level or model. Effort levels mostly
#   start with different letters, so inside that frame the first letter is
#   enough for low and high;
# - a short message that is nearly a whole command ("new chap", "compact this
#   chap"), by spelling similarity.
_EFFORT_ALIASES = {"lo": "low", "loh": "low", "law": "low", "love": "low", "learn": "low", "loo": "low",
                   "lowe": "low", "blow": "low", "slow": "low", "flow": "low", "glow": "low", "local": "low",
                   "hi": "high", "hai": "high", "height": "high", "hide": "high", "hike": "high", "hire": "high",
                   "median": "medium", "meeting": "medium", "medi": "medium", "mid": "medium", "middle": "medium",
                   "mix": "max", "macs": "max", "mac": "max", "maxi": "max", "maximum": "max", "massive": "max",
                   "extra": "extra high", "extra hi": "extra high", "extra height": "extra high"}
_MODEL_ALIASES = {"sonic": "sonnet", "sonnets": "sonnet", "sonett": "sonnet", "son it": "sonnet", "sunnet": "sonnet",
                  "summit": "sonnet", "sonar": "sonnet", "octopus": "opus", "opal": "opus", "hopus": "opus",
                  "oh pus": "opus", "office": "opus", "opus's": "opus", "haikus": "haiku", "hi coo": "haiku",
                  "hike you": "haiku", "hiker": "haiku", "high coo": "haiku", "fable's": "fable", "fables": "fable",
                  "fabel": "fable", "favel": "fable", "cable": "fable", "table": "fable", "able": "fable",
                  "defaults": "default"}
_NEAR_FRAMES = [
    ("effort", re.compile(r"(?:set |change |switch |make )?(?:the |my )?(?:effort|effect|efforts|a fort|effort level)"
                          r"(?: level)?(?: to| too| two)? (?P<v>[a-z']+(?: [a-z']+)?)")),
    ("effort", re.compile(r"(?:use |switch to )?(?P<v>[a-z']+(?: [a-z']+)?) (?:effort|effect|efforts)")),
    ("model", re.compile(r"(?:use|switch to|change to|swap to|set the model to|change the model to|switch the model to) "
                         r"(?:the )?(?P<v>[a-z']+(?: [a-z']+)?)(?: model)?")),
]
_NEAR_PHRASES = [("help", "voice commands"), ("help", "what can i say"), ("new", "new chat"),
                 ("new", "start a new chat"), ("compact", "compact this chat"), ("compact", "compact the chat"),
                 ("chats", "list my chats"), ("previous", "go back to the last chat"),
                 ("usage", "how much have i used"), ("status", "which chat is this"), ("inbox", "check my inbox"),
                 ("agents", "how are my agents"), ("agents", "how are my agents getting on")]


def _nearest(word, choices, aliases, cutoff):
    import difflib
    if word in choices:
        return word
    if word in aliases:
        return aliases[word]
    hit = difflib.get_close_matches(word, list(choices) + list(aliases), n=1, cutoff=cutoff)
    return (aliases.get(hit[0], hit[0])) if hit else None


def _near_miss(t):
    """(name, argument, heard) for a misheard command, else None."""
    import difflib
    for name, rx in _NEAR_FRAMES:
        m = rx.fullmatch(t)
        if not m:
            continue
        v = m.group("v")
        if name == "effort":
            level = _nearest(v, _EFFORT_WORDS, _EFFORT_ALIASES, 0.7)
            if level is None and v[:1] in ("l", "h") and " " not in v:
                level = "low" if v[0] == "l" else "high"
            if level:
                return "effort", _EFFORT_WORDS[level], v
        else:
            model = _nearest(v, _MODEL_WORDS, _MODEL_ALIASES, 0.75)
            if model:
                return "model", _MODEL_WORDS[model], v
    if len(t.split()) <= 6:
        best = max(((difflib.SequenceMatcher(None, t, p).ratio(), name, p) for name, p in _NEAR_PHRASES))
        if best[0] >= 0.85:
            return best[1], None, t
    return None


def _spoken_tokens(n):
    if n is None:
        return None
    if n >= 1_000_000:
        return "%.1f million tokens" % (n / 1e6)
    if n >= 1000:
        return "%d thousand tokens" % round(n / 1000)
    return "%d tokens" % n


def _spoken_money(usd):
    if usd < 1:
        return "%d cents" % round(usd * 100)
    return "%.2f dollars" % usd


_STOP = {"the", "a", "an", "my", "chat", "about", "on", "of", "one", "to", "and", "for", "with", "that", "it"}


def find_chat(query):
    """The voice chat whose title best matches the spoken words, or (None, reason)."""
    words = {w for w in re.findall(r"[a-z0-9']+", query.lower()) if w not in _STOP}
    if not words:
        return None, "Which chat? Say a word from its name."
    scored = []
    for c in list_chats()["chats"]:
        if not c.get("exists"):
            continue
        title = set(re.findall(r"[a-z0-9']+", ((c.get("title") or "") + " " + (c.get("first") or "")).lower()))
        # a spoken "holiday" should find "holidays": match on the start of a word
        score = sum(1 for w in words if any(t.startswith(w) or w.startswith(t) and len(t) > 3 for t in title))
        if score:
            scored.append((score, c))
    if not scored:
        return None, "I couldn't find a chat about %s. Say list my chats to hear them." % query
    best = max(s for s, _ in scored)
    top = [c for s, c in scored if s == best]
    return top[0], None          # newest first, so a tie goes to the most recent


def run_command(command, emit):
    """Do a voice command and say what happened. Called with the turn lock held."""
    name, arg = command[:2]
    heard = command[2] if len(command) > 2 else None
    speaker = Speaker(emit)
    if heard and name in ("effort", "model"):
        speaker.say("I heard %s, and took it as %s." % (heard, (dict(EFFORTS) if name == "effort" else dict(MODELS))
                                                       .get(arg, "the default").lower().split(" (")[0]))
    changed = False
    state = load_state()
    try:
        if name == "help":
            speaker.say(HELP_TEXT)
        elif name == "new":
            new_chat()
            changed = True
            speaker.say("New chat. The last one is kept; say go back to the last chat to return to it.")
        elif name == "compact":
            if not state.get("session_id"):
                speaker.say("There's no chat to compact yet.")
            else:
                speaker.say("Compacting this chat. It can take a minute.")
                events = []
                run_turn("/compact", events.append, speak=False)
                done = next((e for e in events if e.get("type") == "done"), None)
                err = next((e for e in events if e.get("type") == "error"), None)
                before = (done or {}).get("compacted")
                if err or not done:
                    speaker.say("Compacting didn't work: %s" % ((err or {}).get("message") or "it didn't finish"))
                elif before:
                    was = _spoken_tokens(before) if isinstance(before, int) and not isinstance(before, bool) else None
                    speaker.say("Done. " + ("It was %s; now it's a summary." % was if was else "It's now a summary."))
                    changed = True
                else:
                    speaker.say("Claude Code didn't compact it.")
        elif name == "chats":
            chats = [c for c in list_chats()["chats"] if c.get("exists")][:5]
            if not chats:
                speaker.say("There are no chats yet.")
            else:
                names = ". ".join(("This one: " if c["current"] else "") + c["title"].rstrip(".?!") for c in chats)
                speaker.say("Your latest chats. %s. Say switch to the, and a word from the name, chat." % names)
        elif name in ("switch", "previous"):
            if name == "previous":
                sid = state.get("previous_session_id")
                chat, why = (({"id": sid, "title": "the last chat"}, None) if sid
                             else (None, "There's no earlier chat to go back to."))
            else:
                chat, why = find_chat(arg)
            if chat and chat["id"] == state.get("session_id"):
                speaker.say("You're already in that chat.")
            elif chat:
                code, body = open_chat(chat["id"], held=True)
                if code == 200:
                    changed = True
                    size = _spoken_tokens(body.get("context"))
                    speaker.say("Switched to %s.%s" % ((body.get("title") or chat["title"]).rstrip(".?!"),
                                                        " It's at %s." % size if size else ""))
                else:
                    speaker.say("I can't switch to it: %s" % body.get("error"))
            else:
                speaker.say(why)
        elif name == "model":
            update_state(lambda s: s.__setitem__("model", arg))
            speaker.say("From the next message I'll use %s." % (dict(MODELS)[arg] if arg else
                        "the default model, %s" % (desk_defaults()[0] or "Claude Code's own")).replace("[1m]", ""))
        elif name == "effort":
            update_state(lambda s: s.__setitem__("effort", arg))
            speaker.say("Effort set to %s." % (dict(EFFORTS)[arg].lower() if arg else "the default, " + VOICE_EFFORT))
        elif name == "approval":
            update_state(lambda s: s.__setitem__("approval", arg))
            speaker.say("Approval level %d. %s" % (arg, APPROVAL_SPOKEN[arg]))
        elif name == "inbox":
            if inbox.paused() is None:
                speaker.say("Checking your inbox.")
            try:
                news, trouble = inbox.check()
                speaker.say(" ".join(news + trouble) or "Nothing new. A note saved in the last few minutes may not show yet.")
            except (inbox.InboxError, OSError) as exc:
                speaker.say("I couldn't check it: %s." % str(exc).rstrip("."))
        elif name == "agents":
            try:
                speaker.say(waiting.spoken())
            except (inbox.InboxError, phone_questions.QuestionError, OSError) as exc:
                speaker.say("I couldn't look: %s." % str(exc).rstrip("."))
        elif name == "usage":
            u = usage_summary()
            bits = ["Today, %d messages, about %s." % (u["today"]["turns"], _spoken_money(u["today"]["cost"])),
                    "This week, %d, about %s." % (u["week"]["turns"], _spoken_money(u["week"]["cost"]))]
            size = _spoken_tokens(u["chat"].get("context"))
            if size:
                bits.append("This chat is at %s, which every message re-reads." % size)
            speaker.say(" ".join(bits) + " Those are API list prices.")
        elif name == "status":
            chat = next((c for c in list_chats()["chats"] if c["current"]), None)
            model = dict(MODELS).get(state.get("model", ""), "Default")
            if not state.get("model"):
                model = "the default, %s" % (desk_defaults()[0] or "Claude Code's own").replace("[1m]", "")
            size = _spoken_tokens((chat or {}).get("context"))
            speaker.say(("This chat is %s%s. " % (chat["title"].rstrip(".?!"), ", at %s" % size if size else "") if chat
                         else "This is a new chat. ") + "The model is %s, and approvals are at level %d." % (
                             model, approval_level(state)))
    finally:
        speaker.close()
    sys.stderr.write("command: %s %s%s\n" % (name, arg if arg is not None else "",
                                               " (heard %r)" % heard if heard else ""))
    emit({"type": "done", "command": name, "chat_changed": changed, "session": load_state().get("session_id")})


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

# Phone questions (28 Dec 2026): facts asked for on the phone at the right time,
# each answer dealt with by its own Claude session. See phone_questions.py (the
# store) and phone_answers.py (the sessions). They never touch the voice chat:
# not its session, its lock or its approval level.
_answers = phone_answers.Worker(
    REPO,
    lambda: {"claude": CLAUDE, "user": USER, "ask_dirs": ASK_DIRS, "model": desk_defaults()[0]},
    lambda entry: log_turn(entry))


CLOUD_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>What the agent gets</title><style>body{background:#0b0f14;color:#dbe4ee;font:16px/1.5 system-ui,sans-serif;margin:0 auto;
max-width:44rem;padding:20px}h1{font-size:20px;margin:0 0 4px}p{color:#8fa3b8;margin:0 0 16px}pre{white-space:pre-wrap;
overflow-wrap:anywhere;background:#131a22;border:1px solid #223041;border-radius:12px;padding:14px;font:14px/1.5 ui-monospace,monospace}</style>
<h1>%s</h1><p>For %s. This is the exact text the cloud agent is started with, besides its standing instructions.
Answer yes or no in Jarvis.</p><pre>%s</pre>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if self.path.split("?")[0].endswith(("/api/log", "/api/wake")):
            return                    # a "client:" / "wake:" line says it all
        sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _address(self):
        """This server as the phone reaches it, for links; None if the request doesn't say."""
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
        if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", host):
            return None
        return "%s://%s/voice" % ("https" if self.headers.get("X-Forwarded-Proto") == "https" else "http", host)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        query = {k: v[-1] for k, v in parse_qs(self.path.partition("?")[2]).items()}
        if path in ("/", "/voice"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path.endswith("/api/state"):
            state = load_state()
            sid = state.get("session_id")
            info = (state.get("chats") or {}).get(sid) or {}
            if sid and not info.get("context"):
                tp = transcript_path(sid)
                info = dict(info, **{k: v for k, v in ((session_meta(tp) if tp else None) or {}).items()
                                     if k in ("context", "model") and v})
            self._json(200, {"stt": "whisper" if whisper_available() else "browser",
                             "session": sid,
                             "busy": _turn_lock.locked(),
                             "tools": ALLOWED_TOOLS, "ask": ASK_RULES,
                             "pending_question": _pending["id"],
                             "wake": _wake.available(),
                             # v0.7: what this server can do, so a client can hide the rest.
                             "features": ["settings", "chats", "browse", "usage", "questions"],
                             "settings": settings_view(state),
                             "chat": {"id": sid, "context": info.get("context"), "model": info.get("model"),
                                      "origin": info.get("origin")}})
        elif path.endswith(("/api/chats", "/api/projects", "/api/sessions", "/api/transcript", "/api/usage",
                            "/api/usage/plan", "/api/questions", "/api/waiting")):
            # These return what was said in past sessions, so like every POST
            # they need the header: a page on another site can't send it
            # without a CORS preflight, which this server never answers.
            if self.headers.get("X-Voice-Agent") != "1":
                self._json(403, {"error": "missing X-Voice-Agent header"})
                return
            if path.endswith("/api/chats"):
                self._json(200, list_chats())
            elif path.endswith("/api/projects"):
                self._json(200, {"projects": list_projects(), "home": REPO_PROJECT})
            elif path.endswith("/api/sessions"):
                got = list_sessions(query.get("project", REPO_PROJECT))
                self._json(200 if got else 404, got or {"error": "no such project"})
            elif path.endswith("/api/transcript"):
                tp = transcript_path(query.get("id"), query.get("project", REPO_PROJECT))
                if not tp:
                    self._json(404, {"error": "no such session"})
                    return
                meta = session_meta(tp) or {}
                self._json(200, {"id": query.get("id"), "title": short(meta.get("title") or meta.get("first") or ""),
                                 "context": meta.get("context"), "cost": meta.get("cost"),
                                 "resumable": query.get("project", REPO_PROJECT) == REPO_PROJECT,
                                 "messages": read_transcript(tp)})
            elif path.endswith("/api/questions"):
                try:
                    self._json(200, {"questions": phone_questions.phone_view()})
                except phone_questions.QuestionError as exc:
                    self._json(exc.code, {"error": str(exc)})
            elif path.endswith("/api/waiting"):
                self._json(200, waiting.view(self._address()))
            elif path.endswith("/api/usage/plan"):
                try:
                    self._json(200, plan_usage())
                except Exception as exc:
                    self._json(502, {"error": "%s: %s" % (type(exc).__name__, exc)})
            else:
                self._json(200, usage_summary())
        elif path.endswith("/cloud"):
            # Opened in the phone's browser from the Waiting screen, so it can't send the
            # header; the key, which only that screen is given, stands in for it.
            found = waiting.agent_text(query.get("id"), query.get("key"))
            if found:
                self._send(200, CLOUD_PAGE % tuple(html.escape(w) for w in found), "text/html; charset=utf-8")
            else:
                self._send(404, "Not there any more.", "text/plain; charset=utf-8")
        elif "/audio/" in path:
            name = path.rsplit("/", 1)[-1]
            if not re.fullmatch(r"\d+\.wav", name):
                self._json(404, {"error": "not found"})
                return
            try:
                with open(os.path.join(AUDIO_DIR, name), "rb") as fh:
                    data = fh.read()
            except OSError:
                self._json(404, {"error": "gone"})
                return
            self._send(200, data, "audio/wav")
        elif path.endswith("/favicon.ico"):
            self._send(204, b"", "image/x-icon")
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        # A custom header makes any cross-site request a CORS preflight, which
        # this server never answers -- so another web page open on the phone
        # cannot drive the agent.
        if self.headers.get("X-Voice-Agent") != "1":
            self._json(403, {"error": "missing X-Voice-Agent header"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if path.endswith("/api/wake") and length > MAX_WAKE_BYTES:
            self._json(413, {"error": "wake chunk too long"})
            return
        if length > MAX_WAV_BYTES:
            self._json(413, {"error": "recording too long"})
            return
        body = self.rfile.read(length) if length else b""

        if path.endswith("/api/stop"):
            _current["cancelled"] = True
            answer_pending(None, decision="no")
            _kill(_current["proc"])
            self._json(200, {"ok": True})
        elif path.endswith("/api/log"):
            # Diagnostics from the page (headset mode is invisible otherwise).
            # Written as one line to the journal; never stored or acted on.
            try:
                entry = json.loads(body or b"{}")
            except ValueError:
                entry = {"raw": body[:200].decode("utf-8", "replace")}
            sys.stderr.write("client: %s\n" % json.dumps(entry)[:600])
            sys.stderr.flush()
            self._send(204, b"")
        elif path.endswith("/api/answer"):
            # The answer to a spoken yes/no question: a recording, or JSON with
            # either a tapped decision or text from the phone's own recogniser.
            confirm_id = self.headers.get("X-Confirm-Id") or ""
            ctype = (self.headers.get("Content-Type") or "").split(";")[0]
            heard, decision = None, None
            try:
                if ctype == "audio/wav":
                    if not whisper_available():
                        self._json(400, {"error": "whisper is not installed on the PC"})
                        return
                    heard = transcribe(body)
                else:
                    payload = json.loads(body or b"{}")
                    confirm_id = str(payload.get("id") or confirm_id)
                    decision = payload.get("decision") if payload.get("decision") in ("yes", "no") else None
                    heard = str(payload.get("text") or "")[:1000]
            except Exception as exc:
                self._json(400, {"error": "%s: %s" % (type(exc).__name__, exc)})
                return
            verdict = answer_pending(confirm_id, heard=heard, decision=decision)
            if verdict is None:
                self._json(409, {"error": "that question has already been answered", "heard": heard})
                return
            self._json(200, {"verdict": verdict, "heard": heard})
        elif path.endswith("/api/new"):
            if _turn_lock.locked():
                self._json(409, {"error": "a turn is running"})
                return

            self._json(200, {"ok": True, "previous": new_chat()})
        elif path.endswith("/api/questions/reply"):
            # An answer to a phone question. A 200 means it's saved on disk;
            # until then the phone keeps it and sends it again.
            try:
                p = json.loads(body or b"{}")
                q = phone_questions.reply(str(p["id"]), int(p["round"]), str(p.get("reply_id") or ""),
                                          str(p.get("text") or ""), p.get("replied_at"))
            except phone_questions.QuestionError as exc:
                self._json(exc.code, {"error": str(exc)})
                return
            except (ValueError, KeyError, TypeError) as exc:
                self._json(400, {"error": "bad request: %s" % exc})
                return
            _answers.nudge()
            self._json(200, {"ok": True, "status": q["status"]})
        elif path.endswith("/api/waiting/check"):
            # The app's "Check inbox": what "check my inbox" does, without speech.
            try:
                news, trouble = inbox.check()
                self._json(200, {"message": " ".join(short(t, 300) for t in news + trouble) or "Nothing new in the inbox."})
            except (inbox.InboxError, OSError) as exc:
                self._json(502, {"error": "Couldn't check the inbox: %s" % exc})
        elif path.endswith("/api/waiting/pause"):
            # The switch on the app's Waiting screen. It stops every kind of check: see inbox.py.
            try:
                on = json.loads(body or b"{}")["paused"]
                if not isinstance(on, bool):
                    raise ValueError("paused must be true or false")
            except (ValueError, KeyError, TypeError) as exc:
                self._json(400, {"error": "bad request: %s" % exc})
                return
            try:
                inbox.set_paused(on)
                self._json(200, waiting.switch())
            except OSError as exc:
                self._json(500, {"error": "Couldn't save that: %s" % exc})
        elif path.endswith("/api/chats/compact"):
            self._compact()
        elif path.endswith(("/api/settings", "/api/chats/open", "/api/chats/rename")):
            try:
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if path.endswith("/api/settings"):
                # Model, effort and approval level for the next turn onwards, in whichever chat.
                allowed = {"model": {k for k, _ in MODELS}, "effort": {k for k, _ in EFFORTS},
                           "approval": {str(n) for n, _, _ in APPROVALS}}
                bad = [k for k in allowed if k in payload and str(payload[k] or "") not in allowed[k]]
                if bad:
                    self._json(400, {"error": "unknown %s: %s" % (bad[0], payload[bad[0]])})
                    return
                update_state(lambda s: s.update({k: int(payload[k]) if k == "approval" else str(payload[k] or "")
                                                 for k in allowed if k in payload}))
                sys.stderr.write("settings: %s\n" % json.dumps({k: payload[k] for k in allowed if k in payload}))
                self._json(200, settings_view())
            elif path.endswith("/api/chats/open"):
                code, out = open_chat(str(payload.get("id") or ""))
                if code == 200:
                    sys.stderr.write("chat: opened %s\n" % out["id"])
                self._json(code, out)
            else:
                sid = str(payload.get("id") or "")
                if not SESSION_ID.match(sid):
                    self._json(400, {"error": "bad chat id"})
                    return
                name = " ".join(str(payload.get("name") or "").split())[:80]

                def rename(state):
                    info = state.setdefault("chats", {}).setdefault(sid, {})
                    if name:
                        info["name"] = name
                    else:
                        info.pop("name", None)
                update_state(rename)
                self._json(200, {"ok": True, "id": sid, "name": name})
        elif path.endswith("/api/wake"):
            # A chunk of sound from the phone's held mic, as raw 16 kHz PCM.
            # X-Wake-Reset: 1 marks the start of a new stretch of sound.
            if not _wake.available():
                self._json(404, {"error": "wake word not installed on the PC"})
                return
            if len(body) % 2:
                body = body[:-1]
            try:
                hit, score = _wake.feed(body, self.headers.get("X-Wake-Reset") == "1")
            except Exception as exc:
                self._json(500, {"error": "%s: %s" % (type(exc).__name__, exc)})
                return
            if hit:
                sys.stderr.write("wake: hit %.3f\n" % score)
            self._json(200, {"hit": hit, "score": round(score, 3)})
        elif path.endswith("/api/turn"):
            self._turn(body)
        else:
            self._json(404, {"error": "not found"})

    def _compact(self):
        """Claude Code's /compact on the active chat, from a button: the chat is
        summarised, so each later message re-reads the summary, not all of it
        (the voice chat of 23-30 Sep re-read 430k tokens, ~$0.27, every time)."""
        if not load_state().get("session_id"):
            self._json(400, {"error": "no chat to compact yet"})
            return
        if not _turn_lock.acquire(blocking=False):
            self._json(409, {"error": "still working on the last one"})
            return
        events = []
        try:
            _current["cancelled"] = False
            run_turn("/compact", events.append, speak=False)
        except Exception as exc:
            events.append({"type": "error", "message": "%s: %s" % (type(exc).__name__, exc)})
        finally:
            _turn_lock.release()
        err = next((e for e in events if e.get("type") == "error"), None)
        done = next((e for e in events if e.get("type") == "done"), None)
        if err or not done:
            self._json(502, {"error": (err or {}).get("message") or "compacting didn't finish"})
            return
        sys.stderr.write("chat: compacted %s (was %s tokens)\n" % (done.get("session"), done.get("compacted")))
        text = next((t.get("reply") for t in reversed(turn_log()) if t.get("prompt") == "/compact"), "")
        before = done.get("compacted")
        self._json(200, {"ok": True, "compacted": bool(before),
                         # a count, or True when Claude Code didn't say (bool is an int in Python)
                         "before": before if isinstance(before, int) and not isinstance(before, bool) else None,
                         "result": (text or "")[:500]})

    def _turn(self, body):
        if not _turn_lock.acquire(blocking=False):
            self._json(409, {"error": "still working on the last one"})
            return
        try:
            _current["cancelled"] = False
            prune_audio()
            ctype = (self.headers.get("Content-Type") or "").split(";")[0]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            out_lock = threading.Lock()

            def emit(obj):
                data = (json.dumps(obj) + "\n").encode()
                with out_lock:
                    try:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                        self.wfile.flush()
                    except OSError:
                        pass     # phone went away; the turn still finishes

            try:
                if ctype == "audio/wav":
                    if not whisper_available():
                        emit({"type": "error", "message": "whisper is not installed on the PC"})
                        return
                    emit({"type": "status", "text": "transcribing"})
                    t0 = time.time()
                    text = transcribe(body)
                    emit({"type": "transcript", "text": text,
                          "ms": int((time.time() - t0) * 1000)})
                else:
                    payload = json.loads(body or b"{}")
                    text = str(payload.get("text") or "").strip()[:4000]
                    emit({"type": "transcript", "text": text})
                if not text:
                    emit({"type": "error", "message": "I didn't catch anything"})
                    return
                command = voice_command(text)
                if command:
                    run_command(command, emit)
                    return
                emit({"type": "status", "text": "thinking"})
                run_turn(text, emit)
            except Exception as exc:   # report it to the phone rather than hang
                emit({"type": "error", "message": "%s: %s" % (type(exc).__name__, exc)})
        finally:
            # Before the end of the reply is sent, not after: a client that sent its next
            # message the moment the reply ended was told "still working on the last one"
            # (28 Dec 2026, a test on a busy computer).
            _turn_lock.release()
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                pass


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#16181d">
<title>Jarvis</title>
<link rel="icon" href="data:,">
<style>
:root { --bg:#f6f5f2; --panel:#fff; --ink:#1d1f24; --muted:#6b6f78; --line:#e3e1dc;
        --accent:#c2562f; --accent-ink:#fff; --you:#eef2f7; --tool:#8a8f98; --err:#b3261e; }
@media (prefers-color-scheme: dark) { :root { --bg:#16181d; --panel:#1f2229; --ink:#e8e8ea;
        --muted:#9aa0aa; --line:#2e323a; --accent:#e0714a; --accent-ink:#16181d; --you:#262b34;
        --tool:#7b818c; --err:#f2b8b5; } }
* { box-sizing:border-box; }
html,body { margin:0; height:100%; background:var(--bg); color:var(--ink);
  font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
body { display:flex; flex-direction:column; max-width:640px; margin:0 auto;
  padding:12px 16px calc(16px + env(safe-area-inset-bottom)); }
header { display:flex; align-items:center; gap:8px; }
h1 { font-size:17px; margin:0; flex:1; }
.pill { font-size:12px; color:var(--muted); border:1px solid var(--line); border-radius:99px; padding:2px 8px; }
button.small { font:inherit; font-size:14px; background:var(--panel); color:var(--ink);
  border:1px solid var(--line); border-radius:8px; padding:6px 10px; }
#log { flex:1; overflow-y:auto; margin:12px 0; display:flex; flex-direction:column; gap:8px; min-height:0; }
.msg { padding:8px 12px; border-radius:12px; max-width:92%; white-space:pre-wrap; overflow-wrap:anywhere; }
.you { background:var(--you); align-self:flex-end; }
.claude { background:var(--panel); border:1px solid var(--line); align-self:flex-start; }
.tool { color:var(--tool); font-size:13px; align-self:flex-start; padding:0 4px; }
.err { color:var(--err); font-size:14px; align-self:flex-start; padding:0 4px; }
#headset.on, #pocket.on, #wake.on, #pip.on { background:var(--accent); color:var(--accent-ink); border-color:var(--accent); }
.confirm { align-self:stretch; border:2px solid var(--accent); border-radius:12px; padding:10px 12px; background:var(--panel); }
.confirm code { display:block; font:13px ui-monospace,Menlo,monospace; color:var(--muted); margin:6px 0 10px;
  white-space:pre-wrap; overflow-wrap:anywhere; max-height:9em; overflow-y:auto; }
.confirm .btns { display:flex; gap:8px; }
.confirm .btns button { flex:1; font:600 16px system-ui; padding:10px; border-radius:8px;
  border:1px solid var(--line); background:var(--panel); color:var(--ink); }
.confirm .btns .yes { background:var(--accent); color:var(--accent-ink); border-color:var(--accent); }
.confirm .verdict { font-weight:600; }
#status { text-align:center; color:var(--muted); min-height:22px; font-size:14px; }
#talk { display:block; margin:8px auto 12px; width:132px; height:132px; border-radius:50%;
  border:none; background:var(--accent); color:var(--accent-ink); font:600 18px system-ui;
  box-shadow:0 4px 18px rgba(0,0,0,.18); touch-action:manipulation; -webkit-tap-highlight-color:transparent; }
#talk.rec { animation:pulse 1.2s ease-in-out infinite; }
#talk.busy { background:var(--muted); }
@keyframes pulse { 50% { transform:scale(1.07); } }
.row { display:flex; gap:8px; }
.row select { flex:1; min-width:0; font:inherit; font-size:14px; padding:6px 8px; border-radius:8px;
  border:1px solid var(--line); background:var(--panel); color:var(--ink); }
.row select[hidden] { display:none; }
.row input { flex:1; min-width:0; font:inherit; padding:8px 10px; border-radius:8px;
  border:1px solid var(--line); background:var(--panel); color:var(--ink); }
#chatinfo { text-align:center; color:var(--muted); font-size:12px; min-height:16px; margin-top:4px; }
#panel { position:fixed; inset:0; background:rgba(0,0,0,.45); display:flex; align-items:flex-end; z-index:10; }
#panel[hidden] { display:none; }
#panel .sheet { background:var(--bg); width:100%; max-width:640px; margin:0 auto; max-height:85vh; overflow-y:auto;
  border-radius:14px 14px 0 0; padding:12px 16px calc(16px + env(safe-area-inset-bottom)); }
#panel .bar { display:flex; gap:8px; align-items:center; margin-bottom:8px; }
#panel .bar b { flex:1; overflow-wrap:anywhere; }
.item { display:block; width:100%; text-align:left; font:inherit; background:var(--panel); color:var(--ink);
  border:1px solid var(--line); border-radius:10px; padding:8px 10px; margin-bottom:6px; }
.item small { display:block; color:var(--muted); font-size:12px; }
.item.cur { border-color:var(--accent); }
.tr { white-space:pre-wrap; overflow-wrap:anywhere; font-size:14px; margin:6px 0; }
</style>
</head>
<body>
<header>
  <h1>Jarvis</h1>
  <span class="pill" id="stt">…</span>
  <button class="small" id="headset" title="Use the headphones' play/pause button to talk">🎧</button>
  <button class="small" id="pocket" title="Keep the mic open so headset mode works with the screen locked (replies at call quality)">📌</button>
  <button class="small" id="wake" hidden title="Listen for &quot;Hey Jarvis&quot; (turns on pocket mode)">👂</button>
  <button class="small" id="pip" hidden title="Floating status window: may keep the mic live off the main screen">🖼</button>
  <button class="small" id="new" title="Start a fresh conversation">New</button>
</header>
<div class="row" style="margin-top:8px">
  <select id="model" hidden title="Model for the next message"></select>
  <select id="effort" hidden title="Effort for the next message"></select>
  <select id="approval" hidden title="What Jarvis asks before doing"></select>
  <button class="small" id="chats" hidden title="Past chats, and every session by folder">Chats</button>
</div>
<div id="chatinfo"></div>
<div id="log"></div>
<div id="status">Tap to talk</div>
<button id="talk">Talk</button>
<div class="row" style="margin-bottom:8px"><select id="micpick" hidden title="Which mic pocket mode records from"></select></div>
<div id="panel" hidden><div class="sheet"><div class="bar"><b id="ptitle">Chats</b>
  <button class="small" id="pback" hidden>Back</button><button class="small" id="pclose">Close</button></div>
  <div id="plist"></div></div></div>
<video id="pipvideo" muted playsinline style="position:fixed;left:0;bottom:0;width:2px;height:2px;opacity:0;pointer-events:none"></video>
<div class="row">
  <input id="typed" placeholder="…or type" enterkeyhint="send" autocomplete="off">
  <button class="small" id="stop">Stop</button>
</div>
<script>
const $ = s => document.querySelector(s);
const logEl = $('#log'), statusEl = $('#status'), talk = $('#talk');
let stt = 'browser', ctx = null, rec = null, busy = false, current = null;
let pending = null, pendingCard = null;   // a yes/no question waiting for an answer
let pendingQuestion = '', pendingTimer = null;
let lastAutoSend = 0;                     // when auto-send last fired (ms)
let playQueue = Promise.resolve(), sources = [], playEpoch = 0;

function add(cls, text) {
  const d = document.createElement('div'); d.className = 'msg ' + cls; d.textContent = text;
  logEl.appendChild(d); logEl.scrollTop = logEl.scrollHeight; return d;
}
function status(t) { statusEl.textContent = t; mediaStatus(t); pipDraw(); }

// Report what the page is doing to the server's journal, so a problem on the
// phone can be diagnosed from the PC (journalctl --user -u voice-agent | grep client).
// Headset mode lives entirely in the browser and was otherwise invisible.
function dbg(event, data) {
  try {
    fetch('/voice/api/log', { method: 'POST', keepalive: true,
      headers: { 'X-Voice-Agent': '1', 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ event, vis: document.visibilityState }, data || {})) });
  } catch (e) {}
}
window.addEventListener('error', e => dbg('js-error', { msg: String(e.message), line: e.lineno }));
document.addEventListener('visibilitychange', () => dbg('visibility'));
dbg('load', { ua: navigator.userAgent, mediaSession: 'mediaSession' in navigator });
// While a turn runs the big button reads "Interrupt": tapping it stops Claude
// and starts listening, like talking over someone. It used to read "Stop" and
// only stop, which silently killed two turns on the first phone test (23 Sep).
function setBusy(b) { busy = b; talk.classList.toggle('busy', b); talk.textContent = b ? 'Interrupt' : 'Talk'; }

function audioCtx() {
  if (!ctx) ctx = new (window.AudioContext || window.webkitAudioContext)();
  if (ctx.state === 'suspended') ctx.resume();
  return ctx;
}
function beep(freq) {
  const c = audioCtx(), o = c.createOscillator(), g = c.createGain();
  o.frequency.value = freq; g.gain.setValueAtTime(0.15, c.currentTime);
  g.gain.exponentialRampToValueAtTime(0.001, c.currentTime + 0.15);
  o.connect(g).connect(c.destination); o.start(); o.stop(c.currentTime + 0.16);
}

// Replies arrive as a sequence of short wavs; each is fetched and decoded
// as soon as it is announced, but played strictly in order.
function enqueueAudio(url) {
  const epoch = playEpoch;
  const decoded = fetch(url).then(r => r.arrayBuffer()).then(b => audioCtx().decodeAudioData(b));
  playQueue = playQueue.then(() => decoded).then(buf => new Promise(done => {
    if (epoch !== playEpoch) return done();
    const s = audioCtx().createBufferSource(); s.buffer = buf; s.connect(ctx.destination);
    s.onended = () => { sources = sources.filter(x => x !== s); done(); };
    sources.push(s); s.start();
  })).catch(() => {});
}
function silence() { playEpoch++; sources.forEach(s => { try { s.stop(); } catch (e) {} }); sources = []; playQueue = Promise.resolve(); }

// ---- recording: raw PCM -> 16 kHz mono WAV, done here so the PC needs no ffmpeg
// onEnd, when given, turns on end-of-speech detection: once speech has been
// heard, ENDPOINT_MS of quiet sends it; no speech at all for NOSPEECH_MS
// gives up. The threshold tracks the room's own noise floor, so a street
// doesn't read as endless speech. Used in headset mode, where a second
// button press may never arrive (see headset section below).
const ENDPOINT_MS = 1500, NOSPEECH_MS = 8000, MAX_MS = 90000;
const MIC_OPTS = { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } };
async function startRecording(onEnd) {
  const c = audioCtx();
  // Pocket mode holds one mic stream open for its whole duration (see the
  // pocket section); a recording then only attaches to it. Otherwise each
  // recording opens the mic and releases it after.
  const owned = !pocketMic;
  let stream, src, proc;
  if (owned) {
    stream = await navigator.mediaDevices.getUserMedia(MIC_OPTS);
    src = c.createMediaStreamSource(stream);
    proc = c.createScriptProcessor(4096, 1, 1);
  } else ({ stream, src, proc } = pocketMic);
  const chunks = [];
  // The noise floor normally starts from the first frame. After "Hey Jarvis"
  // that frame is often already speech (you talk straight on, or a hidden
  // page starts the recording late), which set the floor at speech level so
  // nothing ever counted as loud: 2 of 3 locked-screen messages gave up after
  // 8s while someone was talking (24 Sep). The wake listener has been measuring
  // the room's floor all along, so start from that when it's running.
  let floor = (!owned && wake && wake.floor != null) ? wake.floor : null;
  let heard = false, quietMs = 0, totalMs = 0, ended = false;
  proc.onaudioprocess = e => {
    const x = e.inputBuffer.getChannelData(0);
    chunks.push(new Float32Array(x));
    if (!onEnd || ended) return;
    let sum = 0; for (let i = 0; i < x.length; i++) sum += x[i] * x[i];
    const rms = Math.sqrt(sum / x.length), ms = x.length / c.sampleRate * 1000;
    totalMs += ms;
    if (floor === null) floor = rms;
    const loud = rms > Math.max(0.015, floor * 3);
    if (!loud) floor = floor * 0.95 + rms * 0.05;       // adapt only on quiet frames
    if (loud) { heard = true; quietMs = 0; } else quietMs += ms;
    const done = (heard && quietMs >= ENDPOINT_MS) || (!heard && totalMs >= NOSPEECH_MS) || totalMs >= MAX_MS;
    if (done) { ended = true; setTimeout(() => onEnd(heard), 0); }
  };
  if (owned) { src.connect(proc); proc.connect(c.destination); }
  return { stop() {
    proc.onaudioprocess = null;
    if (owned) {
      proc.disconnect(); src.disconnect();
      // Releasing the mic lets Bluetooth headphones drop out of call mode
      // before the reply plays, so it plays at music quality.
      stream.getTracks().forEach(t => t.stop());
    }
    return toWav(chunks, c.sampleRate);
  } };
}
function toWav(chunks, rate) {
  const len = chunks.reduce((n, c) => n + c.length, 0), all = new Float32Array(len);
  let o = 0; for (const c of chunks) { all.set(c, o); o += c.length; }
  const ratio = rate / 16000, n = Math.floor(len / ratio), pcm = new Int16Array(n);
  for (let i = 0; i < n; i++) {
    const a = Math.floor(i * ratio), b = Math.min(len, Math.floor((i + 1) * ratio));
    let s = 0; for (let j = a; j < b; j++) s += all[j];
    const v = Math.max(-1, Math.min(1, s / Math.max(1, b - a)));
    pcm[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
  }
  const buf = new ArrayBuffer(44 + pcm.length * 2), dv = new DataView(buf);
  const w = (p, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(p + i, s.charCodeAt(i)); };
  w(0, 'RIFF'); dv.setUint32(4, 36 + pcm.length * 2, true); w(8, 'WAVE'); w(12, 'fmt ');
  dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
  dv.setUint32(24, 16000, true); dv.setUint32(28, 32000, true); dv.setUint16(32, 2, true);
  dv.setUint16(34, 16, true); w(36, 'data'); dv.setUint32(40, pcm.length * 2, true);
  new Int16Array(buf, 44).set(pcm);
  return { blob: new Blob([buf], { type: 'audio/wav' }), seconds: n / 16000 };
}

// ---- browser speech recognition, only when the PC has no whisper
function browserListen() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { add('err', 'No speech recognition available here; type instead.'); return null; }
  const r = new SR(); r.lang = 'en-GB'; r.interimResults = false; r.continuous = true;
  let text = '';
  r.onresult = e => { for (let i = e.resultIndex; i < e.results.length; i++) if (e.results[i].isFinal) text += e.results[i][0].transcript + ' '; };
  const done = new Promise(res => { r.onend = () => res(text.trim()); r.onerror = () => res(text.trim()); });
  r.start();
  return { stop() { r.stop(); return done; } };
}

// ---- a turn
async function send(body, headers) {
  setBusy(true); status('Sending…');
  let reply = null;
  current = new AbortController();
  try {
    const r = await fetch('/voice/api/turn', { method: 'POST', body, signal: current.signal,
      headers: Object.assign({ 'X-Voice-Agent': '1' }, headers) });
    if (!r.ok) { const j = await r.json().catch(() => ({})); throw new Error(j.error || r.status); }
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = '';
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i; while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i); buf = buf.slice(i + 1); if (!line.trim()) continue;
        const ev = JSON.parse(line);
        if (ev.type === 'status') status(ev.text === 'thinking' ? 'Thinking…' : 'Transcribing…');
        else if (ev.type === 'transcript') { if (ev.text) add('you', ev.text); }
        else if (ev.type === 'tool') { add('tool', '⚙ ' + ev.name + (ev.detail ? ' · ' + ev.detail : '')); reply = null; }
        else if (ev.type === 'say') {
          status('Speaking…');
          if (!reply) reply = add('claude', ''); reply.textContent += (reply.textContent ? ' ' : '') + ev.text.trim();
          logEl.scrollTop = logEl.scrollHeight; enqueueAudio(ev.audio);
        }
        else if (ev.type === 'confirm') { showConfirm(ev); reply = null; }
        else if (ev.type === 'confirmed') { closeConfirm(ev.verdict); }
        else if (ev.type === 'ping') { /* keepalive while waiting for an answer */ }
        else if (ev.type === 'error') { add('err', ev.message); beep(220); }
        else if (ev.type === 'done' && ev.cancelled) add('tool', 'stopped');
        else if (ev.type === 'done' && ev.command) afterCommand(ev);
        else if (ev.type === 'done') chatInfo([ev.context ? tokens(ev.context) + ' tokens' : '',
          ev.cost != null ? 'this reply ' + money(ev.cost) : '', (ev.model || '').replace(/^claude-/, '')].filter(Boolean).join(' · '));
      }
    }
  } catch (e) { if (e.name !== 'AbortError') { add('err', String(e.message || e)); beep(220); } }
  current = null; setBusy(false);
  if (rec) talk.textContent = 'Send';          // interrupted turn ended mid-recording
  if (pending) closeConfirm('no');
  playQueue.then(() => { if (!busy && !rec) status('Tap to talk'); });
}

// ---- spoken permission: Claude wants to do something outside read/edit
function showConfirm(ev) {
  pending = ev.id;
  const card = document.createElement('div'); card.className = 'msg confirm';
  const q = document.createElement('div'); q.textContent = ev.question;
  const code = document.createElement('code'); code.textContent = ev.detail || '';
  const btns = document.createElement('div'); btns.className = 'btns';
  for (const [label, decision] of [['Yes', 'yes'], ['No', 'no']]) {
    const b = document.createElement('button'); b.textContent = label;
    if (decision === 'yes') b.className = 'yes';
    b.onclick = () => answer(JSON.stringify({ id: ev.id, decision }), { 'Content-Type': 'application/json' });
    btns.appendChild(b);
  }
  card.append(q, code, btns); logEl.appendChild(card); logEl.scrollTop = logEl.scrollHeight;
  pendingCard = card; pendingQuestion = ev.question || '';
  talk.classList.remove('busy'); talk.textContent = 'Answer';
  status('Question: yes or no?'); beep(520);
  // A question is easy to miss off-screen: on 24 Sep one waited ~50s and the
  // next "Hey Jarvis" message was taken as its answer. So it shows in the
  // floating window, and a double beep repeats every 20s until it's answered.
  clearInterval(pendingTimer);
  pendingTimer = setInterval(() => {
    if (pending !== ev.id) { clearInterval(pendingTimer); return; }
    if (!rec) { beep(520); setTimeout(() => beep(520), 220); dbg('question-reminder'); }
  }, 20000);
}
function closeConfirm(verdict) {
  if (pendingCard) {
    const btns = pendingCard.querySelector('.btns');
    if (btns) { const v = document.createElement('div'); v.className = 'verdict';
      v.textContent = verdict === 'yes' ? '✓ Approved'
        : verdict === 'other' ? '↪ Not a yes or no: passed on as your message' : '✗ Not approved';
      btns.replaceWith(v); }
  }
  pending = null; pendingCard = null; pendingQuestion = ''; clearInterval(pendingTimer);
  pipDraw();
  if (busy) { talk.classList.add('busy'); talk.textContent = 'Interrupt'; status('Thinking…'); }
}
async function answer(body, headers) {
  const id = pending; if (!id) return;
  status('Checking your answer…');
  try {
    const r = await fetch('/voice/api/answer', { method: 'POST', body,
      headers: Object.assign({ 'X-Voice-Agent': '1', 'X-Confirm-Id': id }, headers) });
    const j = await r.json().catch(() => ({}));
    if (j.heard) add('you', j.heard);
    if (!r.ok) add('err', j.error || String(r.status));
  } catch (e) { add('err', String(e.message || e)); }
}

async function stopAll() {
  silence();
  if (current) { fetch('/voice/api/stop', { method: 'POST', headers: { 'X-Voice-Agent': '1' } }); }
  status('Stopped');
}

// One action behind the big button, the headset button and auto-send.
async function talkAction() {
  audioCtx();
  if (rec) {                                   // second tap: finish and send
    const r = rec, forAnswer = r.forAnswer; rec = null; talk.classList.remove('rec'); beep(660);
    talk.textContent = forAnswer ? 'Answer' : (busy ? 'Interrupt' : 'Talk');
    // Where it goes: an answer to the waiting question, or a new turn.
    const deliver = forAnswer ? answer : send;
    if (stt === 'whisper') {
      const { blob, seconds } = r.stop();
      if (seconds < 0.4) { status('Too short'); return; }
      deliver(blob, { 'Content-Type': 'audio/wav' });
    } else {
      const text = await r.stop();
      if (!text) { status("Didn't catch that"); return; }
      deliver(JSON.stringify(forAnswer ? { id: forAnswer, text } : { text }), { 'Content-Type': 'application/json' });
    }
    return;
  }
  // A tap just after auto-send is the habitual "Send" tap arriving late, not
  // an interrupt: on 24 Sep one landed 0.7s after auto-send and cancelled the
  // message it was meant to send.
  if (busy && !pending && Date.now() - lastAutoSend < 2000) { dbg('tap-after-autosend-ignored'); return; }
  if (busy && !pending) { add('tool', '✋ interrupted'); await stopAll(); }
  silence();                                  // talking over a reply cuts it off
  try {
    let mine = null;
    const onEnd = headset ? heard => {           // auto-send (headset mode only)
      if (rec !== mine) return;                  // already sent by hand
      dbg('auto-end', { heard });
      if (heard) lastAutoSend = Date.now();
      if (heard) { talkAction(); return; }
      rec = null; mine.stop(); talk.classList.remove('rec');
      talk.textContent = pending ? 'Answer' : (busy ? 'Interrupt' : 'Talk');
      status("Didn't hear anything"); beep(220);
    } : undefined;
    mine = stt === 'whisper' ? await startRecording(onEnd) : browserListen();
    rec = mine;
    if (!rec) return;
    rec.forAnswer = pending;
    talk.classList.remove('busy'); talk.classList.add('rec'); talk.textContent = 'Send';
    const how = headset ? 'pause when done' : 'tap to send';
    status(pending ? 'Listening for yes or no… ' + how : 'Listening… ' + how); beep(880);
    dbg('listening', { headset, forAnswer: !!pending });
  } catch (e) { rec = null; dbg('mic-fail', { msg: e.name + ': ' + e.message }); add('err', 'Microphone: ' + e.message); beep(220); }
}
talk.onclick = talkAction;

// ---- headset mode (step 3): the headphones' play/pause button is Talk/Send.
// Android only routes media keys to a page that is playing media, so headset
// mode plays a near-silent loop through an <audio> element to hold the media
// session; Web Audio playback alone doesn't count. The status is mirrored to
// the lock-screen media notification. Every press is logged in the
// conversation, so a press that never arrives is visible when testing.
let headset = false, keepAlive = null;
function silentLoop() {
  // 30 s at 8 kHz of dither far below hearing (about -80 dB). Pure digital
  // silence is sometimes treated as "not playing" and loses the session.
  // It was 5 s at first, and Chrome on Android gives media controls only to
  // media LONGER than 5 s, so the headset button never arrived (23 Sep).
  const n = 240000, buf = new ArrayBuffer(44 + n * 2), dv = new DataView(buf);
  const w = (p, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(p + i, s.charCodeAt(i)); };
  w(0, 'RIFF'); dv.setUint32(4, 36 + n * 2, true); w(8, 'WAVE'); w(12, 'fmt ');
  dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
  dv.setUint32(24, 8000, true); dv.setUint32(28, 16000, true); dv.setUint16(32, 2, true);
  dv.setUint16(34, 16, true); w(36, 'data'); dv.setUint32(40, n * 2, true);
  for (let i = 0; i < n; i++) dv.setInt16(44 + i * 2, (Math.random() * 7 | 0) - 3, true);
  return URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
}
function mediaStatus(t) {
  if (!headset || !('mediaSession' in navigator)) return;
  try { navigator.mediaSession.metadata = new MediaMetadata({ title: t, artist: 'Voice Agent', album: 'Press play to talk' }); } catch (e) {}
}
async function headsetOn() {
  if (!('mediaSession' in navigator)) { add('err', 'This browser has no media session support.'); return; }
  audioCtx();
  keepAlive = new Audio(silentLoop()); keepAlive.loop = true;
  for (const ev of ['play', 'pause', 'ended', 'error', 'stalled'])
    keepAlive.addEventListener(ev, () => dbg('loop-' + ev, { t: keepAlive && +keepAlive.currentTime.toFixed(1) }));
  try { await keepAlive.play(); } catch (e) { dbg('headset-fail', { msg: e.message }); add('err', 'Could not start headset mode: ' + e.message); keepAlive = null; return; }
  headset = true;
  dbg('headset-on', { duration: keepAlive.duration, paused: keepAlive.paused });
  const ms = navigator.mediaSession;
  const keep = () => { keepAlive && keepAlive.play().catch(() => {}); ms.playbackState = 'playing'; };
  const press = name => () => { dbg('press', { name, rec: !!rec, busy, pending: !!pending }); keep(); add('tool', '🎧 ' + name); talkAction(); };
  ms.setActionHandler('play', press('play'));
  ms.setActionHandler('pause', press('pause'));
  for (const [a, f] of [['nexttrack', () => { keep(); add('tool', '🎧 next: stop'); stopAll(); }],
                        ['previoustrack', () => { keep(); add('tool', '🎧 previous: stop'); stopAll(); }],
                        ['stop', () => { keep(); add('tool', '🎧 stop'); stopAll(); }]]) {
    try { ms.setActionHandler(a, f); } catch (e) {}
  }
  ms.playbackState = 'playing';
  $('#headset').classList.add('on'); mediaStatus(statusEl.textContent);
  add('tool', '🎧 headset mode on: play/pause = talk, next = stop. It sends by itself when you stop talking.');
}
// ---- pocket mode: headset mode that works with the screen locked.
// Chrome refuses to START the mic from a hidden page (NotAllowedError on
// every locked press, 23 Sep), but a mic started while visible can keep
// running. So pocket mode opens it once, on the tap that turns it on, and
// holds it; each press just marks where a recording begins. The cost: the
// headphones stay in call mode (HFP) for as long as it's on, so replies play
// at call quality, and Android's mic indicator stays lit.
let pocketMic = null;
// Which mic pocket mode uses is chosen with #micpick and remembered per phone.
// Results so far (24 Sep 2026, Pixel, Chrome 153):
//   Bluetooth headset -> headphones go into call mode; play/pause never arrives.
//   Speakerphone      -> button works, locked screen works, BUT replies also
//                        play from the phone's loudspeaker.
//   Default           -> same as Bluetooth headset (button dead once open). One
//                        press seemed to work, but it landed in the 0.25s gap
//                        while switching, with no mic open.
//   Headset earpiece  -> untested.
function savedMic() { try { return localStorage.getItem('pocketMic'); } catch (e) { return null; } }
async function pocketOn(wantLabel) {
  if (!headset) { await headsetOn(); if (!headset) return; }
  try {
    const c = audioCtx();
    const devices = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'audioinput');
    dbg('pocket-devices', { devices: devices.map(d => d.label || d.deviceId.slice(0, 8)) });
    wantLabel = wantLabel || savedMic();
    const phoneMic = devices.find(d => wantLabel && d.label === wantLabel)
      || devices.find(d => /speaker|built.?in|phone|bottom|back|front/i.test(d.label) && !/bluetooth|headset/i.test(d.label));
    const pick = $('#micpick');
    pick.innerHTML = '';
    for (const d of devices) {
      const o = document.createElement('option'); o.value = d.label; o.textContent = 'mic: ' + (d.label || '?');
      if (phoneMic && d.label === phoneMic.label) o.selected = true;
      pick.appendChild(o);
    }
    pick.hidden = false;
    const opts = phoneMic
      ? { audio: Object.assign({}, MIC_OPTS.audio, { deviceId: { exact: phoneMic.deviceId } }) }
      : MIC_OPTS;
    const stream = await navigator.mediaDevices.getUserMedia(opts);
    const src = c.createMediaStreamSource(stream);
    const proc = c.createScriptProcessor(4096, 1, 1);
    src.connect(proc); proc.connect(c.destination);   // must be connected to run at all
    for (const t of stream.getAudioTracks())
      for (const ev of ['ended', 'mute', 'unmute']) t.addEventListener(ev, () => dbg('pocket-track-' + ev));
    pocketMic = { stream, src, proc };
    $('#pocket').classList.add('on');
    const label = stream.getAudioTracks()[0] && stream.getAudioTracks()[0].label;
    dbg('pocket-on', { label, wanted: phoneMic ? phoneMic.label : null });
    add('tool', '📌 pocket mode on, mic: ' + (label || 'unknown') + '. Try the play/pause button now, with the screen on.');
  } catch (e) { dbg('pocket-fail', { msg: e.name + ': ' + e.message }); add('err', 'Pocket mode: ' + e.message); }
}
function pocketOff(quiet) {
  if (!pocketMic) return;
  wakeOff(quiet);
  if (rec) { const r = rec; rec = null; r.stop(); talk.classList.remove('rec'); talk.textContent = busy ? 'Interrupt' : 'Talk'; }
  const { stream, src, proc } = pocketMic; pocketMic = null;
  proc.onaudioprocess = null; proc.disconnect(); src.disconnect();
  stream.getTracks().forEach(t => t.stop());
  $('#pocket').classList.remove('on'); $('#micpick').hidden = true; dbg('pocket-off');
  if (!quiet) add('tool', '📌 pocket mode off');
}
$('#pocket').onclick = () => pocketMic ? pocketOff() : pocketOn();
$('#micpick').onchange = e => {
  const label = e.target.value;
  try { localStorage.setItem('pocketMic', label); } catch (err) {}
  dbg('pocket-switch', { to: label });
  const hadWake = !!wake;
  pocketOff(true);
  pocketOn(label).then(() => { if (hadWake && pocketMic) wakeOn(); });
};

// ---- wake word: "Hey Jarvis" does what a play/pause press does.
// Built 24 Sep 2026; tested on the PC with synthetic speech, NOT yet on the
// phone. It listens on pocket mode's held mic (so it inherits pocket mode's
// costs: call-quality replies on the headphones' mic, or the loudspeaker
// leak on Speakerphone). Detection runs on the PC (openWakeWord, see
// wake_word_worker.py), so sound is streamed there, but only while it's
// above the room's noise floor, with 1.5 s of pre-roll so the start of the
// phrase isn't lost. Quiet costs no data. Paused while a recording is
// running, so your actual message isn't also sent to the detector.
const WAKE_PREROLL_MS = 1500, WAKE_HANG_MS = 1200, WAKE_SEND_MS = 500, WAKE_BACKLOG = 4;
let wake = null, wakeStarting = false;
async function wakeOn() {
  // A second tap while the PC loads the model (~2s, nothing visible yet)
  // started a second listener on 24 Sep that could never be turned off, and
  // it swallowed the next "Hey Jarvis". One start at a time.
  if (wake || wakeStarting) return;
  wakeStarting = true;
  $('#wake').classList.add('on');
  try { await wakeStart(); } finally { wakeStarting = false; if (!wake) $('#wake').classList.remove('on'); }
}
async function wakeStart() {
  if (!pocketMic) { await pocketOn(); if (!pocketMic) return; }
  const c = audioCtx(), proc = c.createScriptProcessor(4096, 1, 1);
  const ratio = c.sampleRate / 16000;
  const w = { proc, pre: [], preMs: 0, out: [], outMs: 0, active: false, quietMs: 0, floor: null,
              acc: 0, accN: 0, pos: 0, chain: Promise.resolve(), inflight: 0, bytes: 0, until: 0, needReset: true,
              beat: { ms: 0, calls: 0, sent: 0, maxRms: 0, t0: Date.now() } };
  // A status line every ~10s of audio, sent from inside the audio callback
  // rather than a timer: if the callbacks stop (a hidden page throttled),
  // the beats stop too, and the gap in the journal is the answer.
  function beat(ms, rms) {
    const b = w.beat; b.ms += ms; b.calls++; b.maxRms = Math.max(b.maxRms, rms);
    if (b.ms < 10000) return;
    dbg('wake-beat', { audioS: +(b.ms / 1000).toFixed(1), wallS: +((Date.now() - b.t0) / 1000).toFixed(1),
      calls: b.calls, sent: b.sent, maxRms: +b.maxRms.toFixed(4), floor: w.floor && +w.floor.toFixed(4),
      ctx: c.state, loop: keepAlive ? (keepAlive.paused ? 'paused' : 'playing') : 'none',
      inflight: w.inflight, rec: !!rec, busy, playing: sources.length, pip: !!document.pictureInPictureElement });
    w.beat = { ms: 0, calls: 0, sent: 0, maxRms: 0, t0: Date.now() };
  }
  function resample(x) {                        // streaming average-and-decimate to 16 kHz
    const out = [];
    for (let i = 0; i < x.length; i++) {
      w.acc += x[i]; w.accN++; w.pos++;
      if (w.pos >= ratio) {
        const v = Math.max(-1, Math.min(1, w.acc / w.accN));
        out.push(v < 0 ? v * 0x8000 : v * 0x7fff);
        w.pos -= ratio; w.acc = 0; w.accN = 0;
      }
    }
    return Int16Array.from(out);
  }
  function flush() {
    if (!w.out.length) return;
    const n = w.out.reduce((a, b) => a + b.length, 0), pcm = new Int16Array(n);
    let o = 0; for (const b of w.out) { pcm.set(b, o); o += b.length; }
    w.out = []; w.outMs = 0;
    // A slow network must not build a backlog: drop, and restart the model's
    // context on the next chunk rather than feed it a gap.
    if (w.inflight >= WAKE_BACKLOG) { w.needReset = true; dbg('wake-drop'); return; }
    const reset = w.needReset; w.needReset = false; w.inflight++; w.beat.sent++;
    w.chain = w.chain.then(() => fetch('/voice/api/wake', { method: 'POST', body: pcm.buffer,
        headers: { 'X-Voice-Agent': '1', 'Content-Type': 'audio/l16', 'X-Wake-Reset': reset ? '1' : '0' } }))
      .then(r => r.json()).then(j => { w.bytes += pcm.byteLength; if (j.hit && wake === w) heard(j.score); })
      .catch(e => dbg('wake-fail', { msg: String(e.message || e) }))
      .finally(() => { w.inflight--; });
  }
  function heard(score) {
    w.until = Date.now() + 2000; w.active = false; w.pre = []; w.preMs = 0; w.out = []; w.outMs = 0; w.needReset = true;
    dbg('wake', { score, busy, pending: !!pending });
    add('tool', '👂 hey Jarvis (' + score + ')');
    if (!rec) talkAction();
  }
  proc.onaudioprocess = e => {
    const x0 = e.inputBuffer.getChannelData(0);
    let s0 = 0; for (let i = 0; i < x0.length; i += 8) s0 += x0[i] * x0[i];
    beat(x0.length / c.sampleRate * 1000, Math.sqrt(s0 / (x0.length / 8)));
    if (rec || Date.now() < w.until) {          // your message is being recorded
      if (w.active || w.pre.length) { w.active = false; w.pre = []; w.preMs = 0; w.out = []; w.outMs = 0; w.needReset = true; }
      return;
    }
    const x = e.inputBuffer.getChannelData(0), ms = x.length / c.sampleRate * 1000;
    let sum = 0; for (let i = 0; i < x.length; i++) sum += x[i] * x[i];
    const rms = Math.sqrt(sum / x.length);
    if (w.floor === null) w.floor = rms;
    const loud = rms > Math.max(0.01, w.floor * 3);
    if (!loud) w.floor = w.floor * 0.95 + rms * 0.05;
    const chunk = resample(x);
    if (!w.active) {
      w.pre.push(chunk); w.preMs += ms;
      while (w.preMs - ms > WAKE_PREROLL_MS) { const d = w.pre.shift(); w.preMs -= d.length / 16; }
      if (!loud) return;
      w.active = true; w.quietMs = 0; w.needReset = true;
      w.out = w.pre; w.outMs = w.preMs; w.pre = []; w.preMs = 0;
    } else {
      w.out.push(chunk); w.outMs += ms;
      w.quietMs = loud ? 0 : w.quietMs + ms;
      if (w.quietMs >= WAKE_HANG_MS) { w.active = false; flush(); return; }
    }
    if (w.outMs >= WAKE_SEND_MS) flush();
  };
  // Start the PC's detector before streaming: loading the model takes ~2.5s,
  // and on the first phone test (24 Sep) the first five chunks were dropped
  // as a backlog while it loaded, so an early "Hey Jarvis" would be lost.
  status('Starting the wake word…');
  try {
    await fetch('/voice/api/wake', { method: 'POST', body: new ArrayBuffer(0),
      headers: { 'X-Voice-Agent': '1', 'Content-Type': 'audio/l16', 'X-Wake-Reset': '1' } });
  } catch (e) { dbg('wake-warm-fail', { msg: String(e.message || e) }); }
  if (!pocketMic) return;                       // turned off while it loaded
  status('Say "hey Jarvis"');
  pocketMic.src.connect(proc); proc.connect(c.destination);
  wake = w;
  $('#wake').classList.add('on');
  dbg('wake-on', { rate: c.sampleRate });
  add('tool', '👂 listening for "hey Jarvis". It works like a press of the headset button.');
}
function wakeOff(quiet) {
  if (!wake) return;
  const w = wake; wake = null;
  w.proc.onaudioprocess = null; w.proc.disconnect();
  $('#wake').classList.remove('on');
  dbg('wake-off', { kb: Math.round(w.bytes / 1024) });
  if (!quiet) add('tool', '👂 wake word off (' + Math.round(w.bytes / 1024) + ' KB sent)');
}
// ---- picture-in-picture (experiment, 24 Sep 2026). Android feeds a hidden
// page SILENT audio 10-20s after it leaves the screen (wake-beat maxRms 0),
// so the wake word dies off the main screen. An app in picture-in-picture
// counts as visible to Android, so a floating window may keep the mic live.
// The window is a canvas painted with the status, streamed into a <video>.
let pip = null;
function pipDraw() {
  if (!pip) return;
  const g = pip.g, W = pip.canvas.width, H = pip.canvas.height;
  const t = statusEl.textContent || '';
  if (pending) {                                // a question outranks everything
    g.fillStyle = '#9a6a00'; g.fillRect(0, 0, W, H);
    g.fillStyle = '#fff'; g.textAlign = 'center';
    g.font = '600 30px system-ui'; g.fillText(rec ? '● Answer…' : '❓ Yes or no?', W / 2, 62);
    const q = pendingQuestion.replace(/^I'd like to /i, '').replace(/\. Yes or no\?$/i, '');
    g.font = '20px system-ui'; g.fillText(q.length > 30 ? q.slice(0, 29) + '…' : q, W / 2, 108);
    g.fillStyle = 'rgba(255,255,255,.35)'; g.fillRect((pip.tick++ % 32) * 10, H - 6, 10, 6);
    return;
  }
  const col = rec ? '#c2562f' : busy ? '#6b6f78' : '#1f2229';
  g.fillStyle = col; g.fillRect(0, 0, W, H);
  g.fillStyle = '#fff'; g.textAlign = 'center';
  g.font = '600 30px system-ui'; g.fillText(rec ? '● Listening' : wake ? '👂 Jarvis' : 'Jarvis', W / 2, 62);
  g.font = '22px system-ui'; g.fillText(t.length > 28 ? t.slice(0, 27) + '…' : t, W / 2, 110);
  // A frame is only sent when the canvas changes; the tick keeps it moving.
  g.fillStyle = 'rgba(255,255,255,.35)'; g.fillRect((pip.tick++ % 32) * 10, H - 6, 10, 6);
}
async function pipOn() {
  const v = $('#pipvideo');
  if (!document.pictureInPictureEnabled || !v.requestPictureInPicture) { add('err', 'Picture-in-picture isn\'t available here.'); return; }
  try {
    // Ask for the window first, while the tap still counts as a user gesture.
    if (!pip) {
      const canvas = document.createElement('canvas'); canvas.width = 320; canvas.height = 180;
      pip = { canvas, g: canvas.getContext('2d'), tick: 0, timer: null };
      pipDraw();
      v.srcObject = canvas.captureStream(4);
      pip.timer = setInterval(pipDraw, 1000);
    }
    await v.play();
    await v.requestPictureInPicture();
    $('#pip').classList.add('on');
    dbg('pip-on');
    add('tool', '🖼 floating window on. Go to the home screen and try "hey Jarvis".');
    if (!wake) await wakeOn();
  } catch (e) { dbg('pip-fail', { msg: e.name + ': ' + e.message }); add('err', 'Picture-in-picture: ' + e.message); pipOff(true); }
}
function pipOff(quiet) {
  if (document.pictureInPictureElement) document.exitPictureInPicture().catch(() => {});
  if (pip) { clearInterval(pip.timer); pip = null; }
  const v = $('#pipvideo'); v.pause(); v.srcObject = null;
  $('#pip').classList.remove('on');
  if (!quiet) { dbg('pip-off'); add('tool', '🖼 floating window off'); }
}
$('#pipvideo').addEventListener('leavepictureinpicture', () => { dbg('pip-closed'); pipOff(true); });
$('#pip').onclick = () => pip ? pipOff() : pipOn();

$('#wake').onclick = () => wake ? wakeOff() : (wakeStarting ? dbg('wake-tap-while-starting') : wakeOn());

function headsetOff() {
  pocketOff(true);
  headset = false;
  if (keepAlive) { keepAlive.pause(); URL.revokeObjectURL(keepAlive.src); keepAlive = null; }
  if ('mediaSession' in navigator) {
    for (const a of ['play', 'pause', 'nexttrack', 'previoustrack', 'stop']) { try { navigator.mediaSession.setActionHandler(a, null); } catch (e) {} }
    navigator.mediaSession.metadata = null;
  }
  $('#headset').classList.remove('on'); add('tool', '🎧 headset mode off');
}
$('#headset').onclick = () => headset ? headsetOff() : headsetOn();
$('#stop').onclick = () => { if (rec) { const r = rec; rec = null; r.stop(); talk.classList.remove('rec'); talk.textContent = 'Talk'; } stopAll(); };
$('#typed').onkeydown = e => {
  if (e.key !== 'Enter' || !e.target.value.trim() || busy) return;
  audioCtx(); silence();
  send(JSON.stringify({ text: e.target.value.trim() }), { 'Content-Type': 'application/json' });
  e.target.value = '';
};
$('#new').onclick = async () => {
  if (busy) return;
  const r = await fetch('/voice/api/new', { method: 'POST', headers: { 'X-Voice-Agent': '1' } });
  if (r.ok) { logEl.innerHTML = ''; chatInfo(''); add('tool', 'new conversation'); }
};

// ---- v0.7 (30 Sep 2026): model and effort, past chats, and every session
// by folder. One chat is active at a time; the others can be read, and the
// working folder's can be continued. The history reads need the X-Voice-Agent
// header, as every POST does.
async function api(path, body) {
  const opts = body === undefined ? { headers: { 'X-Voice-Agent': '1' } }
    : { method: 'POST', headers: { 'X-Voice-Agent': '1', 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  const r = await fetch('/voice/api/' + path, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.status);
  return j;
}
function tokens(n) { return n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1000 ? Math.round(n / 1000) + 'k' : String(n); }
function money(x) { return x < 1 ? Math.round(x * 100) + '¢' : '$' + x.toFixed(2); }
function chatInfo(t) { $('#chatinfo').textContent = t || ''; }
function when(t) {
  if (!t) return '';
  if (typeof t === 'number') t = new Date(t * 1000).toISOString();
  return String(t).slice(0, 16).replace('T', ' ');
}
function fillSettings(s) {
  // Short labels, so both fit side by side on a phone; the tooltip names the default.
  for (const [id, name, list, cur, def] of [['#model', 'model', s.models, s.model, s.default_model],
                                             ['#effort', 'effort', s.efforts, s.effort, s.default_effort]]) {
    const sel = $(id); sel.innerHTML = '';
    for (const o of list) {
      const e = document.createElement('option'); e.value = o.id;
      e.textContent = o.id ? (name === 'effort' ? o.label + ' effort' : o.label) : 'Default ' + name;
      e.selected = o.id === cur; sel.appendChild(e);
    }
    sel.title = name[0].toUpperCase() + name.slice(1) + ' for the next message' + (def ? '; default: ' + def : '');
    sel.hidden = false;
  }
  // Approval levels (16 Oct 2026): what's asked about before it runs. Older servers don't send them.
  if (s.approvals) {
    const sel = $('#approval'); sel.innerHTML = '';
    for (const o of s.approvals) {
      const e = document.createElement('option'); e.value = o.id;
      e.textContent = o.id + ': ' + o.label; e.title = o.detail;
      e.selected = String(o.id) === String(s.approval); sel.appendChild(e);
    }
    const cur = s.approvals.find(o => String(o.id) === String(s.approval));
    sel.title = 'Approvals: ' + (cur ? cur.detail : '');
    sel.hidden = false;
  }
}
// A spoken command ("new chat", "use sonnet"): the chat or the settings may
// have changed, so read them back.
async function afterCommand(ev) {
  try {
    const s = await (await fetch('/voice/api/state', { cache: 'no-store' })).json();
    if (s.settings) fillSettings(s.settings);
    if (ev.chat_changed) chatInfo(s.chat && s.chat.context ? tokens(s.chat.context) + ' tokens' : '');
  } catch (e) {}
}
function plural(n, w) { return n + ' ' + w + (n === 1 ? '' : 's'); }
$('#approval').onchange = async e => {
  try {
    const s = await api('settings', { approval: Number(e.target.value) });
    fillSettings(s);
    add('tool', 'from the next message: approvals ' + $('#approval').selectedOptions[0].textContent);
    dbg('settings', { approval: s.approval });
  } catch (err) { add('err', 'Settings: ' + err.message); }
};
for (const id of ['#model', '#effort']) $(id).onchange = async e => {
  try {
    const s = await api('settings', { [id.slice(1)]: e.target.value });
    fillSettings(s);
    add('tool', 'from the next message: ' + $('#model').selectedOptions[0].textContent + ', ' + $('#effort').selectedOptions[0].textContent);
    dbg('settings', { model: s.model, effort: s.effort });
  } catch (err) { add('err', 'Settings: ' + err.message); }
};
const panel = $('#panel'), plist = $('#plist');
function openPanel(title, back) {
  $('#ptitle').textContent = title; plist.innerHTML = '';
  $('#pback').hidden = !back; $('#pback').onclick = back || null; panel.hidden = false;
}
function item(title, sub, onclick, cur) {
  const b = document.createElement('button'); b.className = 'item' + (cur ? ' cur' : ''); b.textContent = title;
  if (sub) { const sm = document.createElement('small'); sm.textContent = sub; b.appendChild(sm); }
  b.onclick = onclick; plist.appendChild(b); return b;
}
$('#pclose').onclick = () => { panel.hidden = true; };
async function showChats() {
  let j; try { j = await api('chats'); } catch (e) { add('err', 'Chats: ' + e.message); return; }
  openPanel('Chats');
  item('＋ New chat', '', () => { panel.hidden = true; $('#new').onclick(); });
  item('🗂 Every session, by folder', 'read any of them; continue the ones in the working folder', showProjects);
  const cur = j.chats.find(c => c.current);
  if (cur) {
    // Claude Code's /compact: every message re-reads the whole chat, so a summary makes each one cheaper.
    const b = item('🗜 Compact this chat', (cur.context ? tokens(cur.context) + ' tokens, ' : '') + 're-read on every message', async () => {
      if (!b.dataset.sure) { b.dataset.sure = '1'; b.firstChild.textContent = '🗜 Tap again to compact (summarise it)'; return; }
      panel.hidden = true; status('Compacting…');
      try { const r = await api('chats/compact', {}); add('tool', r.compacted ? 'compacted' + (r.before ? ': was ' + tokens(r.before) + ' tokens' : '') : 'not compacted: ' + r.result); chatInfo('compacted'); }
      catch (e) { add('err', 'Compact: ' + e.message); }
      status('Tap to talk');
    });
  }
  for (const c of j.chats) item((c.current ? '● ' : '') + c.title,
    [when(c.last), plural(c.turns, 'message'), c.context ? tokens(c.context) + ' tokens' : ''].filter(Boolean).join(' · '),
    () => openChat(c.id), c.current);
}
async function openChat(id) {
  if (busy) { add('err', 'Still working: stop it first'); return; }
  try {
    const j = await api('chats/open', { id });
    panel.hidden = true; logEl.innerHTML = '';
    add('tool', 'continuing “' + j.title + '”');
    for (const m of j.messages) add(m.who === 'claude' ? 'claude' : m.who === 'you' ? 'you' : 'tool', m.text);
    chatInfo(j.context ? tokens(j.context) + ' tokens' : '');
    dbg('chat-open');
  } catch (e) { add('err', 'Open: ' + e.message); }
}
async function showProjects() {
  let j; try { j = await api('projects'); } catch (e) { add('err', 'Sessions: ' + e.message); return; }
  openPanel('Sessions by folder', showChats);
  for (const p of j.projects) item(p.label, plural(p.sessions, 'session') + (p.resumable ? ' · can continue' : ' · read-only'),
    () => showSessions(p));
}
async function showSessions(p) {
  let j; try { j = await api('sessions?project=' + encodeURIComponent(p.project)); } catch (e) { add('err', e.message); return; }
  openPanel(p.label, showProjects);
  for (const x of j.sessions) item((x.current ? '● ' : '') + x.title,
    [when(x.last), plural(x.prompts, 'prompt'), x.context ? tokens(x.context) + ' tokens' : ''].filter(Boolean).join(' · '),
    () => showTranscript(p, x), x.current);
}
async function showTranscript(p, x) {
  let j;
  try { j = await api('transcript?project=' + encodeURIComponent(p.project) + '&id=' + encodeURIComponent(x.id)); }
  catch (e) { add('err', e.message); return; }
  openPanel(x.title, () => showSessions(p));
  if (j.resumable && !x.current) item('▶ Continue this chat', '', () => openChat(x.id));
  for (const m of j.messages) {
    const d = document.createElement('div'); d.className = 'tr';
    d.textContent = (m.who === 'you' ? 'You: ' : m.who === 'claude' ? 'Claude: ' : '· ') + m.text;
    plist.appendChild(d);
  }
  if (!j.messages.length) plist.append('(nothing said in this session)');
}
$('#chats').onclick = showChats;

fetch('/voice/api/state', { cache: 'no-store' }).then(r => r.json()).then(s => {
  stt = s.stt;
  $('#stt').textContent = stt === 'whisper' ? 'whisper · on PC' : 'phone STT (Google)';
  $('#wake').hidden = !(s.wake && stt === 'whisper');
  $('#pip').hidden = $('#wake').hidden || !document.pictureInPictureEnabled;
  if (s.settings) fillSettings(s.settings);
  $('#chats').hidden = !(s.features || []).includes('chats');
  if (s.chat && s.chat.context) chatInfo(tokens(s.chat.context) + ' tokens');
  if (s.session) add('tool', 'continuing the last conversation — New to start fresh');
}).catch(e => add('err', 'Server unreachable: ' + e.message));
</script>
</body>
</html>
"""


def main():
    port = 8767
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    for need in (CLAUDE, PIPER):
        if not os.access(need, os.X_OK):
            print("missing: %s" % need, file=sys.stderr)
            return 1
    print("voice agent on http://127.0.0.1:%d  (stt: %s)"
          % (port, "whisper" if whisper_available() else "browser fallback"), flush=True)
    # 127.0.0.1 only. Tailscale proxies to it; it is never itself on the tailnet.
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    _answers.start()          # picks up any answer a shutdown left unfinished
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
