#!/usr/bin/env python3
"""Run the fluid-sim benchmark: generate, build, and run every model x trial.

    python3 bench/run.py                         # new run named after today, every model, 3 trials
    python3 bench/run.py --run 2026-11-23        # resume or extend a run
    python3 bench/run.py --only glm,kimi         # models whose slug contains any of these
    python3 bench/run.py --stage build           # stop after building (no recordings)
    python3 bench/run.py --budget 100            # optional: start no new API job past $100

The rules this enforces are in bench/RULES.md. In short: the model is never
limited in time or length beyond its provider's maximum; a stalled connection
is an infrastructure failure, retried and never scored; a bad answer is never
retried; the program is built and run in a sandbox under fixed test rules.

Every stage is resumable. Rerunning the same --run continues unfinished jobs
and retries infrastructure failures. Results go to results/<run>/<model>/t<n>/.
Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import datetime
import hashlib
import http.client
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "bench")
KEYS = os.path.expanduser("~/.config/fluid-bench/keys.env")
IMAGE = "fluid-bench-sandbox"

# Rules (bench/RULES.md). There is deliberately no limit on generation time.
API_IDLE_SECONDS = 900  # silence on an API stream before it counts as stalled
LOCAL_IDLE_SECONDS = 1800  # the same for a local model (large models load slowly)
LOCAL_NUM_CTX = 65536  # local context window: fits the model and its cache on the 4090 (RULES.md)
INFRA_RETRIES = 5  # attempts after an infrastructure failure
INFRA_BACKOFF = [30, 60, 120, 240, 480]

_INDEX_LOCK = threading.Lock()

JOB_ERRORS = (
    OSError,
    urllib.error.URLError,
    http.client.HTTPException,
    json.JSONDecodeError,
    KeyError,
    IndexError,
    TypeError,
    ValueError,
    RuntimeError,
    subprocess.SubprocessError,
)


# ---------------------------------------------------------------- helpers


def load_keys() -> None:
    if os.path.exists(KEYS):
        with open(KEYS, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


def sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:16]


def build_prompt() -> str:
    with open(os.path.join(BENCH, "prompt.md"), encoding="utf-8") as f:
        tpl = f.read()
    with open(os.path.join(BENCH, "sdk", "skeleton.cpp"), encoding="utf-8") as f:
        skel = f.read().rstrip()
    return tpl.replace("{{SKELETON}}", skel)


def write_json(path: str, obj: object) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.",
        suffix=".tmp",
        dir=parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, allow_nan=False)
            f.flush()
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def http_json(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,})([^\n`]*)$")
_CPP_LANGS = {"cpp", "c++", "cc", "cxx"}


def extract_code(text: str) -> str | None:
    normalized = text.replace("\r\n", "\n")
    blocks: list[tuple[str, str]] = []
    in_fence = False
    fence_len = 0
    fence_lang = ""
    buf: list[str] = []

    for line in normalized.splitlines(keepends=True):
        raw = line.rstrip("\n")
        if not in_fence:
            m = _FENCE_OPEN_RE.match(raw)
            if m:
                in_fence = True
                fence_len = len(m.group(1))
                info = m.group(2).strip()
                fence_lang = info.split()[0].lower() if info else ""
                buf = []
        else:
            if re.match(rf"^[ \t]{{0,3}}`{{{fence_len},}}[ \t]*$", raw):
                blocks.append((fence_lang, "".join(buf)))
                in_fence = False
                fence_len = 0
                fence_lang = ""
                buf = []
            else:
                buf.append(line)

    cpp_blocks = [code for lang, code in blocks if lang in _CPP_LANGS and code.strip()]
    bare_blocks = [code for lang, code in blocks if lang == "" and code.strip()]
    candidates = cpp_blocks or bare_blocks
    if not candidates:
        return None
    preferred = [b for b in candidates if "sokol_main" in b or "#include" in b]
    return max(preferred or candidates, key=len)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_models_config(cfg: object) -> list[str]:
    if not isinstance(cfg, dict):
        return ["config must be a JSON object"]
    errors: list[str] = []
    providers = cfg.get("providers")
    models = cfg.get("models")
    if not isinstance(providers, dict) or not providers:
        errors.append("providers must be a non-empty object")
        return errors
    for pname, p in providers.items():
        if not isinstance(p, dict):
            errors.append(f"provider {pname!r} must be an object")
            continue
        kind = p.get("kind")
        if kind not in ("openai", "ollama"):
            errors.append(f"provider {pname!r} has invalid kind {kind!r}")
        if kind in ("openai", "anthropic"):
            key_env = p.get("key_env")
            if not isinstance(key_env, str) or not key_env:
                errors.append(f"provider {pname!r} missing non-empty key_env")
        if not isinstance(p.get("base_url"), str) or not p["base_url"].startswith(("http://", "https://")):
            errors.append(f"provider {pname!r} has invalid base_url")
        conc = p.get("concurrency", 1)
        if not _is_int(conc) or conc < 1:
            errors.append(f"provider {pname!r} has invalid concurrency {conc!r}")
    if not isinstance(models, list) or not models:
        errors.append("models must be a non-empty list")
        return errors
    seen_slugs: set[str] = set()
    for idx, m in enumerate(models):
        if not isinstance(m, dict):
            errors.append(f"models[{idx}] must be an object")
            continue
        slug = m.get("slug")
        if not isinstance(slug, str) or not slug:
            errors.append(f"models[{idx}] missing non-empty slug")
        elif slug in seen_slugs:
            errors.append(f"duplicate model slug {slug!r}")
        else:
            seen_slugs.add(slug)
        if m.get("provider") not in providers:
            errors.append(f"model {slug!r} references unknown provider {m.get('provider')!r}")
        if not isinstance(m.get("model"), str) or not m["model"]:
            errors.append(f"model {slug!r} missing model id")
        if "max_tokens" in m and m["max_tokens"] is not None and (not _is_int(m["max_tokens"]) or m["max_tokens"] < 1):
            errors.append(f"model {slug!r} has invalid max_tokens {m['max_tokens']!r}")
    return errors


def validate_index_payload(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return ["index payload must be a JSON object"]
    errors: list[str] = []
    for key in ("run", "updated", "prompt", "entries"):
        if key not in payload:
            errors.append(f"index payload missing {key!r}")
    if not isinstance(payload.get("run"), str) or not payload["run"]:
        errors.append("index.run must be a non-empty string")
    if not isinstance(payload.get("updated"), str) or not payload["updated"]:
        errors.append("index.updated must be a non-empty string")
    if "prompt" in payload and not isinstance(payload.get("prompt"), str):
        errors.append("index.prompt must be a string")
    entries = payload.get("entries")
    if not isinstance(entries, list):
        errors.append("index.entries must be a list")
        return errors
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"entries[{idx}] must be an object")
            continue
        for req_str in ("slug", "model", "provider", "dir"):
            val = entry.get(req_str)
            if not isinstance(val, str) or not val:
                errors.append(f"entries[{idx}] missing non-empty string {req_str!r}")
        trial = entry.get("trial")
        if not _is_int(trial) or trial < 0:
            errors.append(f"entries[{idx}] invalid trial {trial!r}")
        for float_key in (
            "cost",
            "gen_seconds",
            "build_seconds",
            "tokens_per_s",
            "ttft_seconds",
            "startup_seconds",
            "fps_software",
            "change_without_input",
            "change_with_input",
        ):
            if float_key in entry and entry[float_key] is not None and not _is_finite_number(entry[float_key]):
                errors.append(f"entries[{idx}].{float_key} must be a finite number")
        for int_key in (
            "lines",
            "turns",
            "repair_rounds",
            "fixed_in",
            "wasm_bytes",
            "prompt_tokens",
            "completion_tokens",
            "reasoning_tokens",
            "build_errors",
            "build_warnings",
            "console_errors",
            "validation_errors",
            "shader_errors",
            "exit_code",
        ):
            if int_key in entry and entry[int_key] is not None and not _is_int(entry[int_key]):
                errors.append(f"entries[{idx}].{int_key} must be an integer")
        for bool_key in ("build_ok", "run_ok", "first_try_ok"):
            if bool_key in entry and entry[bool_key] is not None and not isinstance(entry[bool_key], bool):
                errors.append(f"entries[{idx}].{bool_key} must be a boolean")
    return errors


class InfraError(Exception):
    """The request failed for reasons outside the model: network, provider, rate limit."""


# ---------------------------------------------------------------- jobs


class TrialBase:
    """Shared filesystem & thread-safe metadata storage for Job and Round."""

    model: dict
    provider: dict
    trial: int
    slug: str
    dir: str
    meta_path: str
    meta: dict
    state: str
    progress: int

    def _init_trial_store(self, trial_dir: str, updates: dict) -> None:
        self.dir = trial_dir
        os.makedirs(self.dir, exist_ok=True)
        self._lock = threading.Lock()
        self._save_lock = threading.Lock()
        self.meta_path = os.path.join(self.dir, "meta.json")
        self.meta = read_json(self.meta_path, {}) or {}
        self.meta.update(updates)

    def update_meta(self, values: dict) -> None:
        with self._lock:
            self.meta.update(values)

    def pop_meta(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self.meta.pop(k, None)

    def snapshot_meta(self) -> dict:
        with self._lock:
            return dict(self.meta)

    def save(self) -> None:
        with self._save_lock:
            write_json(self.meta_path, self.snapshot_meta())

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)


class Job(TrialBase):
    def __init__(self, model: dict, provider: dict, trial: int, run_dir: str):
        self.model, self.provider, self.trial = model, provider, trial
        self.slug = model["slug"]
        effort = (
            model.get("effort")
            or model.get("think")
            or (f"model default ({model['effort_default']})" if model.get("effort_default") else None)
        )
        self._init_trial_store(
            os.path.join(run_dir, self.slug, f"t{trial}"),
            {
                "slug": self.slug,
                "model": model["model"],
                "provider": model["provider"],
                "trial": trial,
                "pin": model.get("pin"),
                "effort": effort,
            },
        )
        self.state = "queued"
        self.progress = 0  # characters streamed so far


# ---------------------------------------------------------------- generation


def stream_lines(url: str, body: dict, headers: dict, idle: int):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=idle) as r:  # timeout applies to each read
            for raw in r:
                yield raw.decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        raise InfraError(f"HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        raise InfraError(f"{type(e).__name__}: {e}") from e


def merge_details(acc: dict, items: list | None) -> None:
    """Merge streamed reasoning_details fragments by index, as OpenRouter sends them."""
    for it in items or []:
        i = it.get("index", len(acc))
        cur = acc.setdefault(i, {})
        for k, v in it.items():
            if k in ("text", "summary", "data") and isinstance(v, str):
                cur[k] = cur.get(k, "") + v
            elif v is not None:
                cur[k] = v


def stream_openai(job: TrialBase, url: str, body: dict, headers: dict):
    text, reasoning, info, t0 = [], [], {}, time.time()
    details: dict = {}
    for line in stream_lines(url, dict(body, stream=True), headers, API_IDLE_SECONDS):
        if not line.startswith("data:"):
            continue  # keep-alive comments and blank lines
        data = line[5:].strip()
        if data == "[DONE]":
            break
        chunk = json.loads(data)
        if "error" in chunk:
            raise InfraError(json.dumps(chunk["error"])[:500])
        for ch in chunk.get("choices", []):
            d = ch.get("delta") or {}
            if (d.get("content") or d.get("reasoning")) and "ttft" not in info:
                info["ttft"] = round(time.time() - t0, 2)
            if d.get("content"):
                text.append(d["content"])
            if d.get("reasoning"):
                reasoning.append(d["reasoning"])
            if d.get("reasoning_details"):
                merge_details(details, d["reasoning_details"])
            if ch.get("finish_reason"):
                info["finish_reason"] = ch["finish_reason"]
                if ch["finish_reason"] == "error":
                    raise InfraError("provider ended the stream with an error")
        if chunk.get("usage"):
            info["usage"] = chunk["usage"]
        if chunk.get("provider"):
            info["provider"] = chunk["provider"]
        job.progress = sum(map(len, text)) + sum(map(len, reasoning))
    if "finish_reason" not in info:
        raise InfraError("stream ended without a finish reason")
    info["reasoning_details"] = [details[k] for k in sorted(details)]
    return "".join(text), "".join(reasoning), info


def stream_ollama(job: TrialBase, url: str, body: dict):
    text, reasoning, final, t0, ttft = [], [], {}, time.time(), None
    for line in stream_lines(url, dict(body, stream=True), {}, LOCAL_IDLE_SECONDS):
        if not line:
            continue
        chunk = json.loads(line)
        if chunk.get("error"):
            raise InfraError(chunk["error"][:500])
        msg = chunk.get("message") or {}
        if (msg.get("content") or msg.get("thinking")) and ttft is None:
            ttft = round(time.time() - t0, 2)
        if msg.get("content"):
            text.append(msg["content"])
        if msg.get("thinking"):
            reasoning.append(msg["thinking"])
        job.progress = sum(map(len, text)) + sum(map(len, reasoning))
        if chunk.get("done"):
            final = chunk
    if not final:
        raise InfraError("stream ended before the model finished")
    final["ttft"] = ttft
    return "".join(text), "".join(reasoning), final


_ollama_lock = threading.Lock()
_ollama_loaded: str | None = None


def ollama_prepare(base_url: str, model: str) -> int:
    """Load the model and read its full context window before timing starts."""
    global _ollama_loaded
    with _ollama_lock:
        info = http_json(base_url + "/api/show", {"model": model}, {}, timeout=120).get("model_info", {})
        ctx = max([int(v) for k, v in info.items() if k.endswith(".context_length")] or [131072])
        ctx = min(ctx, LOCAL_NUM_CTX)
        if _ollama_loaded != model:
            http_json(
                base_url + "/api/generate",
                {"model": model, "keep_alive": "60m", "options": {"num_ctx": ctx}},
                {},
                timeout=LOCAL_IDLE_SECONDS,
            )
            _ollama_loaded = model
        return ctx


def request_turn(job: TrialBase, messages: list[dict]) -> dict:
    """One response. Returns a dict: text, reasoning, finish, usage numbers, and the
    assistant message to send back if the conversation must continue."""
    p, m = job.provider, job.model
    if p["kind"] == "openai":
        body: dict = {"model": m["model"], "messages": messages, "usage": {"include": True}}
        if m.get("max_tokens"):
            body["max_tokens"] = m["max_tokens"]
        if m.get("effort"):
            body["reasoning"] = {"effort": m["effort"]}
        if m.get("pin"):
            body["provider"] = {"order": [m["pin"]], "allow_fallbacks": False}
        hdr = {"Authorization": "Bearer " + os.environ[p["key_env"]], "X-Title": "fluid-sim-bench"}
        text, reasoning, info = stream_openai(job, p["base_url"] + "/chat/completions", body, hdr)
        u = info.get("usage") or {}
        back: dict = {"role": "assistant", "content": text}
        if info.get("reasoning_details"):
            back["reasoning_details"] = info["reasoning_details"]
        return {
            "text": text,
            "reasoning": reasoning,
            "finish": info.get("finish_reason"),
            "back": back,
            "prompt_tokens": u.get("prompt_tokens"),
            "completion_tokens": u.get("completion_tokens"),
            "reasoning_tokens": (u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            "cost": u.get("cost") or 0,
            "served_by": info.get("provider"),
            "ttft": info.get("ttft"),
            "max_tokens": body.get("max_tokens"),
        }
    ctx = ollama_prepare(p["base_url"], m["model"])
    body = {
        "model": m["model"],
        "messages": messages,
        "keep_alive": "60m",
        "options": {"num_ctx": ctx, "num_predict": -1},
    }
    if m.get("think") is not None and job.snapshot_meta().get("effort") is not None:  # None: no thinking mode
        body["think"] = m["think"]
    try:
        text, reasoning, r = stream_ollama(job, p["base_url"] + "/api/chat", body)
    except InfraError as e:
        if "does not support thinking" not in str(e):
            raise
        body.pop("think", None)  # the model has no thinking mode
        job.update_meta({"effort": None})
        text, reasoning, r = stream_ollama(job, p["base_url"] + "/api/chat", body)
    back = {"role": "assistant", "content": text}
    if reasoning:
        back["thinking"] = reasoning
    return {
        "text": text,
        "reasoning": reasoning,
        "finish": r.get("done_reason"),
        "back": back,
        "prompt_tokens": r.get("prompt_eval_count"),
        "completion_tokens": r.get("eval_count"),
        "cost": 0.0,
        "num_ctx": ctx,
        "ttft": r.get("ttft"),
        "tokens_per_s": round(r["eval_count"] / (r["eval_duration"] / 1e9), 1) if r.get("eval_duration") else None,
    }


CONTINUE = (
    "You reached the output limit of a single response. Continue exactly where you stopped. "
    "Do not repeat anything you already wrote. If you stopped inside the code block, continue "
    "the code from the exact character where it ended, without opening a new code block."
)
NO_PROGRESS_TURNS = 3  # continuations in a row with no new output at all -> stuck


def stitch(parts: list[str]) -> str:
    """Join a continued answer. Drop a fence a continuation reopened mid-code."""
    out = parts[0] if parts else ""
    for nxt in parts[1:]:
        inside = out.count("```") % 2 == 1
        if inside:
            nxt = re.sub(r"^\s*```(?:cpp|c\+\+|cc|cxx)?[ \t]*\n", "", nxt, count=1)
        out += nxt
    return out


def generate(job: TrialBase, prompt: str, messages: list[dict] | None = None) -> str:
    """Returns "ok", "failed" (the model's answer is unusable) or "infra-error".

    There is no length limit: when a response stops at the output limit, the
    conversation continues until the model finishes on its own. A repair round
    passes its own conversation in `messages`."""
    if os.path.exists(job.path("main.cpp")):
        return "ok"
    job.state = "generating"
    job.pop_meta("stage", "error", "exit_code", "run_ok", "build_ok", "infra_attempts", "turns")
    messages = list(messages or [{"role": "user", "content": prompt}])
    texts, reasonings, turns = [], [], []
    no_progress = 0
    t_start = time.time()
    while True:
        attempts = []
        for attempt in range(INFRA_RETRIES):
            try:
                t0 = time.time()
                r = request_turn(job, messages)
                r["seconds"] = round(time.time() - t0, 1)
                break
            except InfraError as e:
                attempts.append(str(e)[:300])
                job.update_meta({"infra_attempts": attempts})
                job.save()
                job.state = f"retry {attempt + 1}"
                time.sleep(INFRA_BACKOFF[attempt])
        else:
            job.update_meta({"stage": "generate", "error": attempts[-1]})
            return "infra-error"
        job.state = "generating"
        texts.append(r["text"])
        reasonings.append(r["reasoning"])
        turns.append(
            {
                k: r.get(k)
                for k in (
                    "finish",
                    "seconds",
                    "ttft",
                    "prompt_tokens",
                    "completion_tokens",
                    "reasoning_tokens",
                    "cost",
                    "served_by",
                    "tokens_per_s",
                )
            }
        )

        def tot(k: str) -> float:
            return sum(t.get(k) or 0 for t in turns)

        job.update_meta(
            {
                "turns": len(turns),
                "turn_log": turns,
                "cost": tot("cost"),
                "prompt_tokens": tot("prompt_tokens"),
                "completion_tokens": tot("completion_tokens"),
                "reasoning_tokens": tot("reasoning_tokens") or None,
                "finish_reason": r["finish"],
                "ttft_seconds": turns[0].get("ttft"),
                "served_by": r.get("served_by"),
                "max_tokens": r.get("max_tokens"),
                "num_ctx": r.get("num_ctx"),
                "tokens_per_s": r.get("tokens_per_s"),
                "gen_seconds": round(time.time() - t_start, 1),
            }
        )
        job.save()
        if r["finish"] not in ("length", "max_tokens"):
            break  # the model finished on its own
        empty_turn = not (r["text"].strip() or r["reasoning"].strip()) and r["completion_tokens"] in (0, None)
        no_progress = no_progress + 1 if empty_turn else 0
        if no_progress >= NO_PROGRESS_TURNS:
            job.update_meta({"stage": "generate", "error": f"stuck: {no_progress} continuations produced nothing"})
            break
        messages += [r["back"], {"role": "user", "content": CONTINUE}]

    text, reasoning = stitch(texts), "\n\n---- continued ----\n\n".join(x for x in reasonings if x)
    with open(job.path("response.md"), "w", encoding="utf-8") as f:
        f.write(text)
    if reasoning:
        with open(job.path("reasoning.md"), "w", encoding="utf-8") as f:
            f.write(reasoning)
    if job.snapshot_meta().get("error"):
        return "failed"
    code = extract_code(text)
    if not code:
        job.update_meta(
            {
                "stage": "generate",
                "error": "empty response" if not text.strip() else "no C++ code block in the response",
            }
        )
        return "failed"
    with open(job.path("main.cpp"), "w", encoding="utf-8") as f:
        f.write(code)
    job.update_meta({"lines": code.count("\n") + 1})
    return "ok"


# ---------------------------------------------------------------- sandbox


def sandbox(job_dir: str | None, stage: str, timeout: int, writable_build: bool = False) -> subprocess.CompletedProcess:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=1g",
        "--pids-limit",
        "1024",
        "--memory",
        "8g",
        "--cpus",
        "8",
        "--user",
        "1000:1000",
        "-v",
        f"{ROOT}/third_party:/repo/third_party:ro",
        "-v",
        f"{ROOT}/bench:/repo/bench:ro",
        "-v",
        f"{ROOT}/build:/repo/build:{'rw' if writable_build else 'ro'}",
    ]
    if job_dir:
        cmd += ["-v", f"{job_dir}:/job:rw"]
    cmd += [IMAGE, "python3", "/repo/bench/sandbox/job.py", stage]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def build(job: TrialBase) -> bool:
    if job.snapshot_meta().get("build_ok"):
        return True
    job.state = "building"
    r = sandbox(job.dir, "build", timeout=420)
    res = read_json(job.path("build.json"))
    if res is None:
        raise InfraError(f"sandbox failed: {r.stderr[-300:]}")
    with open(job.path("build.log"), encoding="utf-8", errors="replace") as f:
        log = f.read()
    job.update_meta(
        {
            "build_ok": res["ok"],
            "build_seconds": res["seconds"],
            "wasm_bytes": res.get("bytes"),
            "build_errors": log.count("error:"),
            "build_warnings": log.count("warning:"),
        }
    )
    if not res["ok"]:
        first = (re.findall(r".*error:.*", log) or [res.get("error") or log[-300:]])[0]
        job.update_meta({"stage": "build", "error": first[:300]})
    return bool(res["ok"])


def run_app(job: TrialBase) -> bool:
    meta = job.snapshot_meta()
    if meta.get("run_ok") is not None:
        return bool(meta["run_ok"])
    job.state = "running"
    r = sandbox(job.dir, "run", timeout=180)
    res = read_json(job.path("run.json"))
    if res is None:
        raise InfraError(f"sandbox failed: {r.stderr[-300:]}")
    if res.get("stage") == "harness":
        raise InfraError(res.get("error"))
    img = res.get("image") or {}
    job.update_meta(
        {
            "run_ok": res["ok"],
            "startup_seconds": res.get("startup_seconds"),
            "fps_software": res.get("fps_software"),
            "console_errors": res.get("console_errors"),
            "validation_errors": res.get("validation_errors"),
            "shader_errors": res.get("shader_errors"),
            "change_without_input": img.get("change_without_input"),
            "change_with_input": img.get("change_with_input"),
        }
    )
    if not res["ok"]:
        job.update_meta({"stage": res.get("stage", "run"), "error": res.get("error")})
    return bool(res["ok"])


# ---------------------------------------------------------------- repair


class Round(TrialBase):
    """One repair round of a job, in the job's folder as rN/. It has the same
    interface as Job, so generate(), build() and run_app() work on it."""

    def __init__(self, job: Job, n: int):
        self.parent, self.n = job, n
        self.model, self.provider, self.trial, self.slug = job.model, job.provider, job.trial, job.slug
        self._init_trial_store(
            os.path.join(job.dir, f"r{n}"),
            {"round": n, "effort": job.snapshot_meta().get("effort")},
        )

    @property
    def state(self) -> str:
        return self.parent.state

    @state.setter
    def state(self, v: str) -> None:
        self.parent.state = f"r{self.n} {v}"

    @property
    def progress(self) -> int:
        return self.parent.progress

    @progress.setter
    def progress(self, v: int) -> None:
        self.parent.progress = v


NO_CODE = (
    "Your reply did not contain the program. Reply with the complete `main.cpp` in one "
    "```cpp code block. The code must be in your reply itself, not only in your reasoning."
)
BUILD_FAILED = (
    "Your `main.cpp` did not build. These are the compiler messages:\n\n```\n{log}\n```\n\n"
    "Fix every error and reply with the complete corrected `main.cpp` in one ```cpp code block."
)
RUN_FAILED = (
    "Your `main.cpp` built, but failed the browser test described in the task: {error}\n\n"
    "Browser console output (the last lines):\n\n```\n{console}\n```\n\n"
    "Fix the problem and reply with the complete corrected `main.cpp` in one ```cpp code block."
)
SAME_ERROR_LIMIT = 3  # the same failure this many times in one job -> stuck


def feedback(sub: TrialBase) -> str:
    """What the model is told about its failed attempt: the real errors, nothing else."""
    meta = sub.snapshot_meta()
    stage = meta.get("stage")
    if stage == "generate" or not os.path.exists(sub.path("main.cpp")):
        return NO_CODE
    if stage == "build":
        with open(sub.path("build.log"), encoding="utf-8", errors="replace") as f:
            log = f.read()
        lines = [line for line in log.splitlines() if line.strip() and not line.startswith("em++: error: '/")]
        return BUILD_FAILED.format(log="\n".join(lines[:150])[:15000])
    if os.path.exists(sub.path("run.log")):
        with open(sub.path("run.log"), encoding="utf-8", errors="replace") as f:
            console = f.read().splitlines()
    else:
        console = []
    return RUN_FAILED.format(
        error=meta.get("error") or "unknown",
        console="\n".join(console[-80:])[-8000:] or "(empty)",
    )


def error_key(meta: dict) -> str:
    e = re.sub(r"\d+", "#", meta.get("error") or "")
    return f"{meta.get('stage')}: {e[:160]}"


VIEW_KEYS = (
    "lines",
    "build_ok",
    "build_seconds",
    "wasm_bytes",
    "run_ok",
    "startup_seconds",
    "fps_software",
    "console_errors",
    "validation_errors",
    "shader_errors",
    "change_without_input",
    "change_with_input",
)


def repair(job: Job, prompt: str, run_dir: str) -> str:
    """Show the model its errors until the program works or it is stuck.
    Returns "ok" or "failed"; raises InfraError to be resumed on the next pass."""
    snapshot = job.snapshot_meta()
    first = snapshot.get("first_try")
    if first is None:
        first = {k: snapshot.get(k) for k in ("stage", "error", "cost", "gen_seconds", "lines", "build_ok", "run_ok")}
        job.update_meta({"first_try": first})
    seen: dict[str, int] = {}
    codes: set[str] = set()
    rounds: list[dict] = []
    prev: TrialBase = job
    if os.path.exists(job.path("main.cpp")):
        with open(job.path("main.cpp"), encoding="utf-8") as f:
            codes.add(f.read())
    seen[error_key(first)] = 1
    n = 0
    while True:
        n += 1
        r = Round(job, n)
        r_meta = r.snapshot_meta()
        if r_meta.get("status") not in ("ok", "failed"):
            if os.path.exists(prev.path("response.md")):
                with open(prev.path("response.md"), encoding="utf-8", errors="replace") as f:
                    answer = f.read()
            else:
                answer = ""
            messages = [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": answer.strip() or "(empty reply)"},
                {"role": "user", "content": feedback(prev)},
            ]
            g = generate(r, prompt, messages)
            if g == "infra-error":
                r.save()
                raise InfraError(f"repair round {n}: {r.snapshot_meta().get('error')}")
            ok = False
            if g == "ok":
                with open(r.path("main.cpp"), encoding="utf-8") as f:
                    code = f.read()
                if code in codes:
                    r.update_meta({"stage": "repair", "error": "sent back code identical to an earlier attempt"})
                else:
                    ok = build(r) and run_app(r)
            r.update_meta({"status": "ok" if ok else "failed"})
            r.save()
            r_meta = r.snapshot_meta()
        if os.path.exists(r.path("main.cpp")):
            with open(r.path("main.cpp"), encoding="utf-8") as f:
                codes.add(f.read())
        rounds.append(
            {
                "round": n,
                "status": r_meta["status"],
                "stage": r_meta.get("stage"),
                "error": r_meta.get("error"),
                "cost": r_meta.get("cost") or 0,
                "gen_seconds": r_meta.get("gen_seconds") or 0,
                "lines": r_meta.get("lines"),
            }
        )
        job.update_meta(
            {
                "rounds": rounds,
                "repair_rounds": n,
                "cost": (first.get("cost") or 0) + sum(x["cost"] for x in rounds),
                "gen_seconds": round((first.get("gen_seconds") or 0) + sum(x["gen_seconds"] for x in rounds), 1),
            }
        )
        job.save()
        if r_meta["status"] == "ok":
            updates = {k: r_meta.get(k) for k in VIEW_KEYS}
            updates.update(
                {
                    "view_dir": os.path.relpath(r.dir, run_dir),
                    "fixed_in": n,
                    "stage": None,
                    "error": None,
                }
            )
            job.update_meta(updates)
            return "ok"
        k = error_key(r_meta)
        seen[k] = seen.get(k, 0) + 1
        if r_meta.get("stage") == "repair" or seen[k] >= SAME_ERROR_LIMIT:
            why = r_meta["error"] if r_meta.get("stage") == "repair" else f"the same failure {seen[k]} times"
            job.update_meta(
                {
                    "repair_stop": f"stuck after {n} rounds: {why}",
                    "stage": r_meta.get("stage"),
                    "error": r_meta.get("error"),
                }
            )
            return "failed"
        prev = r


# ---------------------------------------------------------------- status


class Status:
    """Live table on stdout plus OSC 7501 reports for Rex."""

    def __init__(self, jobs: list[Job], run_id: str = ""):
        self.jobs = jobs
        self.run_id = run_id
        self.lock = threading.Lock()
        self.tty = sys.stdout.isatty()

    def osc(self, **kv: object) -> None:
        if not self.tty:
            return
        parts = []
        for k, v in kv.items():
            if v is None:
                continue
            if k in ("msg", "title"):
                v = base64.b64encode(str(v).encode()[:180]).decode()
            parts.append(f"{k}={v}")
        sys.stdout.write("\033]7501;" + ":".join(parts) + "\033\\")
        sys.stdout.flush()

    def render(self, spent: float, final: bool = False) -> None:
        with self.lock:
            st = [j.snapshot_meta().get("status") for j in self.jobs]
            settled = sum(1 for s in st if s in ("ok", "failed") or (s or "").endswith("-done"))
            total = len(self.jobs)
            pct = int(100 * settled / max(total, 1))
            summary = (
                f"{settled}/{total} settled, {st.count('ok')} ok, {st.count('failed')} failed, "
                f"{st.count('infra-error')} infra, ${spent:.2f}"
            )
            if final:
                self.osc(state="done", app="fluid-bench", title="fluid-sim-bench", msg=summary)
            else:
                self.osc(
                    state="working",
                    app="fluid-bench",
                    title="fluid-sim-bench",
                    progress=pct,
                    msg=summary,
                )
            if self.tty:
                sys.stdout.write("\033[H\033[2J")
            print(f"fluid-sim-bench  run {self.run_id}  {summary}  ({pct}%)\n")
            by_model: dict[str, list[Job]] = {}
            for j in self.jobs:
                by_model.setdefault(j.slug, []).append(j)
            for slug, js in by_model.items():
                cells = "  ".join(
                    f"t{j.trial}:"
                    + (f"gen {j.progress // 1000}k" if j.state == "generating" else j.state)[:11].ljust(11)
                    for j in js
                )
                cost = sum(j.snapshot_meta().get("cost") or 0 for j in js)
                print(f"  {slug:<28} {cells}  ${cost:.3f}")
            sys.stdout.flush()


# ---------------------------------------------------------------- main


def git_commit() -> str:
    r = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=False)
    dirty = subprocess.run(
        ["git", "-C", ROOT, "status", "--porcelain", "bench", "third_party"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return r.stdout.strip() + ("+dirty" if dirty else "")


def write_manifest(run_dir: str, _cfg: dict, models: list[dict], prompt: str, args: argparse.Namespace) -> None:
    image = subprocess.run(
        ["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    path = os.path.join(run_dir, "manifest.json")
    man = read_json(path, {}) or {}
    man.setdefault("sessions", []).append(
        {
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "commit": git_commit(),
            "rules_sha256": sha256(os.path.join(BENCH, "RULES.md")),
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16],
            "sandbox_image": image[:19],
            "trials": args.trials,
            "budget_usd": args.budget,
            "models": models,
        }
    )
    write_json(path, man)


def write_index(run_dir: str, jobs: list[Job], prompt: str, run_id: str | None = None) -> None:
    rid = run_id or os.path.basename(os.path.abspath(run_dir))
    with _INDEX_LOCK:
        entries = [dict(j.snapshot_meta(), dir=os.path.relpath(j.dir, run_dir)) for j in jobs]
        mine = {e["dir"] for e in entries}  # keep entries of models this pass did not select
        old = read_json(os.path.join(run_dir, "index.json"), {}) or {}
        entries += [e for e in old.get("entries", []) if e.get("dir") not in mine]
        write_json(
            os.path.join(run_dir, "index.json"),
            {
                "run": rid,
                "updated": datetime.datetime.now().isoformat(timespec="seconds"),
                "prompt": prompt,
                "entries": entries,
            },
        )
        runs_path = os.path.join(os.path.dirname(run_dir), "runs.json")
        runs = read_json(runs_path, []) or []
        if rid not in runs:
            write_json(runs_path, sorted(runs + [rid], reverse=True))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default=datetime.date.today().isoformat())
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--only", default="")
    ap.add_argument("--budget", type=float, default=None, help="optional USD cap; no new API job starts past it")
    ap.add_argument("--no-repair", action="store_true", help="first attempts only, no repair rounds")
    a = ap.parse_args()
    run_id = a.run

    load_keys()
    with open(os.path.join(BENCH, "models.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    prompt = build_prompt()
    run_dir = os.path.join(ROOT, "results", run_id)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "prompt.md"), "w", encoding="utf-8") as f:
        f.write(prompt)

    only = [s for s in a.only.split(",") if s]
    models = [m for m in cfg["models"] if not only or any(s in m["slug"] for s in only)]
    write_manifest(run_dir, cfg, models, prompt, a)
    jobs = [Job(m, cfg["providers"][m["provider"]], t, run_dir) for m in models for t in range(1, a.trials + 1)]
    for j in jobs:
        meta = j.snapshot_meta()
        s = meta.get("status")
        if s in ("ok", "failed") and meta.get("first_try_ok") is None:  # from before repair rounds existed
            j.update_meta({"first_try_ok": s == "ok"})
        if s == "ok" or (s == "failed" and (meta.get("repair_stop") or a.no_repair)):
            j.state = s
    status = Status(jobs, run_id)
    spent_lock = threading.Lock()

    def spent() -> float:
        return sum(j.snapshot_meta().get("cost") or 0 for j in jobs)

    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    r = sandbox(None, "sdk", timeout=900, writable_build=True)
    if r.returncode != 0:
        sys.exit(f"building the SDK in the sandbox failed:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")

    def finish(job: Job, status_value: str, state: str | None = None) -> None:
        job.update_meta(
            {
                "status": status_value,
                "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }
        )
        job.state = state or status_value
        job.save()

    def run_one(job: Job) -> None:
        if job.state in ("ok", "failed"):
            return
        try:
            if job.snapshot_meta().get("first_try_ok") is None:  # the first attempt, exactly as specified
                if job.provider["kind"] == "openai" and not os.path.exists(job.path("main.cpp")):
                    with spent_lock:
                        if a.budget is not None and spent() >= a.budget:
                            return finish(job, "budget-skip")
                g = generate(job, prompt)
                if g == "infra-error":
                    return finish(job, g)
                ok = g == "ok" and build(job) and run_app(job)
                job.update_meta({"first_try_ok": ok})
                job.save()
                if ok:
                    return finish(job, "ok")
            if a.no_repair:
                return finish(job, "failed")
            with spent_lock:
                if a.budget is not None and job.provider["kind"] == "openai" and spent() >= a.budget:
                    return finish(job, "budget-skip")
            finish(job, repair(job, prompt, run_dir))
        except InfraError as e:
            job.update_meta({"error": str(e)[:300]})
            finish(job, "infra-error")
        except JOB_ERRORS:
            job.update_meta({"error": traceback.format_exc()[-500:]})
            finish(job, "infra-error")

    pools = {name: cf.ThreadPoolExecutor(p.get("concurrency", 4)) for name, p in cfg["providers"].items()}
    futures = [pools[j.model["provider"]].submit(run_one, j) for j in jobs]  # local jobs stay grouped by model

    stop = threading.Event()

    def ticker() -> None:
        while not stop.is_set():
            status.render(spent())
            write_index(run_dir, jobs, prompt, run_id)
            stop.wait(3)

    ticker_thread = threading.Thread(target=ticker, daemon=True)
    ticker_thread.start()

    def on_int(*_args: object) -> None:
        status.osc(state="idle", app="fluid-bench", title="fluid-sim-bench")
        os._exit(130)

    signal.signal(signal.SIGINT, on_int)

    cf.wait(futures)
    for p in pools.values():
        p.shutdown(wait=True)
    stop.set()
    ticker_thread.join(timeout=5)
    write_index(run_dir, jobs, prompt, run_id)
    status.render(spent(), final=True)


if __name__ == "__main__":
    main()
