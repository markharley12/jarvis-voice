# Third-party parts

## Bundled in this repository

| Part | Where | Licence |
| ---- | ----- | ------- |
| [Silero VAD](https://github.com/snakers4/silero-vad) model (`silero_vad.onnx`) | `android/app/src/main/assets/` | MIT, Copyright (c) 2020-present Silero Team |
| Gradle wrapper | `android/gradle/wrapper/` | Apache-2.0 |

## Fetched at build time or by `server/setup.sh`

| Part | Used for | Licence |
| ---- | -------- | ------- |
| [ONNX Runtime](https://github.com/microsoft/onnxruntime) | Running Silero VAD on the phone | MIT |
| [JUnit 4](https://junit.org/junit4/), [org.json](https://github.com/stleary/JSON-java) | App tests only | EPL-1.0, Public domain |
| [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and the `ggml-base.en` model | Speech-to-text on the server | MIT |

## Installed separately

| Part | Used for | Licence |
| ---- | -------- | ------- |
| [Claude Code](https://claude.com/claude-code) | The agent itself | Anthropic's terms |
| [openWakeWord](https://github.com/dscripka/openWakeWord) | "Hey Jarvis" detection | Code Apache-2.0. **Its pre-trained models, including `hey_jarvis`, are CC BY-NC-SA 4.0: not for commercial use** |
| [piper](https://github.com/rhasspy/piper) and a piper voice | Text-to-speech | MIT. Each voice has its own licence; see its model card |
