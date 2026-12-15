# Project: J.A.R.V.I.S. Windows AI Agent

## Architecture
- `windows_agent.py` — GUI (Tkinter HUD), main loop, event orchestration, Windows OS automation (mouse/keyboard, apps, screenshots), `TOOLS_MAP`.
- `audio_engine.py` — Microphone VAD (`VoiceListener`), manual recording (`ManualRecorder`), TTS (`speak`).
- `brain.py` — Gemini API (`gemini-3.5-flash-lite`), JSON action protocol, long-term memory, system prompt.
- `jarvis_tools.py` — System tools: weather, reminders, startup apps, screen description, `find_existing_target` (existing-vs-new check).
- `model_router.py` — Model chain (Gemini -> OmniRoute -> NVIDIA NIM -> Ollama).
- `google_services.py` — Gmail (App Password) and Google Calendar (.ics).
- `orb.py` — Neural sphere HUD (port from OpenUltron).

## Strict Rules for Claude Code
1. NEVER read `.venv`, `.venv-1`, `__pycache__`, or VS Code `AppData/History`.
2. NEVER run `pip`, `python`, or long bash commands unless explicitly asked.
3. Read ONLY the specific file(s) mentioned in the prompt using `Read` with line ranges if needed.
4. Keep edits minimal and surgical (`Edit` instead of rewriting entire files with `Write`).
5. Target model is `gemini-3.5-flash-lite` via `google-genai` SDK (timeouts in milliseconds, e.g. `25000`).