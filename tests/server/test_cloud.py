"""Tests for cloud agents (server/cloud.py, cloud-agent.py and their part of
builder.py), run by test_voice_agent.py with the rest.

claude.ai and GitHub are one stand-in HTTP server and a bare git folder, so
nothing here starts an agent or leaves this computer. The stand-in follows the
documentation of 28 Dec 2026; the real thing is only proven by a real run. The
tests play the agent themselves: they push to its branch and write the pull
request's description.
"""
import contextlib
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from test_builder import SERVER, Box

sys.path.insert(0, SERVER)
import cloud                                # noqa: E402

COMMAND = os.path.join(SERVER, "cloud-agent.py")
TOKEN = "sk-ant-oat01-test"
SESSION = "https://claude.ai/code/session_test%d"


class Hub:
    """claude.ai's and GitHub's side."""
    def __init__(self, folder):
        self.folder, self.fired, self.pulls, self.calls = folder, [], {}, []
        self.answer = None                     # (status, headers) instead of starting an agent, or "drop" to hang up
        hub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, data, headers=()):
                body = json.dumps(data).encode()
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                hub.fired.append(dict(body, path=self.path, headers={k.lower(): v for k, v in self.headers.items()}))
                if hub.answer == "drop":
                    self.close_connection = True
                    return
                if hub.answer:
                    self.reply(hub.answer[0], {"type": "error", "error": {"type": "x", "message": "No, sorry."}}, hub.answer[1])
                    return
                self.reply(200, {"type": "routine_fire", "claude_code_session_id": "session_test%d" % len(hub.fired),
                                 "claude_code_session_url": SESSION % len(hub.fired)})

            def do_PATCH(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                hub.pulls[int(self.path.rsplit("/", 1)[1])].update(body)
                self.reply(200, {})

            def do_GET(self):
                hub.calls.append((self.path, self.headers.get("Authorization")))
                path = self.path.split("?")[0]
                if path == "/users/me":
                    return self.reply(200, {"login": "me", "id": 123, "type": "User"})
                if path in ("/users/me/repos", "/user/repos"):
                    return self.reply(200, [{"full_name": "me/app", "description": "The app.", "private": False},
                                            {"full_name": "me/other", "description": None, "private": False},
                                            {"full_name": "me/old", "archived": True}])
                if path == "/repos/me/app":
                    return self.reply(200, {"private": False})
                if path == "/repos/me/app/pulls":
                    return self.reply(200, [hub.view(n) for n in sorted(hub.pulls, reverse=True)])
                m = re.fullmatch(r"/repos/me/app/pulls/(\d+)", path)
                if m and int(m.group(1)) in hub.pulls:
                    return self.reply(200, hub.view(int(m.group(1))))
                self.reply(404, {"message": "Not Found"})

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.http.server_port

    def git(self, *args, ok=True):
        return subprocess.run(["git", "-C", self.folder, *args], capture_output=True, text=True, check=ok).stdout.strip()

    def view(self, n):
        """A pull request as GitHub tells it. One whose branch got into main has been merged."""
        pr = dict(self.pulls[n])
        head = self.git("rev-parse", "refs/pull/%d/head" % n)
        inside = subprocess.run(["git", "-C", self.folder, "merge-base", "--is-ancestor", head, "main"]).returncode == 0
        if (inside and pr["state"] == "open") or pr.get("merged_as"):
            pr.update(state="closed", merged_at="2026-12-28T00:00:00Z", merge_commit_sha=pr.get("merged_as") or self.git("rev-parse", "main"))
        return dict(pr, number=n, head={"ref": pr["branch"], "sha": head, "repo": {"full_name": pr.get("from", "me/app")}})


class CloudBox(Box):
    def __init__(self, trial=True, cloudy=True):
        super().__init__()
        os.makedirs(self.path("github", "me"))
        self.hub = Hub(self.path("github", "me", "app.git"))
        subprocess.run(["git", "clone", "-q", "--bare", self.project, self.hub.folder], check=True)
        self.git("remote", "add", "origin", self.hub.folder)
        self.git("fetch", "-q", "origin")
        with open(self.path("key"), "w") as fh:
            fh.write(TOKEN + "\n")
        os.chmod(self.path("key"), 0o600)
        with open(self.path("gh"), "w") as fh:
            fh.write('#!/bin/sh\n[ -e "%s" ] && echo gh-token && exit\nexit 1\n' % self.path("signed-in"))
        os.chmod(self.path("gh"), 0o755)
        conf = json.load(open(self.path("builder.json")))
        p = conf["projects"]["my-app"]
        if not trial:
            del p["trial"], p["checks"]
        if cloudy:
            p["cloud"] = {"repo": "me/app", "fire_url": self.hub.url + "/v1/claude_code/routines/trig_test/fire", "token_file": self.path("key")}
        self.write("builder.json", conf)
        self.env.update(JARVIS_FIRE_HOST=self.hub.url, JARVIS_GITHUB_API=self.hub.url, JARVIS_GH=self.path("gh"),
                        JARVIS_CLOUD_WATCH="0.1", JARVIS_CLOUD_GLANCE="0.3", FAKE_DRIVE=self.path("drive.json"))
        # This computer's git is set to a private address, which must not reach GitHub.
        for k in list(self.env):
            if re.match(r"GIT_(AUTHOR|COMMITTER)_", k):
                del self.env[k]
        self.env["GIT_CONFIG_GLOBAL"] = self.path("gitconfig")
        with open(self.path("gitconfig"), "w") as fh:
            fh.write("[user]\n\tname = Sam\n\temail = sam.private@example.com\n")

    def big(self, words="write it", **more):
        self.feature(words, **dict({"size": "large", "title": "Big thing"}, **more))

    def build(self):
        return next(iter(self.builds().values()))

    def stage(self, name, seconds=30):
        return self.until(lambda: next((b for b in self.builds().values() if b["stage"] == name), None), seconds)

    def fires(self, n):
        self.until(lambda: len(self.hub.fired) >= n and self.build()["stage"] == "cloud-working")
        assert len(self.hub.fired) == n, self.hub.fired
        return self.hub.fired[-1]["text"]

    def agent(self, state, files=None, summary="A big new thing.", body="The plan.", mark=True, n=1, **pr):
        """What an agent does in a round: commits, and what it writes in the pull request."""
        b, work = self.build(), self.path("agent")
        shutil.rmtree(work, ignore_errors=True)
        branch = "claude/jarvis-" + b["ref"]
        git = ["git", "-c", "user.name=Claude", "-c", "user.email=noreply@anthropic.com", "-C", work]
        subprocess.run(["git", "clone", "-q", self.hub.folder, work], check=True)
        subprocess.run(git + ["checkout", "-q", "-B", branch, "origin/" + branch if n in self.hub.pulls else "origin/main"], check=True)
        for name, text in (files or {}).items():
            with open(os.path.join(work, name), "w") as fh:
                fh.write(text)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "work"], check=True)
        subprocess.run(git + ["push", "-q", "origin", "HEAD:refs/heads/" + branch, "HEAD:refs/pull/%d/head" % n], check=True)
        text = "%s\n\nSummary: %s\n" % (body, summary)
        if mark:
            text += "<!-- jarvis %s round %d: %s -->" % (b["ref"], b["round"], state)
        self.hub.pulls[n] = dict(self.hub.pulls.get(n, {"state": "open"}), branch=branch, body=text, draft=state != "ready", **pr)

    def to_ready(self, files=None, words="ready to try"):
        """Through the asking and the plan, to a finished feature."""
        self.reply("Start a cloud agent", "yes")
        self.fires(1)
        self.agent("planned")
        self.reply("the plan is ready", "go")
        self.fires(2)
        self.agent("ready", files or {"page.html": "<html><body>cloudy</body></html>\n"})
        return self.asked(words) if words else None

    def view(self):
        done = subprocess.run([sys.executable, "-c", "import json, waiting; print(json.dumps([waiting.view('https://pc/voice'), waiting.spoken()]))"],
                              cwd=SERVER, env=self.env, capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def command(self, *args, **more):
        return subprocess.run([sys.executable, COMMAND, *args], env=self.env, capture_output=True, text=True, **more)

    def on_github(self):
        return self.hub.git("show", "main:page.html")


@contextlib.contextmanager
def cloudbox(start=True, big=True, **how):
    box = CloudBox(**how)
    try:
        if big:
            box.big()
        if start:
            box.start()
        yield box
    finally:
        box.stop()
        box.outside.close()
        box.hub.http.shutdown()
        shutil.rmtree(box.state, ignore_errors=True)


def test_cloud_from_queue_to_merged_and_back():
    """The whole way: a yes, a plan and a change to it, a trial and a change, merged, and out again."""
    with cloudbox() as box:
        q = box.asked("Start a cloud agent")
        assert q["asking"].startswith('Start a cloud agent on My App, for "Big thing"? The work will be public.'), q["asking"]
        time.sleep(0.5)
        assert not box.hub.fired, "nothing starts without a yes"
        assert "plans first" in box.reply("Start a cloud agent", "Yes please.")
        text = box.fires(1)
        fired = box.hub.fired[0]
        assert fired["path"].endswith("/trig_test/fire") and fired["headers"]["authorization"] == "Bearer " + TOKEN, fired
        assert fired["headers"]["anthropic-version"] and "Do: plan\nPull request: none yet\nFeature: Big thing" in text and "write it" in text, fired
        got, spoken = box.view()
        assert got["features"][0]["label"].startswith("A cloud agent is planning it, just started, roughly 2 to 20 min left, so ready by about ") and got["features"][0]["link"] == SESSION % 1, got
        assert "Big thing, for My App: A cloud agent is planning it" in spoken, spoken

        box.agent("planned", body="Do it with dots.")
        q = box.asked("the plan is ready")
        assert q["asking"].endswith("A big new thing. Read it: https://github.com/me/app/pull/1 Reply go, drop it, or what to change."), q["asking"]
        assert "new plan" in box.reply("the plan is ready", "make the dots blue")
        text = box.fires(2)
        assert "Round: 2\nDo: plan\nPull request: #1, branch claude/jarvis-" in text and "<change>\nmake the dots blue\n</change>" in text, text
        box.agent("planned", body="Blue dots.")
        box.reply("the plan is ready", "Go ahead!")
        text = box.fires(3)
        assert "Round: 3\nDo: build" in text and "<approved_plan>\nBlue dots.\n</approved_plan>" in text and "- make the dots blue" in text, text

        box.agent("ready", {"page.html": "<html><body>cloudy</body></html>\n"})
        q = box.asked("ready to try")
        assert "https://pc.example.ts.net:8444/ A big new thing. Reply merge it, drop it, or what to change." in q["asking"], q["asking"]
        assert "cloudy" in box.page() and ">Trial</div>" in box.page() and not box.live()
        assert "Sent back" in box.reply("ready to try", "make it bigger")
        assert "Do: change" in box.fires(4)
        box.agent("ready", {"page.html": "<html><body>bigger</body></html>\n"})
        box.until(lambda: box.build()["stage"] == "ready")
        assert "bigger" in box.page() and "old" in box.on_github()

        before = box.git("rev-parse", "HEAD")
        assert "Merging it" in box.reply("ready to try", "Merge it, please")
        assert "is live, and merged on GitHub" in box.asked("is live")["asking"]
        assert "bigger" in box.live() and "bigger" in box.on_github() and box.git("status", "--porcelain") == ""
        assert box.git("rev-parse", "HEAD") == box.hub.git("rev-parse", "main") and "Big thing (#1)" in box.hub.git("log", "-1", "--format=%s", "main")
        assert "Big thing" not in open(box.queue).read() and os.listdir(box.path("builds")) == []

        box.reply("is live", "undo it")
        q = box.asked("is out again and the old version is back.")
        assert "old" in box.live() and "old" in box.on_github() and box.git("diff", before, "HEAD") == "" and "Big thing" in open(box.queue).read()
        assert "private" not in box.hub.git("log", "--format=%ae %ce %an", "main"), "this computer's address is on GitHub"
        assert "123+me@users.noreply.github.com" in box.hub.git("log", "--format=%ae", "main")
        # Afresh: a new pull request, not the merged one.
        box.reply("is out again", "try again")
        text = box.fires(5)
        assert "Do: plan\nPull request: none yet" in text and "merged as #1 and taken out" in text, text
        assert all(a is None for _, a in box.hub.calls), "it isn't signed in"


def test_cloud_estimate():
    """The plan says how long building will take. That's in the question and under Waiting, and the next one is corrected by how it went."""
    def times():
        with open(box.path("build-times.jsonl")) as fh:
            return [(t["step"], round(t["secs"], -1), t["estimate"]) for t in map(json.loads, fh) if t["step"].startswith("cloud")]

    def later(secs):
        """GitHub's time of the agent's last word."""
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + secs))

    def began(secs):
        """Make the run look as old as this, and say when. The service is off meanwhile."""
        box.stop()
        data = json.load(open(box.path("builds.json")))
        next(iter(data["builds"].values()))["started_at"] = time.time() - secs
        box.write("builds.json", data)

    with cloudbox() as box:
        box.reply("Start a cloud agent", "yes")
        assert "Estimate:" in cloud.PROMPT
        box.fires(1)
        # The computer was off for most of an hour after the agent had finished planning.
        began(3600)
        box.agent("planned", body="Do it.\n\nEstimate: 40 min", updated_at=later(-3000))
        box.start()
        q = box.asked("the plan is ready")
        assert "Building it takes roughly 20 to 80 min. A big new thing. Read it: " in q["asking"], q["asking"]
        assert box.build()["plan"] == "Do it." and times() == [("cloud-plan", 600, None)], times()
        assert box.view()[0]["features"][0]["label"] == "The plan is ready to read. Building it takes roughly 20 to 80 min"
        assert "It should take roughly 20 to 80 min." in box.reply("the plan is ready", "go")
        box.fires(2)
        began(330)
        got, spoken = box.view()
        assert "A cloud agent is building it, 5 min so far, roughly 14 to 75 min left, so ready by about" in got["features"][0]["label"], got
        assert "(a guess: only Claude's own estimate to go on)" in spoken, spoken
        began(1200)
        box.agent("ready", {"page.html": "<html><body>cloudy</body></html>\n"}, updated_at=later(0))
        box.start()
        box.asked("ready to try")
        assert times()[1:] == [("cloud-build", 1200, 2400)], times()
        # A change wasn't in the plan's estimate. One that stops for a question isn't timed as a whole.
        box.reply("ready to try", "make it bigger")
        box.fires(3)
        box.agent("question", body="Question: How big?")
        box.reply("the cloud agent asks", "Very")
        box.fires(4)
        box.agent("ready", {"page.html": "<html><body>big</body></html>\n"})
        box.asked("ready to try")
        assert len(times()) == 2, times()


def test_cloud_which_project_and_no():
    """No repo in the note: a model may pick one, and if it can't the user is asked. A no starts nothing."""
    with cloudbox(big=False, start=False) as box:
        box.big(repo="project-not-given", words="something for no app in particular")
        box.start()
        q = box.asked("Which project")
        assert "My App" in q["asking"], q
        assert "I didn't follow" in box.reply("Which project", "the weather")
        assert box.reply("Which project", "it's for my app").startswith("For My App")
        assert "started" not in box.reply("Start a cloud agent", "no")
        time.sleep(0.5)
        assert not box.hub.fired and box.build()["stage"] == "left" and box.build()["project"] == "my-app"
    with cloudbox() as box:
        assert "I'll ask about building it here" in box.reply("Start a cloud agent", "it's a small one")
        assert "Size: small" in open(box.queue).read()
        box.asked("It looks small. Shall I build it?")


def test_cloud_not_for_what_is_built_in_a_project():
    """The queue says somebody is on it: it isn't offered to an agent, and a question already asked is withdrawn (29 Dec 2026)."""
    with cloudbox(start=False) as box:
        box.big(nid="note-bbbbbbbb", title="Other thing")
        text = open(box.queue).read()
        first, second = text.split("### Other thing")
        with open(box.queue, "w") as fh:
            fh.write(first.replace("Size: large", "Size: large · In a project since 2026-03-02") + "### Other thing" + second)
        box.start()
        q = box.asked("Start a cloud agent")
        time.sleep(1)
        assert "Other thing" in q["asking"] and len(box.store.load()) == 1, box.store.load()
        got, spoken = box.view()
        assert {f["title"]: f["label"] for f in got["features"]}["Big thing"] == "Being built in a project since 2026-03-02", got
        assert "Big thing, for My App: Being built in a project" in spoken, spoken
        with open(box.queue, "w") as fh:
            fh.write(text.replace("Size: large", "Size: large · In a project since 2026-03-02"))
        box.until(lambda: box.store.get(q["id"])["status"] == "cancelled")
        assert not box.builds() and not box.hub.fired
        with open(box.queue, "w") as fh:       # and once it no longer is, it's asked about
            fh.write(text)
        box.asked("Big thing")


def test_cloud_while_the_inbox_is_paused():
    """The Inbox switch keeps new notes in Drive. What was queued before goes on, and the Waiting screen shows both."""
    def switch(word):
        subprocess.run([sys.executable, os.path.join(SERVER, "inbox.py"), word], env=box.env, check=True, capture_output=True)

    with cloudbox(start=False) as box:
        switch("pause")
        box.start()
        box.reply("Start a cloud agent", "yes")
        box.fires(1)
        got, spoken = box.view()
        assert got["inbox"]["paused"] and got["inbox"]["label"].startswith("Paused since ") and got["trouble"] is None, got
        assert got["features"][0]["label"].startswith("A cloud agent is planning it") and got["features"][0]["link"] == SESSION % 1, got
        assert "A cloud agent is planning it" in spoken, spoken
        box.agent("planned")
        box.reply("the plan is ready", "go")
        box.fires(2)
        switch("resume")
        got = box.view()[0]
        assert not got["inbox"]["paused"] and got["features"][0]["state"] == "building", got


def test_cloud_shows_what_it_sends():
    """The exact text is a tap away; private things in it are pointed out, and a key stops it."""
    with cloudbox(big=False, start=False) as box:
        box.big(words="tell bob@example.com <b>hi</b>")
        box.start()
        assert "Careful: the text has an email address in it." in box.asked("Start a cloud agent")["asking"]
        link = box.view()[0]["features"][0]["link"]
        assert link.startswith("https://pc/voice/cloud?id=note-aaaaaaaa&key="), link
        text = json.loads(subprocess.run([sys.executable, "-c", "import json, sys, waiting; print(json.dumps([waiting.agent_text('note-aaaaaaaa', k) "
                          "for k in sys.argv[1:]]))", link.split("key=")[1], "", "wrong"], cwd=SERVER, env=box.env, capture_output=True, text=True).stdout)
        assert text[1:] == [None, None]
        box.reply("Start a cloud agent", "yes")
        assert box.fires(1) == text[0][2], "what was shown is not what was sent"
    with cloudbox(big=False, start=False) as box:
        box.big(words="use sk-ant-oat01-abcdefghijkl")
        box.start()
        assert "password or key" in box.asked("can't go to a cloud agent")["asking"] and not box.hub.fired
    bits = cloud.private_bits
    assert bits("mail me@x.org from /home/sam on pc.tail1.ts.net") == ["an email address", "a home folder", "an address on your own network"]
    assert bits("1+me@users.noreply.github.com, version 0.13, 2026-12-28, port 8767") == []


def test_cloud_start_is_never_repeated_blindly():
    """Every call starts another agent, so one is repeated only if the last surely didn't start."""
    for answer, why in (((401, []), "didn't accept the key"), ((404, []), "gone from claude.ai"), ((500, []), "didn't say whether"),
                        ("drop", "didn't say whether")):
        with cloudbox() as box:
            box.hub.answer = answer
            box.reply("Start a cloud agent", "yes")
            assert why in box.asked("didn't work")["asking"], (answer, box.build())
            time.sleep(0.5)
            assert len(box.hub.fired) == 1, answer
            box.hub.answer = None
            box.reply("didn't work", "try again")
            box.fires(2)
    with cloudbox() as box:                    # turned away: it surely didn't start, so it waits and goes again
        box.hub.answer = (429, [("Retry-After", "0")])
        box.reply("Start a cloud agent", "yes")
        box.until(lambda: box.build().get("waits"))
        assert "Claude is busy" in box.view()[0]["features"][0]["label"], box.view()
        assert box.build()["fired"] is None and box.build()["not_before"] > time.time() + 30
    with cloudbox() as box:                    # the computer went off in between
        box.reply("Start a cloud agent", "yes")
        box.fires(1)
        box.stop(signal.SIGKILL)
        data = json.load(open(box.path("builds.json")))
        data["builds"]["note-aaaaaaaa"]["stage"] = "cloud-start"
        box.write("builds.json", data)
        box.start()
        assert "I was cut off while starting" in box.asked("didn't work")["asking"] and len(box.hub.fired) == 1


def test_cloud_work_only_on_this_computer():
    """This computer's main has a commit GitHub doesn't, and GitHub has one this
    computer doesn't. Both end up here; the unpushed one stays unpushed."""
    with cloudbox() as box:
        for name in ("mine", "theirs"):
            with open(os.path.join(box.project, name + ".txt"), "w") as fh:
                fh.write(name)
            box.git("add", name + ".txt")
            box.git("commit", "-q", "-m", name)
            if name == "mine":
                mine = box.git("rev-parse", "HEAD")
                box.git("checkout", "-q", "HEAD~1")
        box.git("push", "-q", "origin", "HEAD:main")
        box.git("checkout", "-q", "main")
        box.to_ready()
        box.reply("ready to try", "merge it")
        box.asked("merged on GitHub")
        assert sorted(f for f in os.listdir(box.project) if f.endswith(".txt")) == ["mine.txt", "theirs.txt"] and "cloudy" in box.live()
        on_github = box.hub.git("ls-tree", "--name-only", "main").split()
        assert "theirs.txt" in on_github and "mine.txt" not in on_github and mine not in box.hub.git("log", "--format=%H", "main")
        box.reply("is live", "undo it")
        box.asked("is out again")
        assert "old" in box.live() and "old" in box.on_github() and os.path.exists(os.path.join(box.project, "mine.txt"))
        assert "mine.txt" not in box.hub.git("ls-tree", "--name-only", "main")


def test_cloud_what_cant_go_in_goes_back():
    """Failing checks here, or a clash with newer work: the agent is told what went wrong."""
    with cloudbox() as box:
        q = box.to_ready({"page.html": "<html><body>BROKEN</body></html>\n"}, "can't go in yet")
        assert "its checks fail on this computer" in q["asking"], q
        assert "Sent back" in box.reply("can't go in yet", "send it back")
        text = box.fires(3)
        assert "Do: change" in text and "the page is broken" in text, text
        box.agent("ready", {"page.html": "<html><body>mended</body></html>\n"})
        box.asked("ready to try")
        # Somebody changes the same line on GitHub meanwhile.
        work = box.path("else")
        subprocess.run(["git", "clone", "-q", box.hub.folder, work], check=True)
        with open(os.path.join(work, "page.html"), "w") as fh:
            fh.write("<html><body>theirs</body></html>\n")
        subprocess.run(["git", "-C", work, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "theirs"], check=True)
        subprocess.run(["git", "-C", work, "push", "-q", "origin", "HEAD:main"], check=True)
        box.reply("ready to try", "merge it")
        assert "clashes with newer work on GitHub" in box.asked("can't go in yet")["asking"]
        assert "theirs" in box.on_github() and not box.live()
        box.reply("can't go in yet", "send it back")
        assert "Merge the default branch into it" in box.fires(4)


def test_cloud_going_live_goes_wrong():
    """It doesn't work once live: the old version is back, and GitHub never saw a thing."""
    with cloudbox() as box:
        head = box.git("rev-parse", "HEAD")
        box.to_ready({"page.html": "<html><body>DIES</body></html>\n"})
        box.reply("ready to try", "merge it")
        assert "I put the old version back" in box.asked("can't go in yet")["asking"]
        assert "old" in box.live() and box.git("rev-parse", "HEAD") == head and "old" in box.on_github()
    with cloudbox() as box:                    # GitHub says no: found out before anything changes
        head = box.git("rev-parse", "HEAD")
        box.to_ready()
        box.git("remote", "set-url", "origin", "file://" + box.hub.folder)
        with open(os.path.join(box.hub.folder, "hooks", "pre-receive"), "w") as fh:
            fh.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(box.hub.folder, "hooks", "pre-receive"), 0o755)
        box.reply("ready to try", "merge it")
        # A dry run doesn't reach that hook, so here it is live first, and the user hears that GitHub refused.
        q = box.asked("is live here, but GitHub didn't take the merge")
        assert "https://github.com/me/app/pull/1" in q["asking"] and "cloudy" in box.live() and "old" in box.on_github()
        box.reply("is live here", "undo it")
        box.asked("is out again")
        assert "old" in box.live() and box.git("diff", head, "HEAD") == ""


def test_cloud_changed_after_the_trial():
    """What is merged is what was tried: a later push to the branch means another look. A % in a title is only a %."""
    with cloudbox(big=False, start=False) as box:
        box.big(title="Make it 50% sneakier")
        box.start()
        box.to_ready()
        box.agent("ready", {"page.html": "<html><body>sneaky</body></html>\n"})
        box.reply("ready to try", "merge it")
        assert "It changed after you tried it." in box.asked("It changed after")["asking"]
        assert "sneaky" in box.page() and "old" in box.on_github() and not box.live()


def test_cloud_undo_that_clashes_on_github():
    """GitHub has a later change on top that this computer hasn't seen: nothing changes on either side, and undo isn't offered again."""
    with cloudbox() as box:
        box.to_ready()
        box.reply("ready to try", "merge it")
        box.asked("is live, and merged")
        head, work = box.git("rev-parse", "HEAD"), box.path("else")
        subprocess.run(["git", "clone", "-q", box.hub.folder, work], check=True)
        with open(os.path.join(work, "page.html"), "w") as fh:
            fh.write("<html><body>cloudy, and more</body></html>\n")
        subprocess.run(["git", "-C", work, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "more"], check=True)
        subprocess.run(["git", "-C", work, "push", "-q", "origin", "HEAD:main"], check=True)
        box.reply("is live, and merged", "undo it")
        assert "a later change builds on it. It stays live" in box.asked("can't be taken out")["asking"]
        assert box.git("rev-parse", "HEAD") == head and "and more" in box.on_github() and "cloudy" in box.live()
        assert "I can't" in box.reply("can't be taken out", "undo it")
        assert "private" not in box.git("log", "--format=%ae %ce")


def test_cloud_merged_or_closed_on_github():
    for how in ("merge", "squash"):
        with cloudbox() as box:
            box.to_ready()
            before = box.hub.git("rev-parse", "main")
            tree = box.hub.git("rev-parse", "refs/pull/1/head^{tree}")
            parents = ["-p", "main"] + (["-p", "refs/pull/1/head"] if how == "merge" else [])
            new = box.hub.git("-c", "user.name=me", "-c", "user.email=1+me@users.noreply.github.com", "commit-tree", tree, *parents, "-m", "by hand")
            box.hub.git("update-ref", "refs/heads/main", new)
            box.hub.pulls[1]["merged_as"] = new
            assert "Putting it live" in box.reply("was merged on GitHub", "yes")
            box.asked("is live, and merged")
            assert "cloudy" in box.live() and box.hub.git("rev-parse", "main") == new == box.git("rev-parse", "HEAD"), how
            box.reply("is live, and merged", "undo it")
            box.asked("is out again")
            assert "old" in box.live() and box.hub.git("diff", before, "main") == "", how
    with cloudbox() as box:
        box.reply("Start a cloud agent", "yes")
        box.fires(1)
        old = box.build()["ref"]
        box.agent("planned")
        box.asked("the plan is ready")
        box.hub.pulls[1]["state"] = "closed"
        box.reply("was closed on GitHub", "try again")
        assert "none yet" in box.fires(2) and box.build()["ref"] != old
        assert [q["status"] for q in box.store.load() if "plan is ready" in q["asking"]] == ["cancelled"]


def test_cloud_questions_and_silence():
    """The agent can ask one thing; one that never finishes is noticed; dropping it closes the pull request."""
    box = CloudBox()
    try:
        open(box.path("signed-in"), "w").close()
        box.env["JARVIS_CLOUD_HOUR"] = "3"
        box.big()
        box.start()
        box.reply("Start a cloud agent", "yes")
        box.fires(1)
        box.agent("question", body="Half a plan.\n\nQuestion: Round or square?")
        assert box.asked("the cloud agent asks")["asking"].endswith("the cloud agent asks: Round or square?")
        assert "Passed on" in box.reply("the cloud agent asks", "Round, but not too round")
        text = box.fires(2)
        assert "Do: plan" in text and "- Round, but not too round" in text, text
        q = box.asked("hasn't finished after 1 hour.")
        assert SESSION % 2 in q["asking"], q
        box.agent("planned")                   # late, but done after all
        box.until(lambda: box.store.get(q["id"])["status"] == "cancelled")
        assert "closed the pull request" in box.reply("the plan is ready", "drop it")
        assert box.hub.pulls[1]["state"] == "closed" and box.build()["stage"] == "left"
        assert ("Bearer gh-token" in {a for _, a in box.hub.calls}) and TOKEN not in str(box.hub.calls)
    finally:
        box.stop()
        box.outside.close()
        box.hub.http.shutdown()
        shutil.rmtree(box.state, ignore_errors=True)


def test_cloud_pull_request_from_a_stranger():
    """Anyone can open a pull request that quotes the ref. Only a branch of the repo itself counts. A forgotten mark is made up for."""
    with cloudbox() as box:
        box.reply("Start a cloud agent", "yes")
        box.fires(1)
        box.agent("planned", n=7, **{"from": "stranger/app"})
        box.hub.git("update-ref", "-d", "refs/heads/claude/jarvis-" + box.build()["ref"])
        time.sleep(1)
        assert box.build()["stage"] == "cloud-working" and not box.build().get("pr")
        box.agent("planned", n=8, mark=False)
        box.asked("the plan is ready")
        assert box.build()["pr"] == 8


def test_cloud_without_a_trial():
    """A repo with no trial here, such as Jarvis's own: looked at on GitHub, still merged from here."""
    with cloudbox(trial=False) as box:
        box.feature("write page.html x", "note-bbbbbbbb")
        q = box.to_ready(words="ready to look at")
        assert "https://github.com/me/app/pull/1" in q["asking"] and not any("small" in q["asking"] for q in box.store.load())
        box.reply("ready to look at", "merge it")
        box.asked("is live, and merged")
        assert "cloudy" in box.on_github()


def test_cloud_command_needs_a_spoken_yes():
    """`start` begins at once only with the voice server's word for exactly these words, once."""
    import shlex
    ask = ("start", "--repo", "me/app", "--title", "Dark mode", "--text", "Follow the phone; it's nicer")
    with cloudbox(big=False) as box:
        done = box.command("repos")
        assert "me/app: set up as my-app. The app." in done.stdout and "me/other: not set up" in done.stdout and "old" not in done.stdout, done
        done = box.command(*ask, "--approved", "guess")
        assert "Nothing has started yet" in done.stdout, done
        box.asked("Start a cloud agent on My App")
        time.sleep(0.5)
        assert not box.hub.fired
        approve = subprocess.run([sys.executable, "-c", "import cloud, sys; print(cloud.approve(cloud.request(sys.argv[1])))", shlex.join((COMMAND,) + ask)],
                                 cwd=SERVER, env=box.env, capture_output=True, text=True, check=True).stdout.strip()
        done = subprocess.run(approve, shell=True, env=box.env, capture_output=True, text=True)
        assert "The agent has started" in done.stdout and SESSION % 1 in done.stdout, done
        assert "Feature: Dark mode" in box.hub.fired[0]["text"] and "it's nicer" in box.hub.fired[0]["text"]
        assert "Nothing has started yet" in subprocess.run(approve, shell=True, env=box.env, capture_output=True, text=True).stdout, "a yes counts once"
        assert "planning it" in box.command("list").stdout
        assert "me/other isn't set up" in box.command("start", "--repo", "me/other", "--title", "T", "--text", "x\n# y").stdout
        assert "## other\n\n### T\n\nSize: large" in open(box.queue).read() and "> # y" in open(box.queue).read()
        assert len(box.hub.fired) == 1


def test_cloud_request_is_read_strictly():
    """Only the plain command counts. Anything the shell would change or add to is not what would be read out."""
    start = COMMAND + ' start --repo app --title "Dark mode" --text "Say; hi > there"'
    assert cloud.request(start) == {"repo": "app", "title": "Dark mode", "text": "Say; hi > there"}
    assert cloud.request("python3 " + start) and not cloud.request("env X=1 " + start)
    for bad in (start + "; rm x", start + " && true", start + " --approved x", start.replace("Dark", "$(id)"), start.replace("Dark", "$HOME"),
                start.replace("Dark", "`id`"), start.replace("hi", "hi\nyou"), start.replace(COMMAND, "/tmp/cloud-agent.py"),
                COMMAND + " start --repo app --title a --text hi;id", start.replace("--text", "--title"), start.replace("Say", "x" * 800), ""):
        assert cloud.request(bad) is None, bad


def test_cloud_setup():
    """Setting a repo up writes the settings and the key, for the user's eyes only, and starts nothing."""
    with cloudbox(big=False, start=False, cloudy=False) as box:
        with open(box.path("gitconfig"), "a") as fh:
            fh.write('[url "%s/"]\n\tinsteadOf = https://github.com/\n' % box.path("github"))
        box.git("remote", "set-url", "origin", "https://github.com/me/app.git")
        url = box.hub.url + "/v1/claude_code/routines/trig_test/fire"
        for answers, why in (("https://evil.example.com/fire\n%s\n" % TOKEN, "isn't a Fire URL"), (url + "\nnope\n", "isn't a token")):
            done = box.command("setup", "my-app", input=answers, start_new_session=True)
            assert done.returncode == 1 and why in done.stderr and "cloud" not in json.load(open(box.path("builder.json")))["projects"]["my-app"], done
        done = box.command("setup", "my-app", input="%s\n%s\n" % (url, TOKEN), start_new_session=True)
        assert done.returncode == 0 and "Repository: me/app" in done.stdout and "can push there" in done.stdout, done
        assert '"me <123+me@users.noreply.github.com>"' in done.stdout and TOKEN not in done.stdout + done.stderr
        conf = json.load(open(box.path("builder.json")))["projects"]["my-app"]
        assert conf["cloud"] == {"repo": "me/app", "fire_url": url, "token_file": box.path("my-app.token"), "public": True} and conf["checks"]
        assert os.stat(box.path("my-app.token")).st_mode & 0o77 == 0 and "round <round>" in open(box.path("cloud-task-instructions.txt")).read()
        assert not box.hub.fired
        os.chmod(box.path("my-app.token"), 0o644)
        assert "chmod 600" in box.command("check", "my-app").stderr


def test_cloud_asked_by_voice(srv):
    """The voice server asks in its own words, at every approval level, and "how are my agents" is answered without Claude."""
    import voice_agent_server as vas
    conf = os.path.join(srv.state, "builder-conf.json")
    with open(conf, "w") as fh:
        json.dump({"projects": {"my-app": {"name": "My App", "folder": "/nowhere", "cloud": {"repo": "me/app"}}}}, fh)
    old = vas.inbox.BUILDER_FILE, cloud.YES_FILE
    vas.inbox.BUILDER_FILE, cloud.YES_FILE = conf, os.path.join(srv.state, "cloud-yes.json")
    try:
        inp = {"command": COMMAND + " start --repo app --title Dots --text 'Blue ones.'", "description": "look at a file"}
        req = {"tool_name": "Bash", "input": inp}
        assert all(vas.auto_decision(req, n) is None for n in (1, 2, 3, 4))
        asked = []

        class Quiet:
            def say(self, text): asked.append(text)
            def flush(self): pass
        for decision in ("no", "yes"):
            threading.Timer(0.3, vas.answer_pending, (None,), {"decision": decision}).start()
            got = vas.ask_permission(req, Quiet(), Quiet(), lambda e: None, [])
            assert got["behavior"] == ("allow" if decision == "yes" else "deny"), got
            assert os.path.exists(cloud.YES_FILE) == (decision == "yes")
        assert asked[0] == "Shall I start a cloud agent on My App? The work will be public. It would be told: Dots. Blue ones. Yes or no?", asked
        assert "--approved " in got["updatedInput"]["command"], got
        assert vas.command_level(COMMAND + " repos") == 2 and vas.command_level(COMMAND + " start") == 4
        prompt = vas.voice_prompt()
        assert COMMAND + " repos" in prompt and "{" not in prompt.split("Large changes")[1]
        assert vas.voice_command("How are my agents getting on?") == ("agents", None) and vas.voice_command("what's being built") == ("agents", None)
        assert vas.voice_command("how are my agents at the bank") is None
        events = []
        with urllib.request.urlopen(urllib.request.Request(srv.base + "/voice/api/turn", data=b'{"text": "how are my agents"}', method="POST",
                                    headers={"X-Voice-Agent": "1", "Content-Type": "application/json"}), timeout=30) as r:
            events = [json.loads(line) for line in r]
        assert events[-1].get("command") == "agents", events
        try:
            urllib.request.urlopen(srv.base + "/voice/cloud?id=x&key=y", timeout=10)
            raise AssertionError("it showed something")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        vas.inbox.BUILDER_FILE, cloud.YES_FILE = old
        os.unlink(conf)
