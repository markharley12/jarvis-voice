#!/usr/bin/env python3
"""Cloud agents, from the command line: see which repos they can work on, ask
for one, and set a repo up. Jarvis runs `repos`, `list` and `start` when you ask by
voice. The work itself is builder.py's, so its service has to be running.

    cloud-agent.py repos                    # your GitHub repos, and which are set up
    cloud-agent.py list                     # what agents are doing
    cloud-agent.py start --repo my-app --title "Dark mode" --text "Follow the phone's setting."
    cloud-agent.py setup my-app             # once for each repo; it says what to do on claude.ai
    cloud-agent.py check my-app             # is it set up right? Starts nothing
"""
import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid

import builder
import cloud
import inbox
import waiting

ROUTINES = "https://claude.ai/code/routines"


def show_repos():
    for r in cloud.repos():
        print("%s%s%s%s" % (r["repo"], "" if r["public"] else " (private)",
                            ": set up as %s" % r["project"] if r["project"] else ": not set up",
                            ". " + " ".join(r["about"].split())[:150] if r["about"] else ""))
    return 0


def show_agents():
    items = [b for b in builder.everything() if b.get("cloud")]
    if not items:
        print("No cloud agents have been asked for.")
    for b in items:
        print("%s: %s. %s%s" % (b["project"], b["title"], waiting.cloud_label(b), " " + b["pr_url"] if b.get("pr_url") else ""))
    return 0


def start(args):
    """Ask for an agent. It starts at once only if the user has just agreed to
    exactly these words aloud (cloud.approve); otherwise the phone asks first."""
    r = {"repo": args.repo, "title": args.title, "text": args.text}
    if not (args.title.strip() and args.text.strip()) or len(args.title) > 200 or len(args.text) > 16000:
        raise cloud.CloudError("it needs a title of at most 200 characters and a text of at most 16,000")
    private = cloud.private_bits(args.title + "\n" + args.text)
    name = cloud.named(args.repo)
    if not name:
        return keep(r)
    said_yes = cloud.approved(r, args.approved)
    if private and not said_yes:
        print("Note: the text has %s in it, and the work is public." % " and ".join(private))
    b = builder.new_agent("v-" + uuid.uuid4().hex[:12], name, args.title, args.text, "cloud-start" if said_yes else "new", spoken=True)
    if not said_yes:
        builder.offer(b)
        print("Nothing has started yet. The phone asks first: answer it there or under Waiting.")
        return 0
    for _ in range(60):
        time.sleep(0.5)
        now = builder.everything_now(b["id"])
        if now["stage"] == "cloud-working":
            print("The agent has started. It writes a plan first, and the phone says when that is ready. %s" % (now.get("session_url") or ""))
            return 0
        if now["stage"] == "stuck" or now.get("waits"):
            print("It hasn't started: %s." % (now.get("problem") if now["stage"] == "stuck" else now["waits"] + ". It will be tried again"))
            return 1
    print("It hasn't started yet. Is the builder running? (systemctl --user status jarvis-builder)")
    return 1


def keep(r):
    """No agent can work there, so the feature waits in the queue."""
    path = inbox.config().get("feature_queue")
    if not path:
        raise cloud.CloudError("%s isn't set up for cloud agents, and there is no feature queue to keep this in" % r["repo"])
    repo = re.sub(r"[^a-z0-9]+", "-", r["repo"].rsplit("/", 1)[-1].lower()).strip("-") or inbox.NO_REPO
    text = "\n".join(("> " + line).rstrip() for line in r["text"].strip().splitlines())
    title = " ".join(r["title"].split())
    inbox.put_entry(path, repo, "### %s\n\nSize: large · Saved %s\n\n%s\n<!-- note v-%s -->\n" % (
        title, time.strftime("%Y-%m-%d"), text, uuid.uuid4().hex[:12]), title)
    print("%s isn't set up for cloud agents, so nothing was started. The feature is in the queue. To set the repo up, "
          "run cloud-agent.py setup on the computer." % r["repo"])
    return 0


# ---------------------------------------------------------------- setting a repo up

STEPS = """\
Setting up cloud agents for {repo}. This makes one cloud task on claude.ai that
does nothing until Jarvis calls it. It takes about five minutes.

1. Open {routines} and make a new task (choose Cloud, or Set up manually, if asked).
2. Name it: Jarvis {name}
3. Paste in the instructions. They are in this file{copied}:
     {prompt}
4. Trigger: API. Add no schedule.
5. Repository: {repo}, and no other.
6. Connectors: remove every one. The agent doesn't need your mail or files.
7. Click Create. Copy the token from the box that opens: it is shown only once.
   Then open the task's Edit dialog and copy the Fire URL from its API trigger.
"""


def folder_repo(folder):
    """me/my-app, from where a folder pushes to."""
    done = subprocess.run(["git", "-C", folder, "config", "remote.origin.url"], capture_output=True, text=True)
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?\s*$", done.stdout)
    if done.returncode or not m or not cloud.REPO.fullmatch(m.group(1)):
        raise cloud.CloudError("%s isn't a git folder that came from GitHub" % folder)
    return m.group(1)


def write_private(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))          # mkstemp makes it readable only by the user
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def setup(name, folder):
    try:
        with open(inbox.BUILDER_FILE) as fh:
            conf = json.load(fh)
    except FileNotFoundError:
        conf = {}
    except ValueError as exc:
        raise cloud.CloudError("%s isn't valid JSON (%s)" % (inbox.BUILDER_FILE, exc))
    p = conf.setdefault("projects", {}).get(name)
    if p is None:
        if not folder:
            raise cloud.CloudError("%s is new here, so say where it is: cloud-agent.py setup %s --folder ~/git/%s" % (name, name, name))
        p = conf["projects"][name] = {"name": name.replace("-", " ").title(), "folder": folder}
    where = os.path.expanduser(p["folder"])
    repo = folder_repo(where)
    r = builder.git(where, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", ok=False)
    p.setdefault("branch", r.stdout.strip().partition("/")[2] or "main")
    try:
        public = not cloud.github("/repos/" + repo).get("private")
    except cloud.CloudError:
        public = False                         # without signing in, GitHub only says a private repo isn't there
    home = os.path.dirname(inbox.BUILDER_FILE)
    prompt = os.path.join(home, "cloud-task-instructions.txt")
    write_private(prompt, cloud.PROMPT + "\n")
    copied = ""
    for tool in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
        try:
            if subprocess.run(tool, input=cloud.PROMPT, text=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                copied = ", and on the clipboard"
                break
        except (OSError, subprocess.TimeoutExpired):
            pass
    print(STEPS.format(repo=repo, routines=ROUTINES, name=p["name"], prompt=prompt, copied=copied))
    url = input("The Fire URL: ").strip()
    token = getpass.getpass("The token (it won't show): ").strip()
    key = os.path.join(home, name + ".token")
    new = dict(p.get("cloud") or {}, repo=repo, fire_url=url, token_file=key, public=public)
    if not re.fullmatch(re.escape(cloud.FIRE_HOST) + r"/v1/claude_code/routines/[A-Za-z0-9_-]+/fire", url):
        raise cloud.CloudError("that isn't a Fire URL, so nothing was saved. It ends in /fire")
    if not token.startswith("sk-ant-"):
        raise cloud.CloudError("that isn't a token, so nothing was saved. It starts with sk-ant-")
    write_private(key, token + "\n")
    p["cloud"] = new
    write_private(inbox.BUILDER_FILE, json.dumps(conf, indent=1, ensure_ascii=False) + "\n")
    print("\nSaved. The key is in %s, readable only by you." % key)
    return check(name)


def check(name):
    """Everything that can be looked at without starting an agent."""
    p = builder.project_of(name)
    c = cloud.settings(p)
    print("ok  the task's address and key are there (only starting an agent shows whether they work)")
    builder.origin_of(p, c)
    print("ok  %s is a copy of %s" % (p["folder"], c["repo"]))
    os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")
    os.environ.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    cloud.pull(c, "nothing")
    print('ok  its pull requests can be read, and merges will be by "%s <%s>"' % cloud.commit_as(c))
    main = builder.git(p["folder"], "ls-remote", "origin", "refs/heads/" + p["branch"]).split()
    if not main:
        raise cloud.CloudError("GitHub has no branch called %s" % p["branch"])
    # Pushing what is already there changes nothing, but needs the same sign-in as a merge.
    have = builder.git(p["folder"], "cat-file", "-e", main[0], ok=False).returncode == 0
    r = have and builder.git(p["folder"], "push", "--dry-run", "origin", "%s:refs/heads/%s" % (main[0], p["branch"]), ok=False)
    if r and r.returncode == 0:
        print('ok  this computer can push there, which "merge it" needs')
    else:
        print('--  couldn\'t confirm that this computer can push there, which "merge it" needs%s' % (
            ": " + r.stderr.strip().split("\n")[-1] if r else ". Run git fetch in the folder and check again"))
    if not builder.git(p["folder"], "config", "user.email", ok=False).stdout.strip().endswith("@users.noreply.github.com"):
        print("--  small features built here are committed with an address that isn't GitHub's no-reply one, and pushing them "
              'would show it. To change that: git -C %s config user.email "%s"' % (p["folder"], cloud.commit_as(c)[1]))
    if not (p.get("checks") and p.get("trial")):
        print("--  no checks or no trial in the settings, so its pull requests are looked at on GitHub, not tried here")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("repos", help="your GitHub repos, and which are set up")
    sub.add_parser("list", help="what agents are doing")
    p = sub.add_parser("start", help="ask for an agent; nothing starts without a yes")
    for name, text in (("--repo", "the project's or repo's name"), ("--title", "the feature, in a few words"),
                       ("--text", "what the agent should know; the work is public")):
        p.add_argument(name, required=True, help=text)
    p.add_argument("--approved", help=argparse.SUPPRESS)       # added by the voice server after a spoken yes
    p = sub.add_parser("setup", help="set a repo up, once")
    p.add_argument("project", help="its name in the queue, such as my-app")
    p.add_argument("--folder", help="where it is on this computer, if it isn't in builder.json yet")
    sub.add_parser("check", help="see whether a repo is set up right").add_argument("project")
    args = parser.parse_args()
    try:
        if args.command == "repos":
            return show_repos()
        if args.command == "list":
            return show_agents()
        if args.command == "start":
            return start(args)
        return setup(args.project, args.folder) if args.command == "setup" else check(args.project)
    except (cloud.CloudError, cloud.NotYet, builder.Stuck, inbox.InboxError) as exc:
        print("cloud-agent: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
