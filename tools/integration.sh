#!/usr/bin/env bash
# Run the Android app's tests, including the integration tests against a real
# voice-agent server test instance (spare port, temp state; the live service is
# never touched). Claude never runs: the tests fake its side.
#
#   tools/integration.sh
#
# VOICE_AGENT_SERVER  path to voice_agent_server.py (default: ../server/ in this repo)
# WAKE_PYTHON         python with numpy/scipy for the test audio (default: ~/.venvs/wakeword)
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
server="${VOICE_AGENT_SERVER:-$(dirname "$0")/../server/voice_agent_server.py}"
py="${WAKE_PYTHON:-$HOME/.venvs/wakeword/bin/python3}"
fixtures="${JARVIS_FIXTURES:-$HOME/.cache/jarvis-voice-tests}"

"$py" "$here/tools/make_test_audio.py" "$fixtures" >/dev/null
state="$(mktemp -d)"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
VOICE_AGENT_STATE_DIR="$state" setsid python3 "$server" --port "$port" >"$state/server.log" 2>&1 &
pid=$!
cleanup() { kill -- -"$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true; rm -rf "$state"; }
trap cleanup EXIT
for _ in $(seq 50); do curl -sf "http://127.0.0.1:$port/voice/api/state" >/dev/null && break; sleep 0.1; done

cd "$here/android"
rm -rf app/build/test-results/testDebugUnitTest
JARVIS_SERVER="http://127.0.0.1:$port/voice" JARVIS_FIXTURES="$fixtures" \
  ./gradlew --no-daemon -q testDebugUnitTest --rerun-tasks "$@" || status=$?
python3 - <<'PY'
import glob, xml.etree.ElementTree as ET
total = failed = skipped = 0
for f in sorted(glob.glob('app/build/test-results/testDebugUnitTest/*.xml')):
    r = ET.parse(f).getroot()
    for tc in r.findall('testcase'):
        total += 1
        fl = tc.find('failure'); sk = tc.find('skipped')
        mark = 'FAIL' if fl is not None else 'skip' if sk is not None else 'ok  '
        failed += fl is not None; skipped += sk is not None
        print('  %s  %-60s %5ss' % (mark, tc.get('classname').split('.')[-1] + '.' + tc.get('name'), tc.get('time')))
        if fl is not None: print('        ' + (fl.get('message') or '')[:300])
print('\n%d passed, %d failed, %d skipped' % (total - failed - skipped, failed, skipped))
PY
exit "${status:-0}"
