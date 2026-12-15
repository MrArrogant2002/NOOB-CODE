# NOOB CODE: project guide

This guide explains the whole project: what it does, how the pieces fit together, how to set it up and run it, how to test it, and what it can't do yet. The [README](README.md) is the short version; this file is the long one.

## 1. What it is

NOOB CODE is a coding assistant that lives in VS Code and runs only on your own machine. It talks to a local model through [Ollama](https://ollama.com) (default `qwen2.5-coder:7b`), so there are no cloud calls or API keys.

It has two halves that share one codebase:

1. **The VS Code agent.** A chat panel where you type a task ("add input validation to `api.py`"). The backend lets the model read files, propose edits, run shell commands and tests, and use git. Every risky step waits for your approval.
2. **The self-debugging research loop.** A separate pipeline (`agent/`) that writes code, runs it in a Docker sandbox, classifies the failure (syntax, runtime, logic, timeout, import) and repairs it with a prompt written for that failure type. `eval/` benchmarks this loop on HumanEval and MBPP and reports pass@k. The `debug_fix` tool reuses the same classify-and-repair code inside the agent.

## 2. Architecture

```text
VS Code extension (TypeScript, vscode-extension/)
   │  WebSocket  ws://127.0.0.1:7867/ws?token=<session token>
   ▼
FastAPI backend (backend/server.py)
   ├─ Working memory (backend/memory/working_memory.py)   what goes into each prompt
   ├─ Session memory (backend/memory/session_memory.py)   SQLite chat history
   ├─ Long-term memory (backend/memory/long_term_memory.py) per-workspace memory.md
   ├─ Codebase map (backend/indexer/)                      file tree + function signatures
   ├─ Tool parser and tools (orchestrator/)                read/write/edit/shell/tests/git/debug_fix
   ├─ Permissions (backend/permissions.py)                 always / ask / deny per action
   ├─ Checkpoints (backend/checkpoint.py)                  git stash safety net
   └─ Ollama (OpenAI-compatible API)          Docker (python:3.11-slim) for commands
```

The extension is only UI. All decisions happen in the backend.

## 3. How a task flows

1. **Start.** The extension starts the backend with `python -m uvicorn backend.server:app` (from `.venv` if it exists) and passes your `noobCode.ollamaUrl` setting as `OLLAMA_BASE_URL`. If a backend is already answering `/health` on the port, it reuses it.
2. **Handshake.** The extension reads the session token from `data/.session_token` and connects. The server sends `hello`; the extension answers `hello_ack` with the API version.
3. **Task message.** You type a task. The extension sends `{"type":"task", task, workspace, model, plan_mode, permission_mode, session_id, file_mentions, max_context_tokens}`.
4. **Context.** The backend:
   - loads or creates the workspace's session in SQLite,
   - builds the system prompt (tool list, codebase map, the workspace `memory.md`),
   - attaches the text of any `@file` you mentioned (at most 10 files, 20,000 characters each, and only files inside the workspace),
   - uses `max_context_tokens` from the setting, or asks Ollama for the model's context size, falling back to 4096.
5. **Plan mode (optional).** The model first writes a numbered plan and the panel shows it with an Execute button. When you press it, the normal execute step below runs with the same approvals, checkpoint and session saving.
6. **Execute loop.** The model streams a reply token by token. The parser (`orchestrator/parser.py`) pulls a JSON tool call out of the reply. The backend checks the permission for that tool:
   - `deny` in `.noob-code/permissions.json` blocks it in every mode, yolo included,
   - in `ask` mode, file edits show a real unified diff (`edit_request`) and other actions show a permission card (`permission_request`),
   - `auto-approve` and `yolo` skip the cards.
   The tool result goes back to the model and the loop repeats, up to `MAX_ORCHESTRATION_STEPS` (15), until the model calls `finish`.
7. **Checkpoint.** Before the first file write of a task, `create_checkpoint` saves a git stash of your uncommitted work and re-applies it right away, so your files don't change. `restore_latest_checkpoint` can later roll the agent's edits back to that point.
8. **Finish.** The backend sends `done` with the final answer, saves the user and assistant messages to the session, and asks the model to update the workspace `memory.md` with anything worth remembering. If the model returned nothing (for example Ollama was down), the task stops with "Stopped: the model gave no answer." and nothing is saved.

### Tools the model can call

| Tool | What it does | Permission |
|---|---|---|
| `read_file` | Read a file in the workspace | FileRead (always) |
| `list_dir` | List a folder | FileRead |
| `write_file` | Create or overwrite a file | FileWrite (ask) |
| `edit_file` | Replace one exact string in a file | FileWrite |
| `run_shell` | Run a command in a Docker container with the workspace mounted | ShellExec (ask) |
| `run_tests` | Run pytest in the container | ShellExec |
| `debug_fix` | Run tests, classify the failure, repair the file once | FileWrite |
| `git_diff`, `git_status` | Show git state | GitOp (ask) |
| `finish` | End the task with a summary | none |

Test files are protected: the agent can't edit test files (`test_*.py`, `*_test.py` or anything under a `tests/` folder) unless the task allows it.

### WebSocket messages

Client to server: `hello_ack`, `task`, `cancel`, `approval`, `permission`, `plan_execute`, `reindex`, `file_changed`, `list_models`, `get_history`, `list_sessions`, `export_session`.

Server to client: `hello`, `token`, `tool_start`, `tool_result`, `edit_request`, `permission_request`, `plan_ready`, `session_info`, `session_history`, `sessions_list`, `models_list`, `info`, `warning`, `error`, `done`.

HTTP: `GET /health` (no token) and `GET /resolve_file?name=&workspace=&token=` (token required), used by the panel to find `@file` mentions.

## 4. The self-debugging loop (`agent/`, `sandbox/`, `eval/`)

```text
generate (generator.py) → execute in Docker (sandbox/executor.py) → classify (classifier.py) → repair (repairer.py) → execute again …
```

- `generator.py` asks `PRIMARY_MODEL` for code and falls back once to `FALLBACK_MODEL` (`codellama:7b`).
- `sandbox/executor.py` runs the code in `python:3.11-slim` with 256 MB memory, no network, and a `TIMEOUT_SECONDS` (10 s) limit.
- `classifier.py` uses regex rules first (for example `SyntaxError`, `ModuleNotFoundError`, `AssertionError` → LogicError, a timeout → TimeoutError) and asks the model only when no rule matches.
- `repairer.py` sends a repair prompt written for that category.
- `loop.py` repeats up to `MAX_ITERATIONS` (5) and logs every attempt to SQLite (`DB_PATH`, default `data/logs.db`). On the last attempt it stops without asking for a repair it would never run.
- `eval/benchmark.py` runs the loop on HumanEval and MBPP (it downloads the dataset files into `data/` the first time). The model sees the problem statement (for MBPP, the text plus the example asserts, so it knows the function name); the hidden tests grade the result. `eval/metrics.py` computes pass@k, average iterations to a fix, and classifier accuracy.

## 5. Memory and context budget

- **Working memory** keeps the conversation inside the token budget (85% of the context window). It trims the oldest history first and always keeps your current task message, unless that message alone is too big.
- **Session memory** is SQLite (`SESSIONS_DB_PATH`, default `data/sessions.db`): the chat history per workspace. "Export Session to Markdown" writes it to a `.md` file; with no open session it exports the workspace's latest one.
- **Long-term memory** is `memory.md` inside the workspace's `.noob-code/` folder, capped at `LONG_TERM_MEMORY_MAX_TOKENS` (500) in the prompt. The update runs in a background thread so the server stays responsive.
- **Token counting** uses tiktoken `cl100k_base`. Without internet on first run it falls back to about 4 characters per token (see the README).

## 6. Folder map

| Path | What's in it |
|---|---|
| `config.py` | All settings, each overridable by an environment variable |
| `setup.py` | One-command install: checks prerequisites, makes `.venv`, builds and installs the extension |
| `agent/` | Generate, classify, repair, loop |
| `sandbox/executor.py` | Docker runner for the research loop |
| `eval/` | HumanEval/MBPP benchmark and metrics |
| `orchestrator/` | Tool schema, tool-call parser, planner prompt, tool implementations |
| `backend/server.py` | FastAPI app, WebSocket protocol, task runner |
| `backend/memory/` | Working, session and long-term memory |
| `backend/indexer/` | File tree and signature map of the workspace |
| `backend/permissions.py` | Per-workspace permission levels |
| `backend/checkpoint.py` | Git stash checkpoints, cleanup of leftover containers |
| `backend/daemon.py` | Session token, single-instance lock, model warm-up |
| `backend/token_counter.py` | Token counting with offline fallback |
| `vscode-extension/` | The VS Code extension (TypeScript) and its webview |
| `tests/` | 107 pytest tests; Ollama, Docker and VS Code are mocked |

## 7. Setup on your laptop

Needs Python 3.11+, Node.js 18+, VS Code 1.85+, Docker Desktop running, and Ollama running.

```bash
ollama pull qwen2.5-coder:7b
ollama pull codellama:7b          # fallback model for the research loop
docker pull python:3.11-slim
git clone https://github.com/MrArrogant2002/NOOB-CODE.git
cd NOOB-CODE
git checkout fix/offline-tokenizer-and-readme
python setup.py
```

Then reload VS Code (Ctrl+Shift+P → Reload Window) and click the robot icon.

To run the backend by hand instead: `python -m uvicorn backend.server:app --port 7867`, then open `http://127.0.0.1:7867/health`.

## 8. Testing

Automated tests (no Ollama, Docker or internet needed):

```bash
pip install -r requirements.txt httpx
pytest tests/ -q
```

On 12 Dec 2026 this gave **107 passed** on Python 3.13 in a cloud machine. The suite includes end-to-end WebSocket tests (`tests/test_server_flow.py`) that drive the same messages as the extension with the model replies scripted. The extension type-checks with `cd vscode-extension && npm ci && npx tsc -p . --noEmit`. The backend also started and answered `/health` there; it could not reach Ollama, which is expected.

The HumanEval grader was also checked against the real dataset (164 problems, taken from the `human-eval` package): all 164 reference solutions pass, all 164 pass when only the function body is given, and a wrong `return None` answer passes none. MBPP grading was checked only by unit tests, because the MBPP file couldn't be downloaded there.

Not tested in the cloud (no GPU, Ollama, Docker images or VS Code there), so please check these on the laptop:

1. Open a small git repo with one commit in VS Code. Ask "list the files in this folder". You should see streaming text and a `list_dir` tool card.
2. Ask it to fix a small bug. Check that a diff appears before the file changes, and that Reject leaves the file alone.
3. Type `@somefile.py explain this`. The answer should quote that file.
4. Turn on plan mode, send a task, press Execute. The steps should still ask for approval.
5. Put `{"FileWrite": "deny"}` in `.noob-code/permissions.json`, switch to yolo, and ask for an edit. The file must not change.
6. Open a file in a subfolder with a failing test and press Ctrl+Shift+D. `debug_fix` should find the file by its path from the workspace root.
7. Run "NOOB CODE: Export Session to Markdown" and open the file.
8. Change `noobCode.ollamaUrl`, restart VS Code, and check the Output panel shows the backend talking to that address.
9. Research loop: a small run of 5 HumanEval problems:
   `python -c "from eval.benchmark import run_benchmark; run_benchmark('humaneval', limit=5)"`
   It prints a summary with pass@1 at the end and stores each attempt in `data/logs.db`.

## 9. Fixes made in the 12 Dec 2026 review

- Checkpoints no longer remove your uncommitted work from the working tree (the old code ran `git stash push` and never re-applied it). Restore now rolls back the agent's edits and keeps the stash; old checkpoints are cleaned up.
- `deny` permissions now apply in auto-approve and yolo modes.
- Plan mode now runs with the same approvals, checkpoint and session saving as a normal task (it used to create a second toolbox with hard-coded settings and skip saving).
- `@file` mentions are now actually attached to the task, and only files inside the workspace.
- `/resolve_file` now requires the session token.
- Edit approvals show a real diff for `edit_file`.
- An empty model reply (Ollama down) stops the task instead of saving an empty answer.
- The long-term memory update no longer blocks the server.
- Working memory keeps your task message when trimming history.
- Tool calls whose arguments arrive as a JSON string are parsed; non-object arguments no longer crash.
- `debug_fix` leaves the file unchanged if the model returns no code.
- `AssertionError` is classified as a logic error by the rules.
- The loop and benchmark no longer ask for a repair after the last attempt.
- Benchmark grading: HumanEval checks include the problem prompt when the model returns only the body; MBPP includes `test_setup_code`, and the model sees the example asserts so it uses the right function name.
- Extension: Debug Fix sends the path from the workspace root, Export Session works, the `ollamaUrl` and `maxContextTokens` settings now reach the backend.

## 10. Known limitations

- 7B models sometimes loop on a failing command or use up the 15-step budget.
- `noobCode.dockerEnabled` and `noobCode.gpuLayers` are not wired to anything yet.
- Context size detection asks `ollama show`; if that fails the backend assumes 4096 tokens. Set `noobCode.maxContextTokens` if your model has more.
- Checkpoints need a git repository with at least one commit.
- Docker Desktop on Windows can be slow on bind mounts, which may hit the 60 s shell timeout.
- Benchmark numbers depend on the model and hardware. None were produced in this review because Ollama and the datasets couldn't be reached from the cloud machine.
