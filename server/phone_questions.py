#!/usr/bin/env python3
"""Phone questions: Claude asks for a fact later, on the phone.

A Claude session that needs something only the user can say ("did the roofer
come?") saves a question with phone-question.py. The Android app fetches the
schedule, shows each question as a notification at its time, and sends the
typed reply back. The server then starts a Claude session in the working
folder with the question, its context and the answer (see "phone questions" in
voice_agent_server.py), and the outcome goes back to the phone.

This file is the store and its rules; nothing here runs Claude. Everything is
kept in one JSON file in the state folder (QUESTIONS_FILE), never in a repo:
questions, contexts and answers are personal. The format, with an example, is
in the README.

A question's status:
  waiting    the phone should ask it (at ask_at)
  working    an answer has arrived and a session is dealing with it, or will
  done       dealt with
  failed     given up on; the answer is still in the file (phone-question.py retry)
  cancelled  withdrawn before it was answered
Each answer is a "round". A follow-up question goes back to waiting with the
next round number, so a late reply can never land on the wrong question.
"""
import contextlib
import datetime
import fcntl
import json
import os
import re
import time
import uuid

STATE_DIR = os.environ.get("VOICE_AGENT_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "voice-agent")
QUESTIONS_FILE = os.path.join(STATE_DIR, "questions.json")
LOCK_FILE = os.path.join(STATE_DIR, "questions.lock")

KEEP_DAYS = 30                 # finished questions are deleted after this
FINISHED = ("done", "failed", "cancelled")
MAX_QUESTION = 300             # it has to fit in a notification
MAX_CONTEXT = 8000
MAX_ANSWER = 4000
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class QuestionError(Exception):
    """Something the caller got wrong. [code] is the HTTP status for it."""
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def iso(t=None):
    """Local time with its UTC offset, to the second."""
    return datetime.datetime.fromtimestamp(time.time() if t is None else t).astimezone().isoformat(timespec="seconds")


def epoch(text):
    return datetime.datetime.fromisoformat(text).timestamp()


def parse_when(text, now=None):
    """"now", or a local date and time such as "2026-03-05 14:00". Returns ISO."""
    now = time.time() if now is None else now
    if text.strip().lower() == "now":
        return iso(now)
    if not re.search(r"\d[T ]\d", text.strip()):
        raise QuestionError('give a date and a time, e.g. "2026-03-05 14:00", or "now"')
    try:
        t = epoch(text.strip())
    except ValueError:
        raise QuestionError('can\'t read the time %r: use "2026-03-05 14:00", or "now"' % text)
    if t < now - 86400:
        raise QuestionError("%s is more than a day in the past" % text)
    return iso(t)


# ---------------------------------------------------------------- the file

def _read():
    try:
        with open(QUESTIONS_FILE) as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"version": 1, "questions": []}
    except ValueError as exc:
        # Never start again over a file that can't be read: answers are in it.
        raise QuestionError("%s isn't valid JSON (%s); fix or move it" % (QUESTIONS_FILE, exc), 500)
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
        raise QuestionError("%s isn't a questions file; fix or move it" % QUESTIONS_FILE, 500)
    return data


def _write(data):
    tmp = QUESTIONS_FILE + ".tmp"
    # Readable by the user alone: these can be about health or money.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())           # a saved answer must survive the PC going off
    os.replace(tmp, QUESTIONS_FILE)


@contextlib.contextmanager
def _locked():
    """One reader-writer at a time, across processes: the command and the server share the file."""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(LOCK_FILE, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _prune(data, now):
    data["questions"] = [q for q in data["questions"] if not (
        q["status"] in FINISHED and epoch(q["updated_at"]) < now - KEEP_DAYS * 86400)]


def load():
    with _locked():
        return _read()["questions"]


def change(qid, fn):
    """Apply fn(question) to one question and save. Returns a copy of it."""
    with _locked():
        data = _read()
        q = _find(data, qid)
        fn(q)
        q["updated_at"] = iso()
        _prune(data, time.time())
        _write(data)
        return json.loads(json.dumps(q))


def _find(data, qid):
    for q in data["questions"]:
        if q["id"] == qid:
            return q
    raise QuestionError("no question %s" % qid, 404)


def get(qid):
    with _locked():
        return _find(_read(), qid)


# ---------------------------------------------------------------- asking

def _text(what, value, most):
    value = (value or "").strip()
    if not value:
        raise QuestionError("the %s is empty" % what)
    if len(value) > most:
        raise QuestionError("the %s is %d characters; the most is %d" % (what, len(value), most))
    return value


def add(question, context, ask_at="now", session=None, handler=None):
    """[handler] names the program that takes the answer instead of a Claude session."""
    question = _text("question", " ".join((question or "").split()), MAX_QUESTION)
    context = _text("context", context, MAX_CONTEXT)
    if session and not SESSION_ID.fullmatch(session):
        raise QuestionError("%r isn't a session id" % session)
    q = {"id": "q-" + uuid.uuid4().hex[:8], "status": "waiting", "round": 1,
         "asking": question, "ask_at": parse_when(ask_at),
         "question": question, "context": context, "asked_by": session or None,
         "created_at": iso(), "updated_at": iso(), "answer_session": None, "message": None, "rounds": [],
         **({"handler": handler} if handler else {})}
    with _locked():
        data = _read()
        _prune(data, time.time())
        data["questions"].append(q)
        _write(data)
    return q


def edit(qid, question=None, context=None, ask_at=None):
    def fn(q):
        if q["status"] != "waiting":
            raise QuestionError("%s is %s, so it can't be changed" % (qid, q["status"]), 409)
        if question is not None:
            q["asking"] = _text("question", " ".join(question.split()), MAX_QUESTION)
            if q["round"] == 1:
                q["question"] = q["asking"]
        if context is not None:
            q["context"] = _text("context", context, MAX_CONTEXT)
        if ask_at is not None:
            q["ask_at"] = parse_when(ask_at)
    return change(qid, fn)


def cancel(qid):
    def fn(q):
        if q["status"] != "waiting":
            raise QuestionError("%s is %s, so it can't be cancelled" % (qid, q["status"]), 409)
        q["status"] = "cancelled"
    return change(qid, fn)


def retry(qid):
    """Another go at an answer that failed."""
    def fn(q):
        if q["status"] != "failed":
            raise QuestionError("%s is %s, not failed" % (qid, q["status"]), 409)
        q["status"] = "working"
        q["message"] = None
        q["rounds"][-1]["failures"] = 0
    return change(qid, fn)


# ---------------------------------------------------------------- the phone's side

def phone_view():
    """What the phone is told. Never the context: it isn't needed there."""
    return [{"id": q["id"], "round": q["round"], "status": q["status"], "question": q["asking"],
             "ask_at": int(epoch(q["ask_at"]) * 1000), "message": q.get("message")}
            for q in load()]


def reply(qid, round_, reply_id, text, replied_at_ms=None):
    """Save an answer from the phone. Safe to send twice: the phone repeats
    itself until it hears that the answer is saved."""
    text = (text or "").strip()[:MAX_ANSWER]
    if not text:
        raise QuestionError("the answer is empty")
    if not reply_id:
        raise QuestionError("no reply_id")
    now = time.time()
    replied = min(float(replied_at_ms) / 1000, now) if replied_at_ms else now

    def fn(q):
        if any(r["reply_id"] == reply_id for r in q["rounds"]):
            return
        if q["status"] == "cancelled":
            raise QuestionError("that question was withdrawn", 409)
        if q["status"] != "waiting" or q["round"] != round_:
            raise QuestionError("that question has already been answered", 409)
        q["rounds"].append({"round": round_, "reply_id": reply_id, "question": q["asking"], "answer": text,
                            "replied_at": iso(replied), "received_at": iso(now), "failures": 0})
        q["status"] = "working"
        q["message"] = None
    return change(qid, fn)


# ---------------------------------------------------------------- the command

USAGE_NOTE = """\
The question is shown on the user's phone as a notification. Their reply goes
to a NEW Claude session that knows only the question, the context and the
answer, so the context must say what the answer is for and which files to
update. Good: "Roofer due 5 March. Add a row to the table in shed.md and tick
the item in tasks.md." That session can read and edit files in the notes
folder; it can't run commands or use the web, email or a calendar."""


def main(argv=None):
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="phone-question.py", epilog=USAGE_NOTE,
                                 description="Ask the user something on their phone, now or later.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="save a question", epilog=USAGE_NOTE,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--question", required=True, help="what the notification asks (at most %d characters)" % MAX_QUESTION)
    a.add_argument("--context", required=True, help='what the answer is for and which files to update; "-" reads it from stdin')
    a.add_argument("--ask-at", default="now", help='local time, e.g. "2026-03-05 14:00", or "now" (the default)')
    a.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                   help="the asking session's id, kept as a link (default: $CLAUDE_CODE_SESSION_ID)")
    e = sub.add_parser("edit", help="change a question that hasn't been answered")
    e.add_argument("id")
    e.add_argument("--question")
    e.add_argument("--context")
    e.add_argument("--ask-at")
    ls = sub.add_parser("list", help="open questions, soonest first")
    ls.add_argument("--all", action="store_true", help="finished ones too")
    for name, text in (("show", "everything about one question, as JSON"),
                       ("cancel", "withdraw a question that hasn't been answered"),
                       ("retry", "have another go at an answer that failed")):
        sub.add_parser(name, help=text).add_argument("id")
    args = ap.parse_args(argv)

    def when(q):
        return epoch_text(q["ask_at"])

    try:
        if args.cmd == "add":
            context = sys.stdin.read() if args.context == "-" else args.context
            q = add(args.question, context, args.ask_at, args.session)
            print("saved %s: will ask %s\n  %s" % (q["id"], when(q), q["question"]))
            print("The phone learns of it the next time it reaches this PC (about every 15 minutes).")
        elif args.cmd == "edit":
            context = sys.stdin.read() if args.context == "-" else args.context
            q = edit(args.id, args.question, context, args.ask_at)
            print("changed %s: will ask %s\n  %s" % (q["id"], when(q), q["asking"]))
        elif args.cmd == "list":
            rows = [q for q in load() if args.all or q["status"] not in ("done", "cancelled")]
            for q in sorted(rows, key=lambda q: q["ask_at"]):
                print("%s  %-9s  %s  %s" % (q["id"], q["status"], when(q), q["asking"]))
                if q.get("message"):
                    print("            %s" % q["message"])
            if not rows:
                print("no questions")
        elif args.cmd == "show":
            print(json.dumps(get(args.id), indent=1, ensure_ascii=False))
        elif args.cmd == "cancel":
            cancel(args.id)
            print("cancelled %s" % args.id)
        elif args.cmd == "retry":
            retry(args.id)
            print("%s will be tried again within a minute, if the server is running" % args.id)
    except QuestionError as exc:
        print("phone-question: %s" % exc, file=sys.stderr)
        return 1
    return 0


def epoch_text(stamp):
    return time.strftime("%a %d %b %H:%M", time.localtime(epoch(stamp)))
