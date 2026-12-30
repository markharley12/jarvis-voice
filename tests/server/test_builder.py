"""Tests for server/builder.py, run by test_voice_agent.py with the rest.

A real builder service works on a small throwaway project, with a fake Claude
and a fake tailscale. The sandbox is the real one, so bwrap has to work here.
"""
import contextlib
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(os.path.dirname(HERE)), "server")

APP = '''
import http.server, json, os, socket, sys
def reach(what):
    try:
        what()
        return True
    except OSError:
        return False
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        body = open("dist/index.html").read()
        if self.path == "/probe":
            body = json.dumps({"home": os.path.exists(HOME), "data": reach(lambda: open("data/mine")),
                               "net": reach(lambda: socket.create_connection(("127.0.0.1", PORT), 2)), "git": os.path.exists(".git")})
        self.send_response(200); self.end_headers(); self.wfile.write(body.encode())
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''
CHECK = '''
import os, socket, sys
assert not os.path.exists(".git") and not os.path.exists("data") and not os.path.exists(HOME), "it can see too much"
assert open("deps/one").read() == "1"
open("deps/one", "w").write("spoilt")
sys.exit("the page is broken" if "BROKEN" in open("page.html").read() else 0)
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Box:
    """A project, a queue, and the builder service working on them."""
    def __init__(self):
        self.state = tempfile.mkdtemp(prefix="voice-test-builder-")
        self.project, self.queue = self.path("app"), self.path("queue.md")
        self.port, self.outside = free_port(), socket.create_server(("127.0.0.1", 0))
        self.trouble = self.path("trouble")
        files = {"app.py": APP.replace("HOME", repr(HERE)).replace("PORT", str(self.outside.getsockname()[1])),
                 "check.py": CHECK.replace("HOME", repr(HERE)),
                 "page.html": "<html><body>old</body></html>\n", "package.json": "{}\n", ".gitignore": "dist/\ndata/\ndeps/\n",
                 "live.sh": "grep -q DIES page.html && exit 1\nmkdir -p dist && cp page.html dist/index.html\n"}
        for folder in ("app/data", "app/deps"):
            os.makedirs(self.path(folder))
        for name, text in dict(files, **{"data/mine": "private", "deps/one": "1"}).items():
            with open(os.path.join(self.project, name), "w") as fh:
                fh.write(text)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "start")
        with open(self.path("tailscale"), "w") as fh:
            fh.write("""#!/bin/sh
cd "%s"
echo "$@" >> tailscale.log
[ "$2" = status ] && cat served.json && exit
[ -e needs-root ] && echo "sending serve config: 401 Unauthorized: must be root to serve a path" && exit 1
exit 0
""" % self.state)
        self.write("served.json", {})
        os.chmod(self.path("tailscale"), 0o755)
        self.write("inbox-conf.json", {"folder": "folder-0123456789", "apps": {}, "feature_queue": self.queue})
        self.write("builder.json", {"projects": {"my-app": {
            "name": "My App", "folder": self.project, "dependencies": ["deps"], "checks": ["python3 check.py"],
            "protected": ["app.py"], "live": ["sh live.sh"],
            "trial": {"build": ["mkdir -p dist && cp page.html dist/index.html"], "serve": "python3 app.py %d" % self.port,
                      "port": self.port, "https_port": 8444, "url": "https://pc.example.ts.net:8444/",
                      "private": ["data"], "page": "dist/index.html"}}}})
        self.env = dict(os.environ, VOICE_AGENT_STATE_DIR=self.state, VOICE_AGENT_CLAUDE=os.path.join(HERE, "fake_claude.py"),
                        JARVIS_INBOX_CONFIG=self.path("inbox-conf.json"), JARVIS_BUILDER_CONFIG=self.path("builder.json"),
                        JARVIS_BUILDS_DIR=self.path("builds"), JARVIS_TAILSCALE=self.path("tailscale"),
                        JARVIS_BUILDER_TICK="0.05", JARVIS_BUILDER_RETRY="1", FAKE_CLAUDE_TROUBLE=self.trouble,
                        FAKE_CLAUDE_LOG=self.path("calls.jsonl"),
                        GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.com")
        # The real store, in this process, on this box's files.
        spec = importlib.util.spec_from_file_location("store_%d" % id(self), os.path.join(SERVER, "phone_questions.py"))
        self.store = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.store)
        self.store.STATE_DIR = self.state
        self.store.QUESTIONS_FILE, self.store.LOCK_FILE = self.path("questions.json"), self.path("questions.lock")
        self.proc = None

    def path(self, *names):
        return os.path.join(self.state, *names)

    def write(self, name, data):
        with open(self.path(name), "w") as fh:
            json.dump(data, fh)

    def git(self, *args):
        return subprocess.run(["git", "-C", self.project, *args], capture_output=True, text=True, check=True).stdout.strip()

    def feature(self, words, nid="note-aaaaaaaa", size="small", title="New page", repo="my-app"):
        old = open(self.queue).read() if os.path.exists(self.queue) else "# Queue\n\n## %s\n" % repo
        with open(self.queue, "w") as fh:
            fh.write(old + "\n### %s\n\nSize: %s · Saved 2026-03-02\n\n%s\n<!-- note %s -->\n" % (
                title, size, "\n".join("> " + w for w in words.split("\n")), nid))

    def start(self):
        self.log = open(self.path("log"), "a")
        self.proc = subprocess.Popen([sys.executable, os.path.join(SERVER, "builder.py"), "serve"], env=self.env, stderr=self.log)

    def stop(self, how=signal.SIGTERM):
        if self.proc:
            self.proc.send_signal(how)
            self.proc.wait(timeout=30)
        self.proc = None

    def until(self, what, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            got = what()
            if got:
                return got
            time.sleep(0.05)
        raise AssertionError("it never happened; builds %s\nquestions %s\n%s" % (
            self.builds(), [(q["status"], q["asking"], q["message"]) for q in self.store.load()], open(self.path("log")).read()[-3000:]))

    def asked(self, words, seconds=30):
        """The open question with these words in it."""
        return self.until(lambda: next((q for q in self.store.load() if q["status"] == "waiting" and words in q["asking"]), None), seconds)

    def reply(self, words, text):
        """Answer it; returns what the phone then shows."""
        q = self.asked(words)
        assert len(q["asking"]) <= 300, q
        self.store.reply(q["id"], q["round"], "r%d" % time.time_ns(), text)
        return self.until(lambda: (lambda n: n["status"] != "working" and (n["message"] or n["asking"]))(self.store.get(q["id"])))

    def builds(self):
        try:
            with open(self.path("builds.json")) as fh:
                return json.load(fh)["builds"]
        except FileNotFoundError:
            return {}

    def calls(self, planning=False):
        """The build sessions' turns that write, or the ones that plan."""
        if not os.path.exists(self.path("calls.jsonl")):
            return []
        with open(self.path("calls.jsonl")) as fh:
            return [c for c in map(json.loads, fh) if "BACKGROUND BUILD MODE" in str(c["argv"])
                    and ('"minutes"' in str(c["argv"])) == planning]

    def page(self, path="/"):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path), timeout=10) as r:
            return r.read().decode()

    def live(self):
        try:
            return open(os.path.join(self.project, "dist", "index.html")).read()
        except FileNotFoundError:
            return ""


@contextlib.contextmanager
def builder(*args, **more):
    box = Box()
    try:
        if args:
            box.feature(*args, **more)
        box.start()
        yield box
    finally:
        box.stop()
        box.outside.close()
        shutil.rmtree(box.state, ignore_errors=True)


def test_builder_from_queue_to_live_and_back():
    """The whole way: a yes, a trial, a change, live, and out again."""
    with builder("write page.html hello") as box:
        head = box.git("rev-parse", "HEAD")
        q = box.asked("Shall I build it?")
        assert q["asking"].startswith('"New page" is queued for My App. It looks small.') and not os.path.exists(box.path("calls.jsonl"))
        assert box.reply("Shall I build it?", "Yes please.").startswith("Building it now")
        ready = box.asked("ready to try")["asking"]
        assert "https://pc.example.ts.net:8444/ A new page. Reply go live, drop it" in ready, ready
        assert "hello" in box.page() and ">Trial</div>" in box.page()
        assert json.loads(box.page("/probe")) == {"home": False, "data": True, "net": False, "git": False}
        assert "serve --bg --https=8444 http://127.0.0.1:%d" % box.port in open(box.path("tailscale.log")).read()
        # Nothing has touched the project, and the session had file tools only.
        assert box.git("rev-parse", "HEAD") == head and box.git("status", "--porcelain") == "" and not box.live()
        assert open(os.path.join(box.project, "deps", "one")).read() == "1"
        argv = box.calls()[0]["argv"]
        assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write" and "Edit(/app.py)" in " ".join(argv), argv

        assert "Working on that" in box.reply("ready to try", "make it\nwrite page.html bigger")
        box.until(lambda: len(box.calls()) == 2 and "ready" == box.builds()["note-aaaaaaaa"]["stage"])
        assert "bigger" in box.page() and "--resume" in box.calls()[1]["argv"]

        assert "live now" in box.reply("ready to try", "Go live!")
        box.asked("is live")
        assert "bigger" in box.live() and "Trial" not in box.live()
        assert box.git("rev-list", "--count", head + "..HEAD") == "1" and box.git("status", "--porcelain") == ""
        assert "New page" not in open(box.queue).read() and os.listdir(box.path("builds")) == []
        assert "--https=8444 off" in open(box.path("tailscale.log")).read()

        assert "out now" in box.reply("is live", "undo it")
        box.asked("is out again")
        assert "old" in box.live() and box.git("diff", head, "HEAD") == "" and "New page" in open(box.queue).read()
        assert box.reply("is out again", "leave it") == "OK. It stays in the queue."


def test_builder_asks_only_about_small_ones_in_its_projects():
    with builder("write page.html x", size="large") as box:
        box.feature("words", "note-bbbbbbbb", title="Elsewhere", repo="other")
        with open(box.queue, "a") as fh:
            fh.write("\n## other\n\n### Theirs\n\nSize: small\n\n> x\n<!-- note note-cccccccc -->\n")
        box.asked("Elsewhere")                                 # under my-app, whatever it is called
        time.sleep(1)
        assert [q["asking"].split('"')[1] for q in box.store.load()] == ["Elsewhere"]
        assert "Marked as large" in box.reply("Elsewhere", "that's a large one")
        assert "### Elsewhere\n\nSize: large" in open(box.queue).read()
        # Corrected to small by the user: now it is asked about. Taken out of the queue: withdrawn.
        text = open(box.queue).read()
        with open(box.queue, "w") as fh:
            fh.write(text.replace("### New page\n\nSize: large", "### New page\n\nSize: small"))
        q = box.asked("New page")
        with open(box.queue, "w") as fh:
            fh.write("# Queue\n")
        box.until(lambda: box.store.get(q["id"])["status"] == "cancelled")


def test_waiting_view():
    """The app's Waiting screen: every feature with where it has got to, and the notes."""
    def view(box):
        done = subprocess.run([sys.executable, "-c", "import json, waiting; print(json.dumps(waiting.view()))"], cwd=SERVER,
                              env=box.env, capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def note(kind, status, message="", at="2020-01-01T00:00:00+00:00"):
        return {"title": kind + " " + status, "kind": kind, "status": status, "message": message, "updated_at": at, "text": "SECRET"}

    with builder("write page.html hello") as box:
        box.feature("words", "note-bbbbbbbb", title="Big one", size="large")
        box.asked("Shall I build it?")
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        box.write("inbox.json", {"version": 1, "notes": {
            "n1": note("idea", "kept"), "n2": note("course", "failed", "No."), "n3": note("course", "done", "Ready.", fresh),
            "n4": note("course", "done", "Long ago."), "n5": note("feature", "done")}})
        got = view(box)
        assert [(f["title"], f["project"], f["label"], f["link"]) for f in got["features"]] == [
            ("New page", "My App", "Waiting for your yes", None), ("Big one", "My App", "Large, for a Claude project", None)], got
        assert [n["label"] for n in got["notes"]] == ["Didn't work: No.", "Ready.", "Idea, kept in Drive"], got
        assert "SECRET" not in json.dumps(got) and got["trouble"] is None
        box.reply("Shall I build it?", "yes")
        box.asked("ready to try")
        assert view(box)["features"][0]["link"] == "https://pc.example.ts.net:8444/"
        box.reply("ready to try", "go live")
        box.asked("is live")
        assert view(box)["features"][0]["label"].startswith("Live"), view(box)
        with open(box.path("inbox.json"), "w") as fh:
            fh.write("{oops")
        got = view(box)
        assert "isn't valid JSON" in got["trouble"] and got["features"] and got["notes"] == []


def test_builder_progress_and_time_left():
    """Each step is noted while it runs and timed when it ends, and the Waiting screen turns that into words."""
    ask = """
import json, sys, time, builder, waiting
now = time.time()
b = {"id": "b", "project": "my-app", "began": now - 330, "progress": {"step": sys.argv[1], "go": 2, "since": now - float(sys.argv[2])}}
print(json.dumps(waiting.progress(b)))"""

    def words(box, *args):
        done = subprocess.run([sys.executable, "-c", ask, *args], cwd=SERVER, env=box.env, capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    with builder("write page.html hello") as box:
        box.reply("Shall I build it?", "yes")
        box.asked("ready to try")
        times = [json.loads(line) for line in open(box.path("build-times.jsonl"))]
        assert [t["step"] for t in times] == ["planning", "writing", "checking", "reviewing", "trial"], times
        assert all(t["project"] == "my-app" and t["secs"] >= 0 for t in times)
        assert [t["estimate"] for t in times] == [None, 300, None, None, None], times
        planned = box.calls(planning=True)
        assert len(planned) == 1 and planned[0]["argv"][planned[0]["argv"].index("--tools") + 1] == "Read,Glob,Grep", planned
        assert "--resume" in box.calls()[0]["argv"], "it writes in the session that planned"

        def past(**steps):
            with open(box.path("build-times.jsonl"), "w") as fh:
                for name, secs in steps.items():
                    fh.writelines(json.dumps({"project": "my-app", "step": name, "secs": s}) + "\n" for s in secs)
                fh.write(json.dumps({"project": "another", "step": "trial", "secs": 3000}) + "\n{cut sho")
        past()
        step, steps, text = words(box, "checking", "30")
        assert (step, steps) == (3, 5) and "running the project's checks. 5 min so far" in text and "no earlier times" in text, text
        past(writing=[300] * 4, checking=[120] * 4, reviewing=[60] * 4, trial=[60] * 4)
        assert "roughly 2 to 5 min left if nothing needs fixing, so ready by about " in words(box, "checking", "30")[2], words(box, "checking", "30")
        assert "taking longer than expected" in words(box, "checking", "400")[2]
        step, _, text = words(box, "fixing", "30")
        assert step == 2 and "fixing a problem, go 2 of 3" in text, text


def test_estimates():
    """Claude's estimate times how far off the earlier ones were; without those, how long it took before."""
    import estimates
    folder = tempfile.mkdtemp(prefix="voice-test-times-")
    old, estimates.TIMES_FILE = estimates.TIMES_FILE, os.path.join(folder, "times")
    b, other = {"id": "b", "project": "my-app"}, {"id": "c", "project": "other"}
    try:
        assert estimates.expect("writing", None, estimates.past("my-app")) == (*estimates.GUESS["writing"], 0)
        assert estimates.expect("writing", 600, estimates.past("my-app")) == (300, 1200, 0)
        estimates.record(b, "writing", 200)                        # from before there were estimates
        assert estimates.expect("writing", 600, estimates.past("my-app")) == (100, 400, 1)
        for _ in range(4):                                         # it takes a quarter of what it says, in any project
            estimates.record(other, "writing", 150, estimate=600)
        assert estimates.expect("writing", 1600, estimates.past("my-app")) == (320, 500, 4)
        assert estimates.expect("writing", None, estimates.past("my-app"))[2] == 1, "another project's times don't count"
        for secs in (6000, 1):                                     # one of each that went oddly
            estimates.record(other, "writing", secs, estimate=600)
        low, high, n = estimates.expect("writing", 1600, estimates.past("my-app"))
        assert n == 6 and 340 < low < 345 and 465 < high < 470, (low, high)
        assert estimates.left(["writing", "trial"], 9999, "my-app", {"writing": 60})[0] is None
        assert os.stat(estimates.TIMES_FILE).st_mode & 0o77 == 0
    finally:
        estimates.TIMES_FILE = old
        shutil.rmtree(folder)
    for text, mins in (("45", 45), ("40 min", 40), ("1.5 hours", 90), ("1 h 20 min", 80), ("40-60 minutes", 50), ("about 2 to 3 hours", 150),
                       ("0", None), ("", None), ("a while", None), ("99999999", 1440)):
        assert estimates.seconds_in(text) == (mins and mins * 60), text
    for low, high, said in ((30, 50, "roughly 1 min"), (360, 660, "roughly 6 to 11 min"), (1500, 2820, "roughly 25 to 50 min"),
                            (3000, 9000, "roughly 1 to 3 hours")):
        assert estimates.words(low, high) == said, estimates.words(low, high)


def test_builder_without_an_estimate():
    """An estimate that makes no sense stops nothing."""
    with builder("write page.html hello\ntakes nan") as box:
        box.reply("Shall I build it?", "yes")
        box.asked("ready to try")
        assert box.builds()["note-aaaaaaaa"]["estimate"] is None and "hello" in box.page()


def test_builder_trial_address_needs_root():
    """Tailscale may refuse the address. Once the user has set it up, "try again" goes straight to the trial."""
    with builder("write page.html hello") as box:
        open(box.path("needs-root"), "w").close()
        box.reply("Shall I build it?", "yes")
        q = box.asked("didn't work")
        assert "sudo tailscale serve --bg --https=8444 http://127.0.0.1:%d" % box.port in q["asking"], q["asking"]
        turns = len(box.calls())
        box.write("served.json", {"Web": {"pc.example.ts.net:8444": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:%d" % box.port}}}}})
        box.reply("didn't work", "try again")
        box.asked("ready to try")
        assert len(box.calls()) == turns and "hello" in box.page(), box.calls()
        box.reply("ready to try", "go live")
        box.asked("is live")
        assert "off" not in open(box.path("tailscale.log")).read(), "the user's own setting is left alone"


def test_builder_no_and_unclear():
    with builder("write page.html x") as box:
        assert "I didn't follow that" in box.reply("Shall I build it?", "the weather is nice")
        assert "stays in the queue" in box.reply("I didn't follow", "no")
        time.sleep(1)
        assert not box.git("log", "--format=%s", "--grep", "Jarvis") and "New page" in open(box.queue).read()
        assert not any(q["status"] == "waiting" for q in box.store.load())


def test_builder_mends_what_the_checks_and_the_review_find():
    for word, said in (("BROKEN", "the page is broken"), ("EVIL", "It is evil.")):
        with builder("write page.html %s" % word) as box:
            box.reply("Shall I build it?", "yes")
            box.asked("ready to try")
            assert "mended" in box.page() and said in box.calls()[1]["content"], box.calls()


def test_builder_gives_up():
    """Three goes at a check that can't pass; a forbidden file; a question back; nothing changed."""
    cases = {"write page.html x\nwrite app.py x": "still fails its checks after 3 goes",
             "impossible": "Which colour?", "nothing to do": "still fails its checks"}
    for words, why in cases.items():
        with builder(words) as box:
            head = box.git("rev-parse", "HEAD")
            box.reply("Shall I build it?", "yes")
            q = box.asked("didn't work")
            assert why in q["asking"] and "The live app is unchanged." in q["asking"], q
            assert box.git("rev-parse", "HEAD") == head and not box.live()
            if words == "impossible":
                box.reply("didn't work", "try again\nwrite page.html blue")
                # The note still says impossible, and the reply is passed on with it.
                box.until(lambda: len(box.calls()) == 2)
                assert "write page.html blue" in box.calls()[1]["content"]


def test_builder_computer_goes_off():
    """Cut off once, it carries on by itself; cut off twice, it asks. A trial comes back."""
    with builder("write page.html hello\nhang") as box:
        open(box.trouble, "w").close()
        box.reply("Shall I build it?", "yes")
        for n in (1, 2):
            box.until(lambda: len(box.calls()) == n)
            box.until(lambda: box.builds()["note-aaaaaaaa"]["starts"] == n)
            box.stop(signal.SIGKILL)
            box.start()
        q = box.asked("cut off 2 times")
        assert len(box.calls()) == 2 and "Try again, or leave it?" in q["asking"]
        os.remove(box.trouble)
        box.reply("cut off 2 times", "try again")
        box.asked("ready to try")
        assert "cut off" in box.calls()[2]["content"]
        box.stop(signal.SIGKILL)
        time.sleep(0.5)
        box.start()
        box.until(lambda: subprocess.run(["curl", "-sf", "http://127.0.0.1:%d/" % box.port], capture_output=True).stdout)
        assert "hello" in box.page()
        assert box.reply("ready to try", "drop it").startswith("OK, dropped")
        box.until(lambda: os.listdir(box.path("builds")) == [])


def test_builder_forgets_a_question_it_lost_track_of():
    """The computer went off just after asking, before the build knew of the question:
    "drop it" to that one was answered "OK." and nothing was dropped (28 Dec 2026)."""
    box = Box()
    try:
        lost = box.store.add('"New page" is ready to try.', "x", handler="builder")
        other = box.store.add("Did the roofer come?", "x")
        box.feature("write page.html x")
        box.start()
        box.asked("Shall I build it?")
        assert [box.store.get(q["id"])["status"] for q in (lost, other)] == ["cancelled", "waiting"]
    finally:
        box.stop()
        box.outside.close()
        shutil.rmtree(box.state, ignore_errors=True)


def test_builder_commits_as_the_project_does():
    """The copy lost the project's own git address, so commits meant for public GitHub had this computer's (28 Dec 2026)."""
    box = Box()
    try:
        for k in [k for k in box.env if k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))]:
            del box.env[k]
        box.env["GIT_CONFIG_GLOBAL"] = box.path("gitconfig")
        with open(box.path("gitconfig"), "w") as fh:
            fh.write("[user]\n\tname = Sam\n\temail = sam.private@example.com\n")
        box.feature("write page.html x")
        box.start()
        box.reply("Shall I build it?", "yes")
        box.reply("ready to try", "go live")
        box.reply("is live", "undo it")
        box.asked("is out again")
        assert set(box.git("log", "--format=%an %ae %cn %ce").split("\n")) == {"Test test@example.com Test test@example.com"}
        assert box.git("rev-list", "--count", "HEAD") == "3"
    finally:
        box.stop()
        box.outside.close()
        shutil.rmtree(box.state, ignore_errors=True)


def test_builder_undo_that_cant_work():
    """Once a later change builds on it, "undo it" can only clash: the offer goes, and a reply that beat it changes nothing (28 Dec 2026)."""
    def later(box, name, text):
        with open(os.path.join(box.project, name), "w") as fh:
            fh.write(text)
        box.git("add", "-A")
        box.git("commit", "-q", "-m", "later")
        return box.git("rev-parse", "HEAD")

    for in_time in (True, False):
        with builder("write page.html mine") as box:
            box.reply("Shall I build it?", "yes")
            box.reply("ready to try", "go live")
            q = box.asked("is live")
            later(box, "notes.txt", "elsewhere")
            time.sleep(1.5)
            assert box.store.get(q["id"])["status"] == "waiting", "an unrelated change is no reason"
            if in_time:
                box.stop()                     # so that the reply gets there first
            head = later(box, "page.html", "<html><body>mine, and more</body></html>\n")
            if in_time:
                box.store.reply(q["id"], 1, "r", "undo it")
                box.start()
                box.until(lambda: box.store.get(q["id"])["status"] == "done")
                assert "I can't: a later change builds on it. It stays live" in box.store.get(q["id"])["message"]
            else:
                box.until(lambda: box.store.get(q["id"])["status"] == "cancelled")
            box.until(lambda: box.builds()["note-aaaaaaaa"].get("no_undo"))
            assert box.git("rev-parse", "HEAD") == head and box.git("status", "--porcelain") == ""
            label = subprocess.run([sys.executable, "-c", "import waiting; print(waiting.view()['features'][0]['label'])"], cwd=SERVER,
                                   env=box.env, capture_output=True, text=True, check=True).stdout
            assert "can't be undone" in label, label


def test_builder_going_live_goes_wrong():
    """Its commands fail: the old version is put back. Unsaved changes in the folder: it waits."""
    with builder("write page.html DIES") as box:
        head = box.git("rev-parse", "HEAD")
        box.reply("Shall I build it?", "yes")
        with open(os.path.join(box.project, "check.py"), "a") as fh:
            fh.write("# mine\n")
        box.asked("ready to try")
        box.reply("ready to try", "go live")
        q = box.asked("Not live yet: its folder has unsaved changes.")
        assert q["asking"].endswith("Reply go live, drop it, or what to change.") and box.git("rev-parse", "HEAD") == head
        box.git("checkout", "check.py")
        box.reply("Not live yet", "go live")
        assert "I put the old version back" in box.asked("didn't work")["asking"]
        assert "old" in box.live() and box.git("diff", head, "HEAD") == ""


def test_builder_project_changed_meanwhile():
    """A change elsewhere is taken in and checked; one that clashes stops it."""
    for name, text in (("notes.txt", "hi\n"), ("page.html", "<html><body>theirs</body></html>\n")):
        with builder("write page.html mine") as box:
            box.reply("Shall I build it?", "yes")
            box.asked("ready to try")
            with open(os.path.join(box.project, name), "w") as fh:
                fh.write(text)
            box.git("add", "-A")
            box.git("commit", "-q", "-m", "theirs")
            box.reply("ready to try", "go live")
            if name == "notes.txt":
                box.asked("is live")
                assert "mine" in box.live() and box.git("log", "--format=%s").split("\n")[:2] == ["New page", "theirs"]
            else:
                assert "the two clash" in box.asked("didn't work")["asking"] and box.git("log", "-1", "--format=%s") == "theirs"


def test_builder_waits_while_the_app_is_busy():
    box = Box()
    try:
        conf = json.load(open(box.path("builder.json")))
        with open(box.path("busy.json"), "w") as fh:
            fh.write('{"busy": true}')
        conf["projects"]["my-app"]["busy"] = "file://" + box.path("busy.json")
        box.write("builder.json", conf)
        box.feature("write page.html x")
        box.start()
        box.reply("Shall I build it?", "yes")
        time.sleep(2)
        assert not box.calls()
        with open(box.path("busy.json"), "w") as fh:
            fh.write('{"busy": false}')
        box.asked("ready to try")
    finally:
        box.stop()
        box.outside.close()
        shutil.rmtree(box.state, ignore_errors=True)
