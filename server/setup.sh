#!/usr/bin/env bash
# One-off setup for the Jarvis server (see the README).
# Idempotent: every step checks whether it is already done, so re-running is safe.
#
#   VOICE_AGENT_WORKDIR=~/notes server/setup.sh   # everything
#   server/setup.sh whisper    # only build whisper.cpp + fetch the model
#   server/setup.sh service    # only install and start the service + the /voice mount
#   server/setup.sh inbox      # only install and start the inbox timer (not part of "everything")
#   server/setup.sh builder    # only install and start the background builder (not part of "everything")
#   server/setup.sh test       # a typed turn against the running service
#
# Downloads, both printed before they start:
#   - whisper.cpp source, github.com/ggml-org/whisper.cpp (shallow clone, ~15MB)
#   - ggml-base.en.bin, huggingface.co/ggerganov/whisper.cpp (~148MB)

set -euo pipefail

SRC="$HOME/.local/src/whisper.cpp"
MODEL_DIR="$HOME/.local/share/whisper"
MODEL="$MODEL_DIR/ggml-base.en.bin"
MODEL_URL="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin"
HERE="$(cd "$(dirname "$0")" && pwd)"
UNIT="$HOME/.config/systemd/user/voice-agent.service"
PORT=8767

step_whisper() {
  if [ ! -d "$SRC/.git" ]; then
    echo "==> cloning whisper.cpp (~15MB) into $SRC"
    mkdir -p "$(dirname "$SRC")"
    git clone --depth 1 https://github.com/ggml-org/whisper.cpp.git "$SRC"
  fi
  if [ ! -x "$SRC/build/bin/whisper-cli" ]; then
    echo "==> building whisper-cli (CPU, a few minutes)"
    cmake -S "$SRC" -B "$SRC/build" -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF >/dev/null
    cmake --build "$SRC/build" -j"$(nproc)" --target whisper-cli
  fi
  if [ ! -s "$MODEL" ]; then
    echo "==> downloading ggml-base.en.bin (~148MB) to $MODEL_DIR"
    mkdir -p "$MODEL_DIR"
    curl -fL --progress-bar -o "$MODEL.part" "$MODEL_URL"
    mv "$MODEL.part" "$MODEL"
  fi
  echo "==> whisper ready: $("$SRC/build/bin/whisper-cli" --help 2>&1 | head -1)"
}

step_service() {
  if [ ! -f "$UNIT" ]; then
    : "${VOICE_AGENT_WORKDIR:?set VOICE_AGENT_WORKDIR to the folder Claude should work in}"
    echo "==> installing $UNIT (working folder: $VOICE_AGENT_WORKDIR)"
    mkdir -p "$(dirname "$UNIT")"
    sed -e "s|@SERVER@|$HERE/voice_agent_server.py|" -e "s|@WORKDIR@|$VOICE_AGENT_WORKDIR|" \
        -e "s|@USER@|${VOICE_AGENT_USER:-the user}|" -e "s|@PORT@|$PORT|" \
        "$HERE/voice-agent.service" > "$UNIT"
  fi
  systemctl --user daemon-reload
  systemctl --user enable voice-agent.service
  # restart, not start: picks up a whisper install that happened after it came up
  systemctl --user restart voice-agent.service
  sleep 1
  systemctl --user --no-pager status voice-agent.service | head -5
  if command -v tailscale >/dev/null; then
    tailscale serve --bg --set-path=/voice "http://127.0.0.1:$PORT" || true
    echo "==> open on the phone: https://$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')/voice"
  else
    echo "==> no tailscale: the server is on http://127.0.0.1:$PORT/voice only"
  fi
}

step_inbox() {
  local units="$HOME/.config/systemd/user" conf="${JARVIS_INBOX_CONFIG:-$HOME/.config/jarvis/inbox.json}"
  [ -f "$conf" ] || { echo "write $conf first: see Inbox in the README" >&2; exit 1; }
  mkdir -p "$units"
  sed -e "s|@INBOX@|$HERE/inbox.py|" "$HERE/jarvis-inbox.service" > "$units/jarvis-inbox.service"
  cp "$HERE/jarvis-inbox.timer" "$units/jarvis-inbox.timer"
  systemctl --user daemon-reload
  systemctl --user enable --now jarvis-inbox.timer
  systemctl --user --no-pager list-timers jarvis-inbox.timer
}

step_builder() {
  local units="$HOME/.config/systemd/user" conf="${JARVIS_BUILDER_CONFIG:-$HOME/.config/jarvis/builder.json}"
  [ -f "$conf" ] || { echo "write $conf first: see Building small features in the README" >&2; exit 1; }
  bwrap --unshare-all --ro-bind / / true || { echo "bwrap (bubblewrap) has to work first" >&2; exit 1; }
  mkdir -p "$units"
  sed -e "s|@BUILDER@|$HERE/builder.py|" "$HERE/jarvis-builder.service" > "$units/jarvis-builder.service"
  systemctl --user daemon-reload
  systemctl --user enable jarvis-builder.service
  systemctl --user restart jarvis-builder.service
  systemctl --user --no-pager status jarvis-builder.service | head -4
}

step_test() {
  echo "==> state:"
  curl -s "localhost:$PORT/voice/api/state"; echo
  echo "==> typed turn (events as they arrive):"
  curl -sN -X POST "localhost:$PORT/voice/api/turn" -H 'X-Voice-Agent: 1' -H 'Content-Type: application/json' \
    -d '{"text":"Voice test from the setup script. In one sentence, what folder are you working in?"}' \
    | while IFS= read -r l; do printf '%s %s\n' "$(date +%T)" "${l:0:200}"; done
}

case "${1:-all}" in
  whisper) step_whisper ;;
  service) step_service ;;
  inbox)   step_inbox ;;
  builder) step_builder ;;
  test)    step_test ;;
  all)     step_whisper; step_service; step_test ;;
  *) echo "usage: $0 [all|whisper|service|inbox|builder|test]" >&2; exit 64 ;;
esac
