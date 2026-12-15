# SDLC Audit: `fluid-sim-bench`

Audited against `/Users/luke/atlas/projects/.agents/skills/reinvent-sdlc/SKILL.md` on `2026-12-15` at commit `7c8b2a4` (`main`).

## Repository Snapshot

- **Tracked files (`207` total)**: `.gitignore` (`1`), `README.md` (`1`), `bench/` (`11`: `RULES.md`, `models.json`, `prompt.md`, `run.py`, `sandbox/{Dockerfile,job.py}`, `sdk/{Makefile,bench.h,skeleton.cpp,sokol_impl.cpp}`, `web/shell.html`), `gallery/` (`1`: `index.html`), `third_party/` (`16`: vendored `sokol/` + `imgui/`), and `archive/` (`177`: 7 historical experiments kept untouched).
- **Architecture**:
  - Host runner (`bench/run.py`, 693 lines, Python 3 stdlib): streams OpenRouter & Ollama completions with unbounded continuation (`stitch()`), runs multi-round compiler/runtime repair loops (`Round`, `repair()`), writes `manifest.json`, `meta.json`, `index.json`, and `runs.json`, and invokes the sandbox container.
  - Docker/Arch Linux sandbox (`bench/sandbox/Dockerfile`, `bench/sandbox/job.py`, 243 lines): compiles entries to WebAssembly + WebGL2 (`em++`/`emar` via `bench/sdk/Makefile`) and drives headless Chromium + SwiftShader over CDP (`bench/web/shell.html`) to collect `fps_software`, screenshots, `change_without_input`, `change_with_input`, and error metrics.
  - Gallery (`gallery/index.html`, 375 lines): interactive live WebGL2 plate viewer and 4-up comparison tray consuming `results/runs.json` and `results/<run>/index.json`.

---

## 1. Shape the Codebase Agents Inherit (Codebase as Memory)

### Suppression & Static Scan Counts
- **Active code (`bench/`, `gallery/`)**: **0** lint, type, or compiler suppressions (`# noqa`, `# type: ignore`, `@ts-ignore`, `eslint-disable`, `-Wno-*`).
- **Archived / vendored code**:
  - `third_party/{sokol,imgui}/` (`16` files): vendored C/C++ libraries, excluded by `check-sdlc.sh`.
  - `archive/` (`177` files): **64 suppressions** (`63` `@ts-ignore`, `1` `eslint-disable`) inside upstream `amandaghassaei/gpu-io` fork & test deps (`archive/gpu-io-fork/gpu-io-lry/` and `archive/fluid-sim-gallery/lib/wrapper.js`), kept untouched per `README.md` and ignored via `.sdlcignore`.
- **Python static tooling (`bench/run.py`, `bench/sandbox/job.py`)**:
  - `uvx --offline ruff check`: **35 diagnostics** (`23` in `bench/run.py`, `12` in `bench/sandbox/job.py`) — `EXE001` (x2), `I001` (x2), `SIM115` unclosed files (x17, including unclosed `chrome_log` in `job.py:137`), `PLW1510` (x6), `BLE001` (x4), `S110` `try/except/pass` (x1), `FURB167` `re.S` (x1).
  - `uvx --offline ty check`: **14 diagnostics**:
    - `bench/run.py`: 7 `invalid-argument-type` (`Round` aliasing `Job.save`/`Job.path`) + 1 `unresolved-global` (`global RUN` at `bench/run.py:596`).
    - `bench/sandbox/job.py`: 4 `not-iterable` errors (`timeline` tuple overloading `arg` as `float | tuple[float, float]` at lines 191–198) + 2 container-only `import-not-found` (`websockets.sync.client`, `PIL`).
- **C++ & Web JS checks**:
  - `clang++ -std=c++17 -Wall -Wextra -Werror -fsyntax-only` on `bench/sdk/skeleton.cpp`: **0** diagnostics.
  - `node --check` on inline `<script>` blocks in `gallery/index.html` and `bench/web/shell.html`: **0** syntax errors.

### Git History & Root Causes
1. `fca7ddb` -> `7e190f7` (`2026-11-23`): Committed `bench/__pycache__/run.cpython-314.pyc` (35,278 B) due to incomplete `.gitignore`, requiring a fixup commit.
2. `5028eda` .. `7c8b2a4`: Rapidly added streaming continuation, Docker Chromium sandbox, WebGL2 target, live gallery, repair rounds, and partial `--only` index merging (`7c8b2a4`), without automated static gates or unit/property tests. As a result, three subtle defects crept in:
   - `write_json(path, obj)` (`bench/run.py:56-60`) uses a fixed `path + ".tmp"` filename without locking, racing across worker threads and `ticker()` (`FileNotFoundError` / clobbered `index.json` or `runs.json`).
   - `extract_code(text)` (`bench/run.py:77-80`) uses a non-stateful regex that matches the closing ```` ``` ```` of a preceding non-C++ block (e.g., ```` ```bash ````) as an opening fence and extracts prose instead of the C++ block.
   - `Round` borrows `Job.save`/`Job.path` dynamically (`bench/run.py:420-421`), breaking type checking (`ty`) and omitting locking.

### Top Foundational Cleanups
1. **Thread-safe atomic `write_json` + `_INDEX_LOCK` + `TrialBase` (`bench/run.py`, `bench/sandbox/job.py`)**: Use `tempfile.mkstemp(dir=parent)` + `flush()` + `os.replace()` + `allow_nan=False`, serialize `write_index()` with `_INDEX_LOCK`, extract shared `TrialBase` for `Job`/`Round`, pass `run_id` explicitly instead of `global RUN`, and join `ticker_thread` before final `write_index()`.
2. **Line-by-line CommonMark fence parser in `extract_code()`**: Properly track fence state, fence backtick length, and info strings (`cpp`/`c++`/`cc`/`cxx`/`C++` prioritized over bare ```` ``` ````; reject non-C++-only responses).
3. **Config & index schema validators (`validate_models_config`, `validate_index_payload`)**: Guard non-dict roots, reject `bool` for numbers/ints, check `math.isfinite`, enforce `key_env` for API providers, and verify `gallery/index.html` field expectations.
4. **Fix `bench/sandbox/job.py` type & resource bugs**: Split `timeline` point vs screenshot args so `ty` verifies `*point` cleanly, close `chrome_log` via context manager, and replace blind `except Exception` / `try/except/pass`.
5. **Canonical gates (`Makefile`, `pyproject.toml`, `.sdlcignore`, `scripts/check.sh`)**: Enforce all Python, JS, C++ syntax, and zero-suppression checks locally in one command.

---

## 2. Give Agents Hands and Eyes (Self-Verification)

### Current "Brain in a Vat" Gaps
- `bench/sdk/Makefile` targets Emscripten (`em++`/`emar`) and `bench/sandbox/job.py` targets Arch Linux Docker + Chromium, which may be absent on a macOS authoring host (`em++` and `docker` are not installed on this Mac). Without a local verification harness, agents cannot test `bench/run.py` state transitions, `stitch()`, `extract_code()`, `repair()` stuck detection, C++ header compatibility, or `gallery/index.html` / `bench/web/shell.html` JS validity offline.

### Concrete Verification Path & Domain Evidence
- **Canonical static & unit gate (`make check` / `./scripts/check.sh`)**:
  1. `/Users/luke/atlas/projects/.agents/skills/reinvent-sdlc/scripts/check-sdlc.sh --strict .` (with `.sdlcignore` excluding `archive/`).
  2. `python3 -m py_compile` across `bench/run.py`, `bench/sandbox/job.py`, `tests/*.py`.
  3. `uvx --offline ruff check .`, `uvx --offline ruff format --check .`, `uvx --offline ty check`.
  4. `node --check` on inline `<script>` blocks in `gallery/index.html` and `bench/web/shell.html`.
  5. `clang++ -std=c++17 -Wall -Wextra -Werror -fsyntax-only` on `bench/sdk/skeleton.cpp` (plus `make -C bench/sdk skeleton` automatically when `em++` and `emar` are installed).
  6. `tests/test_bench.py` via `unittest` and `uvx --offline pytest`.
- **Cold-start self-verification (`./scripts/verify.sh` -> `tests/verify_smoke.py`)**:
  - Validates `bench/models.json`, `bench/prompt.md` (`{{SKELETON}}` expansion + GLSL ES 3.00 `#version 300 es`), `bench/RULES.md`, C++17 strict syntax check of `skeleton.cpp`, and both HTML shells (`gallery/index.html`, `bench/web/shell.html`).
  - Runs a zero-network synthetic `bench/run.py` session (`generate` with multi-turn `stitch()` continuation -> `repair()` round -> `write_manifest()` -> `write_index()` merging unselected entries -> `runs.json`) in an isolated temp directory and validates all produced JSON against `validate_index_payload()` and `gallery/index.html` fields.
  - Builds WebAssembly `skeleton` (`app.js`/`app.wasm`) when `em++` is present, or explicitly logs why the optional Emscripten link was skipped on hosts without `em++`.

---

## 3. Selective Formal Verification and Property-Testing Targets

1. **`bench/run.py::extract_code()` & `stitch()`** (selected):
   - *Why*: Multi-turn continuation (`stitch`) and fenced code extraction (`extract_code`) parse arbitrary streaming LLM markdown where subtle fence-parity or preceding-block bugs corrupt `main.cpp` or silently fail trials.
   - *Approach*: PRNG-driven property tests (250+ randomized markdown documents with mixed language tags, preceding `bash`/`python` blocks, inline backticks, 4-backtick fences with inner ```` ``` ````, CRLF, and split continuations).
2. **`bench/run.py::repair()` & `write_index()` State Machine + `drag_script` / `drag_path` Geometry** (selected):
   - *Why*: `repair()` enforces identical-code rejection and `SAME_ERROR_LIMIT = 3` (`error_key` normalization); `write_index()` must preserve unselected model entries and survive concurrent 4-thread writes without `FileNotFoundError` or NaN leaks; `drag_path()` in `bench/sandbox/job.py` must stay within `1280x720` and clear of the top-left ImGui panel.
   - *Approach*: Deterministic state-machine tests, 4-thread `ThreadPoolExecutor` stress tests, and coordinate invariant tests in `tests/test_bench.py`.
- **Explicitly skipped**: `gallery/index.html` CSS layout and `archive/` legacy WebGL demos (`node --check` + schema checks suffice).

---

## 4. Audit and Ablate Agent Rules and Skills

- **Baseline**: No `AGENTS.md` or `CLAUDE.md` existed in `7c8b2a4`.
- **Promoted to mechanical gates**: Formatting, imports, unclosed FDs, `subprocess.run(check=...)`, type safety (`TrialBase`, typed `timeline`), JSON NaN rejection, HTML inline JS syntax, C++17 `-Werror` header check, and zero-suppression scanning (`check-sdlc.sh --strict .`).
- **Remaining prose (`AGENTS.md`, 7 lines; `CLAUDE.md`, `@AGENTS.md`)**: Canonical check/verify commands, read-only boundary for `archive/` & `third_party/`, and `bench/RULES.md` alignment.
- **Ablation test**: Run two representative changes (editing `bench/run.py` and `bench/sdk/skeleton.cpp`) with vs. without the `archive/`/`third_party/` read-only line; remove the line if `check-sdlc.sh` + `git diff` discipline already prevents unwanted edits.

---

## 5. High-Trust Local Feedback Loop

- Every edit to `bench/`, `gallery/`, or `tests/` runs `make check` and `./scripts/verify.sh` before committing.
- Any real benchmark failure observed on the RTX 4090 box (new LLM markdown quirk in `extract_code`/`stitch`, `repair()` loop edge case, or `index.json` field mismatch with `gallery/index.html`) is added as a permanent regression case in `tests/test_bench.py` and enforced by `scripts/check.sh`.

---

## Top 5 Prioritized Quick Wins (Executing Immediately in Phase 2)

1. Add `.sdlcignore`, `pyproject.toml`, `Makefile`, `scripts/check.sh`, and update `.gitignore`.
2. Fix `bench/run.py` concurrency (`mkstemp`+`os.replace`+`allow_nan=False`, `_INDEX_LOCK`, `TrialBase`, `ticker_thread.join`), line-by-line `extract_code()`, `validate_*` schema checks, and all `ruff`/`ty` diagnostics.
3. Fix `bench/sandbox/job.py` (`timeline` typing, `chrome_log` fd lifecycle, atomic `write`, `ruff` clean) and `gallery/index.html` (`load()` `r.ok` guard).
4. Add cold-start `./scripts/verify.sh` + `tests/verify_smoke.py` and property/state-machine `tests/test_bench.py`.
5. Add minimal `AGENTS.md` + `CLAUDE.md` (`@AGENTS.md`) and verify `make check`, `./scripts/verify.sh`, and `check-sdlc.sh --strict .`.
