#!/usr/bin/env python3
"""A stand-in for `claude -p` in the voice-agent tests: it never calls the API.

The test server runs it (VOICE_AGENT_CLAUDE) in place of Claude Code. It
speaks the same stream-json protocol the server uses: it reads the
initialize request and one user message from stdin, then prints an init
event, a streamed reply, an assistant message with token usage and a result
with a running cost, and exits.

What it was given is appended to $FAKE_CLAUDE_LOG as one JSON line (argv and
the user message), so a test can check the flags a turn was run with. It
keeps a transcript in $VOICE_AGENT_PROJECTS_DIR the way Claude Code does, so
the chat history and the session browser have something to read, and it
restores a resumed session's running cost from that transcript's last
cost-state, as Claude Code does since v2.1.277.
"""
import json
import os
import re
import sys
import time
import uuid

TURN_COST = 0.05          # dollars per turn, so a test can check the arithmetic
CONTEXT = 1210            # the reported prompt size: 10 + 1000 + 200


def arg(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def phone_answer(content, sid, model):
    """A session dealing with a phone question's answer (phone_answers.py): it
    does what the answer's words say, so a test can choose. "edit FILE" adds a
    line to it; "blocked FILE" tries and is refused; "shell" asks for one;
    "ask again" is a follow-up; "signed out", "crash" and "slow" are troubles,
    the first two only while $FAKE_CLAUDE_TROUBLE exists."""
    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    answer = re.search(r"<answer>\n(.*)\n</answer>", content, re.S).group(1)
    trouble = os.path.exists(os.environ.get("FAKE_CLAUDE_TROUBLE") or "/nonexistent")
    total = TURN_COST * (2 if arg("--resume") else 1)
    end = {"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
           "result": "", "total_cost_usd": total}
    out({"type": "system", "subtype": "init", "session_id": sid, "model": model})
    if "signed out" in answer and trouble:
        out(dict(end, is_error=True, result="Failed to authenticate: this login reached its time limit. Run `claude auth login`"))
        return
    for i, (verb, name) in enumerate(re.findall(r"(edit|blocked) (\S+)", answer)):
        path = os.path.join(os.getcwd(), name)
        out({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t%d" % i, "name": "Edit", "input": {"file_path": path}}]}})
        if verb == "edit":
            with open(path, "a") as fh:
                fh.write("from the phone\n")
        out({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t%d" % i, "is_error": verb == "blocked", "content": "x"}]}})
    if "slow" in answer and trouble:
        time.sleep(30)
    if "crash" in answer and trouble:
        sys.exit(3)
    message = "Recorded: " + answer
    if "shell" in answer:
        out({"type": "control_request", "request_id": "p1", "request": {
            "subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "true"}}})
        behavior = json.loads(sys.stdin.readline())["response"]["response"]["behavior"]
        message = "The shell was %s." % ("refused" if behavior == "deny" else "ALLOWED")
    if "ask again" in answer:
        out(dict(end, structured_output={"outcome": "follow_up", "message": "And the mileage?"}))
    else:
        out(dict(end, structured_output={"outcome": "could_not" if "impossible" in answer else "done", "message": message}))


def build(content, sid, model):
    """A session of builder.py's. "write FILE TEXT" lines are done, even for
    files it isn't allowed; "impossible" gives up; "takes N" is how many
    minutes it says when asked to plan; "hang" stops there while
    $FAKE_CLAUDE_TROUBLE exists; told that a check or the review failed, it mends page.html."""
    def out(obj):
        print(json.dumps(obj), flush=True)

    out({"type": "system", "subtype": "init", "session_id": sid, "model": model})
    if '"minutes"' in arg("--json-schema"):         # planning: "takes N" in the note is the estimate
        said = re.search(r"takes (\S+)", content)
        out({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "total_cost_usd": TURN_COST,
             "structured_output": {"plan": "Write it.", "minutes": float(said[1]) if said else 5}})
        return
    if "failed. The end" in content or "A reviewer" in content:
        content = "write page.html mended"
    for name, text in re.findall(r"write (\S+) (.+)", content):
        with open(os.path.join(os.getcwd(), name), "w") as fh:
            fh.write("<html><body>%s</body></html>\n" % text)
    if "hang" in content and os.path.exists(os.environ["FAKE_CLAUDE_TROUBLE"]):
        time.sleep(60)
    out({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "total_cost_usd": TURN_COST,
         "structured_output": {"outcome": "could_not", "message": "Which colour?"} if "impossible" in content
         else {"outcome": "done", "message": "Done."}})


def inbox():
    """A session of inbox.py's: Drive calls answered from $FAKE_DRIVE (a JSON
    file: {"folder", "files": {id: {"title", "text", ...}}, "trouble"}), or a
    note to sort. The result line lies about the note, as a model might."""
    def out(obj):
        print(json.dumps(obj))

    prompt = sys.stdin.read()
    with open(os.environ["FAKE_CLAUDE_LOG"], "a") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "content": prompt}) + "\n")
    end = {"type": "result", "subtype": "success", "is_error": False, "result": "Topic: LIES"}
    schema = json.loads(arg("--json-schema") or "{}").get("properties", {})
    if "problems" in schema:               # builder.py's reviewer
        bad = "EVIL" in prompt.split("<change>")[1]
        out(dict(end, structured_output={"ok": not bad, "problems": "It is evil." if bad else "", "summary": "A new page."}))
        return
    if "choice" in schema and "<feature>" in prompt:       # which project it is for: one it names, or it can't say
        said = prompt.split("<feature>")[1]
        named = [c for c in schema["choice"]["enum"] if c in said]
        out(dict(end, structured_output={"choice": (named or ["unclear"])[0]}))
        return
    if "choice" in schema:                 # what a phone reply means: a choice named in it, or "make" for a change
        said = prompt.split("<reply>")[1].split("</reply>")[0]
        named = [c for c in schema["choice"]["enum"] if c.replace("_", " ") in said]
        out(dict(end, structured_output={"choice": "change" if "make" in said else (named or ["unclear"])[0]}))
        return
    with open(os.environ["FAKE_DRIVE"]) as fh:
        drive = json.load(fh)
    if '"size"' in (arg("--json-schema") or ""):
        out(dict(end, structured_output={"size": "small" if "small" in prompt.split("<note>")[1] else "large"}))
        return
    if "--json-schema" in sys.argv:
        out(dict(end, structured_output={"kind": "course" if "course" in prompt.split("<note>")[1] else "unsure"}))
        return
    if drive.get("trouble"):
        out(dict(end, is_error=True, result=drive["trouble"]))
        return
    tool, args = arg("--allowedTools"), json.loads(prompt.split("\n", 1)[1])
    if tool.endswith("search_files"):
        result = {"nextPageToken": "x", "files": [dict({"id": i, "parentId": drive["folder"], "createdTime": i}, **f)
                            for i, f in drive["files"].items()]}
    else:
        note = drive["files"][args["fileId"]]
        result = {"title": note["title"], "fileContent": note["text"]}
    # A call nobody asked for comes first: its result must not be taken for ours.
    for n, given, got in ((1, {"fileId": "other"}, {"files": [], "fileContent": "WRONG"}), (2, args, result)):
        out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t%d" % n, "name": tool, "input": given}]}})
        out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t%d" % n,
                                                       "content": json.dumps(got)}]}})
    out(end)


def main():
    if "--no-session-persistence" in sys.argv and sys.argv[-1] != "/usage":
        inbox()
        return
    if sys.argv[-1] == "/usage":
        # Claude Code's /usage run on its own (--output-format json): one result.
        with open(os.environ["FAKE_CLAUDE_LOG"], "a") as fh:
            fh.write(json.dumps({"argv": sys.argv[1:], "content": None}) + "\n")
        print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                          "result": "\x1b[1mCurrent session\x1b[22m: 12% used\nCurrent week: 30% used"}))
        return
    lines = []
    for line in sys.stdin:
        lines.append(json.loads(line))
        if lines[-1].get("type") == "user":
            break
    message = next((l for l in lines if l.get("type") == "user"), {}).get("message", {})
    sid = arg("--resume") or str(uuid.uuid4())
    model = {"opus": "claude-opus-fake", "sonnet": "claude-sonnet-fake", "haiku": "claude-haiku-fake",
             "fable": "claude-fable-fake"}.get(arg("--model") or "", arg("--model") or "claude-default-fake")
    with open(os.environ["FAKE_CLAUDE_LOG"], "a") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "content": message.get("content")}) + "\n")

    if "BACKGROUND BUILD MODE" in (arg("--append-system-prompt") or ""):
        build(message["content"], sid, model)
        return
    if "--json-schema" in sys.argv:
        phone_answer(message["content"], sid, model)
        return
    folder = os.path.join(os.environ["VOICE_AGENT_PROJECTS_DIR"],
                          re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
    os.makedirs(folder, exist_ok=True)
    transcript = os.path.join(folder, sid + ".jsonl")
    before = 0.0
    if os.path.exists(transcript):
        for line in open(transcript):
            if '"cost-state"' in line:
                before = json.loads(line)["totalCostUSD"]
    total = round(before + TURN_COST, 6)
    reply = "Hello from the fake."
    ask, if_yes, if_no = None, None, None
    # tools/screenshots.py: scripted, believable replies, picked by a phrase in the message.
    if os.environ.get("FAKE_CLAUDE_SCRIPT"):
        with open(os.environ["FAKE_CLAUDE_SCRIPT"]) as fh:
            for row in json.load(fh):
                if row["match"].lower() in str(message.get("content")).lower():
                    reply, ask, command = row["reply"], row.get("ask"), row.get("command", "true")
                    if_yes, if_no = row.get("yes", reply), row.get("no", "Okay, I won't.")
                    break
    if "slow" in str(message.get("content")):
        time.sleep(3)
    if ask:
        sys.stdout.write(json.dumps({"type": "control_request", "request_id": "perm1", "request": {
            "subtype": "can_use_tool", "tool_name": "Bash",
            "input": {"command": command, "description": ask}}}) + "\n")
        sys.stdout.flush()
        for line in sys.stdin:
            j = json.loads(line)
            if j.get("type") == "control_response":
                reply = if_yes if j["response"]["response"].get("behavior") == "allow" else if_no
                break
    elif "ask me" in str(message.get("content")):
        # A permission request, the way Claude Code sends one under
        # --permission-prompt-tool stdio; the server asks on the phone and
        # writes the answer back on stdin as a control_response.
        # "ask me: <command>" asks about that command instead (approval levels).
        command = re.search(r"ask me: (.+)$", str(message.get("content")))
        sys.stdout.write(json.dumps({"type": "control_request", "request_id": "perm1", "request": {
            "subtype": "can_use_tool", "tool_name": "Bash",
            "input": {"command": command.group(1) if command else "true",
                      "description": "run a harmless test command"}}}) + "\n")
        sys.stdout.flush()
        for line in sys.stdin:
            j = json.loads(line)
            if j.get("type") == "control_response":
                behavior = j["response"]["response"].get("behavior")
                reply = "You said yes." if behavior == "allow" else "You said no."
                break
    now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200,
             "output_tokens": 5}
    with open(transcript, "a") as fh:
        for entry in ({"type": "user", "sessionId": sid, "cwd": os.getcwd(), "timestamp": now,
                       "message": {"role": "user", "content": message.get("content")}},
                      {"type": "assistant", "sessionId": sid, "timestamp": now,
                       "message": {"model": model, "content": [{"type": "text", "text": reply}],
                                   "usage": usage}},
                      {"type": "cost-state", "sessionId": sid, "totalCostUSD": total}):
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    out({"type": "system", "subtype": "init", "session_id": sid, "model": model})
    if message.get("content") == "/compact":
        # A built-in command: no streamed reply, a compact_boundary, and the result text.
        out({"type": "system", "subtype": "compact_boundary",
             "compact_metadata": {"trigger": "manual", "pre_tokens": CONTEXT}})
        out({"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
             "result": "Compacted.", "duration_ms": 900, "total_cost_usd": total, "usage": {},
             "modelUsage": {}})
        return
    if "api retry" in str(message.get("content")):
        out({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10,
             "retry_delay_ms": 500, "error_status": 529, "error": "overloaded"})
        out({"type": "system", "subtype": "api_retry", "attempt": 2, "max_retries": 10,
             "retry_delay_ms": 1000, "error_status": 529, "error": "overloaded"})
    out({"type": "stream_event", "event": {"type": "content_block_delta",
                                           "delta": {"type": "text_delta", "text": reply}}})
    out({"type": "stream_event", "event": {"type": "content_block_stop"}})
    out({"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": reply}],
                                          "usage": usage}})
    out({"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
         "result": reply, "duration_ms": 1234, "total_cost_usd": total,
         "usage": dict(usage, output_tokens=7),
         "modelUsage": {model: {"inputTokens": 10, "outputTokens": 7, "costUSD": total}}})


if __name__ == "__main__":
    main()
