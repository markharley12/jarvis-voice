# jarvis-voice

Talk to [Claude Code](https://claude.com/claude-code) running on your own
computer, hands-free, from your phone. Say **"Hey Jarvis"**, say what you
want, and hear the reply in your headphones. Claude runs on the computer, in a
folder you choose, and asks you out loud, yes or no, before it runs any shell
command.

```text
phone (Android app or web page)                  your computer (the server)
  mic --> noise gate --> "Hey Jarvis"? -------->  wake word (openWakeWord)
  record until you stop talking  -------------->  whisper.cpp -> claude -p
  play the reply  <------------------------------ piper, one sentence at a time
  "yes"/"no" to a question  -------------------->  permission answer
```

<p align="center">
  <img src="docs/screenshots/conversation.png" width="19%" alt="A conversation: a question and its spoken answer">
  <img src="docs/screenshots/question.png" width="19%" alt="Claude asks before running a command, with Yes and No buttons">
  <img src="docs/screenshots/commands.png" width="19%" alt="The voice commands Jarvis handles itself">
  <img src="docs/screenshots/chats.png" width="19%" alt="Chats: carry on an earlier conversation">
  <img src="docs/screenshots/settings.png" width="19%" alt="Settings">
</p>

The phone and the computer talk over a private network (built and used with
[Tailscale](https://tailscale.com)). The server binds `127.0.0.1` only and is
reached through `tailscale serve`, so nothing is exposed to the internet, and
speech-to-text runs on your computer, so your audio never leaves your tailnet.

It's a personal project, built and used daily from late September 2026. Most
code comments say which real failure a piece of code fixes and when it
was found, and nearly every test replays one of those failures.

## What a voice session may do

| Kind of action | What happens |
| -------------- | ------------ |
| Read, search, edit files in the working folder | Just happens |
| Edit files under `.claude/` (or other `VOICE_AGENT_ASK_DIRS`) | Asked out loud, yes or no |
| Any shell command, web fetch or web search | Asked out loud, yes or no. Only a short, clear "yes" approves |
| `sudo`, `git push`, `rm -r` / `rm -rf` | Refused, whatever is said |
| Start a [cloud agent](#large-features-cloud-agents) | Always asked, at every level, with the whole request read out |
| Sub-agents, scheduling, notebooks and similar | Removed from voice sessions |

Every question is spoken using the tool's own description ("check which files
have changed"), so each yes means one thing. If nothing is said within two
minutes, the answer is no.

That table is approval level 2, **Standard**, the default, with one more thing
that just happens: a shell command that only looks at a file (`cat`, `head`,
`tail`, `grep`, `ls`, `wc`, `sed -n 10,20p`, piped or chained together). Three
other levels can be chosen in Settings or by saying "set approvals to three":

| Level | Just happens | Asked out loud |
| ----- | ------------ | -------------- |
| 1. Ask for everything | Nothing | Every file read and edit, shell command, web lookup, and anything the desk settings allow outright |
| 2. Standard | As in the table above, plus a look at a file | Other shell commands, the web |
| 3. Ask before changes | Also read-only shell commands (`git status`, `find`, `journalctl`...) and the web | Anything that changes things |
| 4. Ask nothing | Everything else | A command that hides `sudo`, `git push` or `rm -r` (`bash -c "sudo ..."`) |

`sudo`, `git push` and recursive `rm` are refused at every level, including
forms the deny rules' prefixes miss (`git -C dir push`, `rm -fr`). A command
the read-only check can't follow (substitution, redirects to a file, a
command it doesn't know) is treated as one that changes things. Everything
that ran without a question is in the turn log as `auto-allow`.

## Parts

| Part | Where | Notes |
| ---- | ----- | ----- |
| Server | `server/voice_agent_server.py` | Python 3, standard library only. Serves the API, the web page, and runs `claude -p` per turn |
| Wake word worker | `server/wake_word_worker.py` | [openWakeWord](https://github.com/dscripka/openWakeWord) in its own venv, run by the server |
| Phone questions | `server/phone-question.py`, `phone_questions.py`, `phone_answers.py` | The command, the store, and the sessions that act on answers |
| Builder | `server/builder.py`, `jarvis-builder.service` | Builds small features from the queue, after a yes on the phone |
| Cloud agents | `server/cloud-agent.py`, `cloud.py`, and part of `builder.py` | Hands large features to Claude in the cloud, which opens a pull request |
| Inbox | `server/inbox.py`, `jarvis-inbox.service`, `jarvis-inbox.timer` | Picks up notes saved from Claude chats and hands them to other apps |
| Setup | `server/setup.sh`, `server/voice-agent.service` | Builds whisper.cpp, installs a systemd user service, adds the `/voice` tailnet mount |
| Android app | `android/` | Kotlin, no AndroidX, min Android 10 (API 29) |
| App core logic | `android/app/src/main/java/app/jarvisvoice/core/` | Plain Kotlin, no Android code: tested on the JVM |
| Tests | `tests/server/`, `android/app/src/test/`, `tools/` | See [Tests](#tests) |

**Why an app as well as a web page:** a web page's microphone goes silent
10–20 seconds after the screen locks. Only an app with a microphone
*foreground service* may listen with the phone in a pocket, and that is what
the app is: the web page's wake-word loop, ported to Kotlin. The web page at
`/voice` still works on screen.

## Phone questions

Sometimes Claude needs a fact that only you have, and not until later: did the
roofer come, what did it cost? Any Claude Code session on the computer can
save the question. It shows on your phone as a notification at the right time,
you reply in the notification, and a new Claude session updates your notes and
sends back a one-line confirmation or a follow-up question.

```text
a Claude session --> phone-question.py --> questions.json
                                               |  fetched about every 15 minutes
phone: its own copy, its own alarm --> notification --> your reply, kept on the phone
                                               |  sent when the computer can be reached
computer: claude -p with the question, context and answer --> edits, one commit --> confirmation
```

**The computer can be off** when the question is due and when you reply. The
phone asks from its own copy and keeps your reply, with the time you wrote it,
until the computer says it's saved. The one thing that needs both on is
fetching a new question.

```bash
server/phone-question.py add --ask-at "2026-03-05 14:00" --question "Did the roofer fix the shed? What did it cost?" --context "Roofer due 5 March. Add a row to the table in shed.md and tick the item in tasks.md."
```

`list`, `show`, `edit`, `cancel` and `retry` are the other commands
(`--help`). To have Claude use it by itself, say so in your working folder's
`CLAUDE.md`, for example:

> If you need a fact only I can give, and I can't give it now, save a phone
> question with `~/git/jarvis-voice/server/phone-question.py` (see `--help`)
> and tell me in one line. The session that gets my answer knows only the
> context you write, so say what the answer is for and which files to update.

**What the answering session may do.** Nobody is there to approve anything, so
it gets file tools only, whatever the approval level: read, and edit inside the
working folder except `VOICE_AGENT_ASK_DIRS`. No shell, web, connectors or
sub-agents; anything else is refused and mentioned in the confirmation. The
server then commits the files that session edited, one commit per answer. A
file that already had uncommitted changes is left for you, and you're told.

**If something fails**, your answer is kept in the file: a crash is tried three
times, and if Claude Code needs signing in, the phone says so and the answer
waits. Swiping a question away brings it back once, a day later.

**Privacy.** Nothing goes through a push service. The phone gets the question
and its time, never the context. The lock screen says only "Jarvis has a
question" if the phone is set to hide sensitive notifications; otherwise it
shows the question. Replying needs the phone unlocked. As in any Claude Code
session, the question, context and answer go to Anthropic when it runs.

Questions are kept in `questions.json` in the state folder, never in a repo,
readable only by you. Finished ones are deleted after 30 days. The format:

```json
{"version": 1, "questions": [{
  "id": "q-1a2b3c4d", "status": "waiting", "round": 1,
  "question": "Did the roofer fix the shed? What did it cost?",
  "asking": "Did the roofer fix the shed? What did it cost?",
  "context": "Roofer due 5 March. Add a row to the table in shed.md and tick the item in tasks.md.",
  "ask_at": "2026-03-05T14:00:00+00:00",
  "asked_by": "01234567-89ab-cdef-0123-456789abcdef",
  "created_at": "2026-03-02T19:20:00+00:00", "updated_at": "2026-03-02T19:20:00+00:00",
  "answer_session": null, "message": null,
  "rounds": []
}]}
```

`status` is `waiting`, `working`, `done`, `failed` or `cancelled`. Each reply
adds a round: the question as asked, the answer, when it was written and
received, the files edited and the commit. `asking` is the current question,
which differs from `question` after a follow-up.

## Inbox

A chat with Claude on any device can leave a note for later: ask it to save a
summary as a file in one Google Drive folder. The computer can be off. When it
is next on, Jarvis reads the new notes, decides what each one is, and hands the
ones an app can use to that app.

A note is plain text with a label on each line. Only `Topic` and `Summary` are
expected; a note without a clear `Hint` is sorted by a small model.

```text
Topic: Completing the square
Hint: make a course
Saved: 2026-03-02
Summary: Went through x^2 + 6x + 5 step by step.
Unclear: why the 9 is subtracted again
```

`Hint` is `make a course`, `new feature`, `idea`, `task`, `just a reminder` or
`not sure`. A kind with an app in the settings is handed over. The others are
listed and left where they are.

**A feature to build later** in one of your projects is `Hint: new feature`,
with a `Repo:` line naming the project. With `feature_queue` in the settings, it
is added to that Markdown file, under the project's heading, for you or a later
Claude session to pick up. Jarvis judges it small or large (or takes the note's
`Size:` line), and a [phone question](#phone-questions) tells you and lets you
correct that. Nothing is built unless you set up [the builder](#building-small-features) or
[cloud agents](#large-features-cloud-agents).
A note with a `Replaces:` line, the heading of an entry already there, takes
that entry's place. In a git repo the addition is
committed, unless the file had uncommitted changes. Put the file in your
working folder, so your reply can change it, and somewhere private.

It needs the Google Drive connector in your Claude account, and
`~/.config/jarvis/inbox.json`. The folder's id is the last part of its address:

```json
{"folder": "<the Drive folder's id>",
 "apps": {"course": {"name": "Rabbit Hole", "url": "http://127.0.0.1:8791"}},
 "feature_queue": "~/notes/feature-queue.md"}
```

`server/setup.sh inbox` then installs a timer that runs `server/inbox.py run`
two minutes after the computer starts and every hour. `list`, `as` (correct a
note's kind) and `retry` are the other commands. To check at once, say "check my
inbox" to Jarvis. Drive can take a few minutes to show a new note.

**To pause it**, use the **Inbox** switch at the top of the app's
[Waiting screen](#seeing-whats-waiting), or `server/inbox.py pause` and
`resume`. While it is paused, the hourly check, **Check inbox** and "check my
inbox" all do nothing: new notes stay in Drive, notes already read aren't
handed over, and Jarvis stops asking apps how theirs are getting on. A check
that is already running stops at its next note. The pause holds when the
computer restarts. Switching the inbox back on in the app checks it at once.
Features already in the queue, builds and cloud agents carry on.

**What the reading session may do.** Search and read in Drive, nothing else: no
shell, web or files, and nothing in Drive is changed or deleted. The script,
not a session, writes the feature queue. Notes that
have been dealt with are remembered in `inbox.json` in the state folder,
readable only by you. That file keeps each note's text.

### Building small features

Optional. For the projects you list, `server/builder.py` asks on the phone
whether to build each small feature in the queue. On a yes it plans and builds it, serves
a trial copy on your tailnet and asks again: *go live*, *drop it*, or what to
change. *Undo it* takes a live one out again, until a later change builds on it; then the
offer is withdrawn and **Waiting** says why. It never pushes. Its commits use the
name and address that git has for that project.

**What keeps it in bounds**

- The Claude session edits a copy of the project with file tools only: no shell,
  web or connectors, no files outside the copy, and some files it can't change
  (`package.json`, `.git*`, `.claude/`, and any you list as `protected`).
- The project's checks run in a [bubblewrap](https://github.com/containers/bubblewrap)
  sandbox with no network and no home folder. A second session, with no tools,
  reads the change for anything the request didn't ask for. Either sends it
  back, three times at most.
- The trial runs in the same kind of sandbox, with a copy of the app's data.
- Your project's folder is touched only by *go live* and *undo it*, each one commit.

**Going live means running code nobody has read line by line**, as you, on your
computer. The limits above end there, so list only projects with good checks,
and try each feature first.

The settings are in `~/.config/jarvis/builder.json`; the format, with an example, is
at the top of `builder.py`. `server/setup.sh builder` installs the service, and
`builder.py list` shows how far each feature got. A build stops after an hour.
If the computer goes off, it carries on when it is next on, and asks after the
second time.

### Large features: cloud agents

Optional. A large change can go to a Claude agent in the cloud. It works on its
own branch, opens a pull request with a plan, and builds it once you approve.
You try the result on your computer, and it goes into `main` when you say so.
The agent carries on with your computer off; starting one, trying the result and
merging need it on.

```text
"add a dark mode to my app" --> which repo? --> yes, once --> cloud agent
    --> draft pull request with a plan --> "go", or what to change --> built, checks run
    --> tried on your computer, in the builder's sandbox --> "merge it" --> main, and live --> "undo it"
```

Ask in either of two ways:

- **By voice**: "I'd like a dark mode in my app." Claude looks at your repos,
  asks which one if two could fit, and Jarvis reads the whole request out before
  you say yes or no. In a chat begun before you set this up, say "new chat" first.
- **From a saved note**: a large feature in the queue gets a phone question.
  Tap it under **Waiting** to read the exact text the agent would get. An email
  address, a home folder or an address on your own network in it is pointed out;
  a key stops it.

Add `In a project since 2026-03-02` to an entry's `Size:` line if it's already being
built somewhere else, and Jarvis won't ask about it. A repo that isn't set up keeps its feature in the queue. After that you hear from it
by phone question: the plan, a question the agent can't settle, "ready to try",
or that it has gone quiet. **Waiting** shows how far it is, and a tap opens the
running session, the pull request or the trial. "How are my agents?" reads it out.

**Setting up a repo** takes about five minutes, once each, on the computer:

```bash
server/cloud-agent.py setup my-app --folder ~/git/my-app
```

It says what to do on claude.ai, where you make a [cloud scheduled
task](https://code.claude.com/docs/en/routines) with an API trigger and no
schedule, then asks for the task's address and key and checks what it can without
starting an agent. `--folder` is only for a project not yet in `builder.json`. The
[builder](#building-small-features)'s service has to be running. With `checks` and
`trial` in the project's settings the result is tried on your computer; without
them you look at the pull request on GitHub instead.

**What keeps it in bounds**

- Nothing starts without a yes to that request. Claude can't say it for you: a
  start that wasn't read out and agreed to turns into a phone question.
- The agent gets the repo as it is on GitHub, the feature, and what you said about
  it. It gets nothing else from your computer. Take every connector off the task when
  you make it. **In a public repo, the plan and the work are public from the start.**
- The key can start that one task and nothing else.
- What you tried is what is merged: if the branch moves afterwards, you try it again.
  Your checks run here first, and a second Claude reads the change and tells you its doubts.
- "Merge it" puts it live here first, and pushes to GitHub's `main` only if that
  works. "Undo it" pushes one commit that reverses it. Those are the only two
  pushes, and neither is ever forced. Commits on your computer that you never pushed
  stay unpushed.
- Merge commits use your GitHub no-reply address, not your git settings' one.

**Limits**

- Anthropic calls the way of starting an agent experimental, so it may change. All
  that depends on it is in `fire()` in `cloud.py`.
- A running agent can't be sent a message, so every "go" or change starts a new run
  that carries on from the pull request. If claude.ai's answer to a start is lost, Jarvis
  asks you instead of starting a second one.
- It uses your Claude plan's normal allowance.
- "Merge it" needs git on the computer to be able to push without a password. Jarvis
  can close the pull request of a feature you drop only if [`gh`](https://cli.github.com)
  is signed in. Without `gh`, GitHub also allows only 60 looks an hour, enough for
  two or three agents at once.
- A project's `live` commands can't restart the builder itself.

### Seeing what's waiting

The **Waiting** button on the app's main screen shows how many phone questions
need an answer. Tapping it lists the questions (tap one to answer), each queued
feature and how far it has got, and the notes. A feature that's ready to try
opens its trial with a tap. One being built shows which of its five steps it's
on, how long it has been going, roughly how long is left and
[when it should be ready](#how-long-it-will-take). The list keeps itself up to date
while it's open. **Check inbox** reads the inbox straight away
instead of waiting for the hourly check. The **Inbox** switch at the top
[pauses both](#inbox).

With the computer off, the questions still come from the phone's own copy and
can be answered. The rest is the last list the phone fetched, with its time.
The server's side is `server/waiting.py`, at `GET /voice/api/waiting`.

### How long it will take

Claude estimates each piece of work when it plans it. A build on your computer
starts with a short planning turn that can only read. A cloud agent puts its
estimate in the plan, so you hear it before you say "go". **Waiting** and "how are
my agents?" then say how long is left and by what time it should be ready.

- The estimate is corrected by how long earlier work really took: if Claude usually
  needs half the time it says, the next estimate is halved. The more there is to
  compare with, the narrower the range. With fewer than three it says it's a guess.
- Steps nobody estimates, such as the project's checks, go by how long they took before.
- It assumes nothing needs fixing. What overruns is said to be taking longer than expected.
- Notes handed to another app aren't covered: that app says how far it is.

The times are in `build-times.jsonl` in the state folder. All of it is in
`server/estimates.py`. A repo you set up for cloud agents before this existed needs
the new instructions pasted into its task on claude.ai (`cloud.PROMPT`). Until then
its time left goes by earlier agents alone.

### Handing a note to an app

An app takes notes at `POST <url>/api/note` with `{"id", "text"}`, and says how
one is getting on at `GET <url>/api/note?id=...`. Both answer with
`{"id", "state", "message", "reason", "title", "link"}`.

| `state` | What Jarvis does |
| ------- | ---------------- |
| `building`, `waiting` | Asks again on the next run |
| `done` | Finished. `title` and `link` say what was made |
| `failed` | If `reason` is `error`, sends it again with `"retry": true`, three times in all. Any other reason is final |

The same `id` must never be built twice, so a note can safely be sent again. A
400 or 413 means the note can never be used; if the app can't be reached, the
note waits.

## Setting up the server

Needs Linux with systemd, Python 3.10+,
[Claude Code](https://docs.claude.com/en/docs/claude-code) signed in,
[piper](https://github.com/rhasspy/piper) with a voice, and `cmake` and a C++
compiler for whisper.cpp. Tailscale is optional but strongly recommended.

```bash
VOICE_AGENT_WORKDIR=~/notes VOICE_AGENT_USER=Sam server/setup.sh
```

That builds whisper.cpp (~15 MB of source, a few minutes of CPU), downloads
the `ggml-base.en` model (~148 MB), installs and starts the service, adds the
`/voice` mount if Tailscale is there, and runs a typed test turn. Every step
checks whether it's already done, so re-running it is safe.

For the wake word, make a venv with openWakeWord and download its "Hey Jarvis"
model:

```bash
python3 -m venv ~/.venvs/wakeword
~/.venvs/wakeword/bin/python3 -m pip install --no-deps openwakeword
~/.venvs/wakeword/bin/python3 -m pip install onnxruntime numpy scipy tqdm requests scikit-learn
~/.venvs/wakeword/bin/python3 -c "import openwakeword.utils as u; u.download_models(model_names=['hey_jarvis'])"
```

`--no-deps` matters: openWakeWord 0.6 requires `tflite-runtime` on Linux,
which has no wheel for newer Pythons such as 3.14, so a plain install there
falls back to 0.4, which the worker can't use. Pip's complaint that
`tflite-runtime` is missing is expected; the ONNX models are used instead.

### Configuration

All optional, set in the environment (the service template sets the first two).

| Variable | Default | What it is |
| -------- | ------- | ---------- |
| `VOICE_AGENT_WORKDIR` | the current folder | Where Claude works. Its `CLAUDE.md` applies |
| `VOICE_AGENT_USER` | `the user` | The name Claude calls you by |
| `VOICE_AGENT_ASK_DIRS` | `.claude` | Subfolders of the working folder where edits need a yes |
| `VOICE_AGENT_CLAUDE` | `~/.local/bin/claude` | The Claude Code binary |
| `VOICE_AGENT_PIPER`, `VOICE_AGENT_VOICE` | `~/.local/piper/piper`, `~/.local/piper-voices/en_GB-alan-medium.onnx` | Text-to-speech |
| `VOICE_AGENT_SPEAK_CONF` | `~/.claude/speak.conf` | Optional `VOICE=` and `LENGTH_SCALE=` overrides |
| `VOICE_AGENT_WHISPER_SRC`, `VOICE_AGENT_WHISPER_MODEL` | `~/.local/src/whisper.cpp`, `~/.local/share/whisper/ggml-base.en.bin` | Speech-to-text. A CUDA build in `build-cuda/` is used first if present |
| `VOICE_AGENT_WAKE_PYTHON` | `~/.venvs/wakeword/bin/python3` | The wake-word venv |
| `VOICE_AGENT_STATE_DIR` | `~/.claude/voice-agent` | Chats, settings and the turn log |
| `VOICE_AGENT_ANSWER_COMMIT` | `1` | `0` leaves the edits from phone answers uncommitted |
| `JARVIS_BUILDER_CONFIG` | `~/.config/jarvis/builder.json` | The [builder](#building-small-features) settings |
| `JARVIS_BUILDS_DIR` | `~/.local/share/jarvis/builds` | Where it keeps its copies |
| `JARVIS_GH` | `gh` | GitHub's command, if it's signed in, for [cloud agents](#large-features-cloud-agents) |
| `JARVIS_INBOX_CONFIG` | `~/.config/jarvis/inbox.json` | The [inbox](#inbox) settings |
| `WAKE_THRESHOLD` | `0.5` | openWakeWord score that counts as "Hey Jarvis" |

Without whisper.cpp, the web page falls back to the phone browser's own speech
recognition and says so (Chrome sends that audio to Google).

## The Android app

Needs JDK 17–21 (Gradle here doesn't run on JDK 25) and the Android SDK
(platform 36, build-tools 35).

```bash
cd android
echo "sdk.dir=$HOME/Android/Sdk" > local.properties
./gradlew -Pphone assembleDebug   # -> app/build/outputs/apk/debug/app-debug.apk, arm64 only (~18 MB)
```

1. Install the APK on the phone (allow installing from unknown sources for
   whatever app opens it).
2. In Settings, enter the server URL, e.g. `https://my-pc.my-tailnet.ts.net/voice`.
3. Choose the mic:
   - **Phone mic** (default): replies stay at music quality.
   - **The headset's mic**: Jarvis becomes a self-managed phone call, so the
     headset's (or car's) end-call button hangs it up. Replies sound like a
     phone call, which is a Bluetooth limit, not an app one.
4. **Start.** A notification shows the status, with **Talk** and **Stop**.
   Say "Hey Jarvis", wait for the beep, and talk; it sends when you stop.

For [phone questions](#phone-questions) to arrive on time, open Settings →
Battery use in the app, then set Battery to **Unrestricted** and turn off
**Pause app activity if unused**. Otherwise Android delays the checks, and
after a few months without use stops them.

Beeps: high = listening; lower = sent; buzz = nothing heard or an error; a
long tone = Claude is asking a yes/no question, repeated every 20 s until you
answer. After a reply the mic reopens by itself for a couple of seconds
(auto-listen), so a conversation needs no wake word.

Also in the app: chats (new, rename, carry on an old one), a read-only browser
of every Claude Code session on the computer, a text box, Yes/No buttons,
model and effort, usage and cost, `/compact`, voice commands ("new chat",
"switch to the holiday chat", "use sonnet", "set approvals to three", "voice commands" for the list),
and a floating bubble.

Inside the app:

- `core/Session.kt`: the whole hands-free loop. It listens for the wake word,
  records the message, sends it, plays the reply, answers yes/no questions,
  and interrupts Claude if you say "Hey Jarvis" while it's working.
- `core/WakeGate.kt`: sends only sound above the room's noise floor to the
  wake-word detector, with 1.5 s of pre-roll. Silence costs no data.
- `core/Endpointer.kt` and `core/SileroVad.kt`: when you've stopped talking,
  decided by [Silero VAD](https://github.com/snakers4/silero-vad) on the phone
  (road noise defeated a loudness rule: it cut off 7 of 20 messages in a car).
- `android/JarvisService.kt`: the foreground service that holds the mic. It
  also notices when Android silences the mic, and restarts it.
- `core/QuestionBook.kt` and `android/PhoneQuestions.kt`: phone questions. The
  phone's own copy, and the job, alarm and notifications around it.
- `core/Waiting.kt`: the server's list for the Waiting screen.
- `android/Call.kt`: Jarvis as a Telecom self-managed call.

## Tests

```bash
~/.venvs/wakeword/bin/python3 tests/server/test_voice_agent.py          # server: logic, HTTP, wake word, headless browser
~/.venvs/wakeword/bin/python3 tests/server/test_voice_agent.py --fast   # skip the browser scenarios
python3 tests/server/test_voice_agent.py --no-audio                     # what runs with no piper, wake word or Chrome
```

```bash
cd android && ./gradlew testDebugUnitTest   # app unit tests
```

```bash
tools/integration.sh                         # app core against a real server, in real time
```

```bash
python3 tools/ui_smoke.py                    # the real app on a phone or emulator, driven like a person would
```

```bash
python3 tools/waiting_smoke.py               # the Waiting screen on the emulator, computer on and off
python3 tools/question_smoke.py              # phone questions on the emulator: computer off, phone restarted, computer back
```

```bash
python3 tools/screenshots.py                 # the README's screenshots, from the emulator with a scripted chat
```

GitHub runs the `--no-audio` tests and the app's unit tests on every pull request.

Claude is always faked in tests (`tests/server/fake_claude.py`), so no test
runs a real turn or costs anything. claude.ai and GitHub are faked for cloud
agents too (`tests/server/test_cloud.py`), so no test starts one. Test audio is spoken by piper and cached.
The browser scenarios need Node, Google Chrome and `playwright-core`
(found via `$PLAYWRIGHT_CORE` or a global npm install).

## Known limits

- The wake word runs on the computer, so the phone streams sound above the
  room's noise floor to it while waiting for "Hey Jarvis".
- One chat is active at a time, and only sessions started in the working
  folder can be continued (others are read-only).
- A phone question saved just before the computer goes off reaches the phone
  only when both are next on.
- English only (the whisper model and the yes/no classifier).
- Each turn is a fresh `claude -p --resume`, so a long chat re-reads all of
  its context every message; the app shows how big it has grown and offers
  `/compact`.

## Licence

MIT, see [LICENSE](LICENSE). Bundled and downloaded third-party parts are
listed in [THIRD_PARTY.md](THIRD_PARTY.md).
