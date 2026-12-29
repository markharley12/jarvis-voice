# Working on jarvis-voice

Hands-free voice for Claude Code, from an Android phone to a Linux computer. The README says what it does and
how it is set up; the docstring at the top of each file says how that part works. Read the one you are changing.

## Tests

```bash
python3 tests/server/test_voice_agent.py --no-audio            # server; needs bwrap. About two minutes
python3 tests/server/test_voice_agent.py --no-audio -k cloud   # only tests with "cloud" in the name
cd android && ./gradlew testDebugUnitTest                      # the app's core; needs JDK 17 and the Android SDK
```

Run them before and after a change. `--no-audio` leaves out the wake word and browser tests, which need piper, the
wake-word venv and Chrome. Say so if your change could affect those: they are run on the owner's computer.
Tests never run a real Claude, claude.ai or GitHub: `fake_claude.py` and `test_cloud.py` stand in for them.

## Rules that must survive any change

- `sudo`, `git push` and recursive `rm` are refused in voice sessions at every approval level. No answer means no.
- A session nobody is watching (phone answers, inbox, builder) gets no shell, web or connectors.
- Only `merge_live` and `undo_merge` in `builder.py` push, only after the user's word, and never forced.
- A cloud agent starts only after a yes to that exact request. A start whose answer was lost is never repeated by itself.
- The server listens on 127.0.0.1 only. POSTs, and GETs that return what was said, need the `X-Voice-Agent` header.
- The phone is never sent a question's context.
- State lives in the state folder, readable only by the user, and never in a repo.

## Style

- The server is Python's standard library only. The app has no AndroidX, and `core/` has no Android code.
- A comment gives the reason, and for a fix the real failure and its date. A test replays that failure.
- Words the user hears or reads are short, plain sentences. A phone question fits in 300 characters.
- New stages and wording belong on the server, so that the app needn't be updated.
- This repo is public. No keys, names, email addresses, home folders, network addresses or notes, in tests either.
