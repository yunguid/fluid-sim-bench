#!/usr/bin/env python3
"""Cold-start, zero-network self-verification smoke harness for fluid-sim-bench."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def verify_cpp_and_web() -> dict[str, object]:
    subprocess.run(
        [
            "clang++",
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fsyntax-only",
            "-Ibench/sdk",
            "-Ithird_party/sokol",
            "-Ithird_party/imgui",
            "bench/sdk/skeleton.cpp",
        ],
        cwd=ROOT,
        check=True,
    )

    em_status = "skipped (em++/emar not installed on host)"
    if shutil.which("em++") and shutil.which("emar"):
        subprocess.run(["make", "-C", "bench/sdk", "clean"], cwd=ROOT, check=True)
        subprocess.run(["make", "-C", "bench/sdk", "skeleton"], cwd=ROOT, check=True)
        skel_dir = ROOT / "build" / "sdk" / "skeleton"
        for req in ("app.js", "app.wasm", "index.html"):
            assert (skel_dir / req).is_file(), f"missing {skel_dir / req}"
        em_status = f"built ({(skel_dir / 'app.wasm').stat().st_size} B wasm)"

    for rel in ("gallery/index.html", "bench/web/shell.html"):
        html = (ROOT / rel).read_text(encoding="utf-8")
        scripts = [s for s in re.findall(r"<script>(.*?)</script>", html, re.DOTALL) if s.strip()]
        assert scripts, f"missing script block in {rel}"
        for s in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as tmp:
                tmp.write(s)
                tmp.flush()
                subprocess.run(["node", "--check", tmp.name], check=True)

    shell_html = (ROOT / "bench" / "web" / "shell.html").read_text(encoding="utf-8")
    assert "window.__bench" in shell_html and "app.js" in shell_html
    return {"cpp_syntax": "ok", "emscripten": em_status, "web_shells": "ok"}


def verify_synthetic_pipeline() -> dict[str, object]:
    bench_run = _load_module("bench_run", "bench/run.py")
    cfg = json.loads((ROOT / "bench" / "models.json").read_text(encoding="utf-8"))
    cfg_errors = bench_run.validate_models_config(cfg)
    assert not cfg_errors, f"models.json invalid: {cfg_errors}"

    prompt = bench_run.build_prompt()
    assert "{{SKELETON}}" not in prompt, "prompt.md still contains {{SKELETON}}"
    assert "#version 300 es" in prompt and "precision highp float;" in prompt

    skel_src = (ROOT / "bench" / "sdk" / "skeleton.cpp").read_text(encoding="utf-8")
    run_id = "2026-12-15-smoke"

    with tempfile.TemporaryDirectory() as td:
        run_dir = Path(td) / "results" / run_id
        run_dir.mkdir(parents=True)

        m_ok = {"slug": "smoke-ok", "provider": "openrouter", "model": "smoke/ok", "effort": "high"}
        m_repair = {"slug": "smoke-repair", "provider": "openrouter", "model": "smoke/repair", "effort": "max"}
        p_openai = cfg["providers"]["openrouter"]

        j_ok = bench_run.Job(m_ok, p_openai, 1, str(run_dir))
        j_rep = bench_run.Job(m_repair, p_openai, 1, str(run_dir))

        half = len(skel_src) // 2
        turn_calls: dict[str, int] = {}

        def fake_request_turn(job, _messages):
            key = job.model["model"]
            turn_calls[key] = turn_calls.get(key, 0) + 1
            n = turn_calls[key]
            if key == "smoke/ok":
                if n == 1:
                    return {
                        "text": f"Here is the code:\n```cpp\n{skel_src[:half]}",
                        "reasoning": "part 1",
                        "finish": "length",
                        "back": {"role": "assistant", "content": "..."},
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "cost": 0.01,
                    }
                return {
                    "text": f"```cpp\n{skel_src[half:]}\n```\n",
                    "reasoning": "part 2",
                    "finish": "stop",
                    "back": {"role": "assistant", "content": "..."},
                    "prompt_tokens": 1500,
                    "completion_tokens": 500,
                    "cost": 0.01,
                }
            # smoke/repair: first try fails build, repair round 1 succeeds
            if n == 1:
                return {
                    "text": '```cpp\n#include "bench.h"\nint broken( { return 0; }\n```',
                    "reasoning": "",
                    "finish": "stop",
                    "back": {"role": "assistant", "content": "..."},
                    "prompt_tokens": 1000,
                    "completion_tokens": 40,
                    "cost": 0.002,
                }
            return {
                "text": f"```cpp\n{skel_src}\n```",
                "reasoning": "",
                "finish": "stop",
                "back": {"role": "assistant", "content": "..."},
                "prompt_tokens": 1200,
                "completion_tokens": 900,
                "cost": 0.008,
            }

        def fake_build(job):
            if job.model["model"] == "smoke/repair" and not isinstance(job, bench_run.Round):
                Path(job.path("build.log")).write_text("main.cpp:2:11: error: expected ')'\n", encoding="utf-8")
                job.update_meta({"build_ok": False, "stage": "build", "error": "error: expected ')'"})
                return False
            Path(job.path("build.log")).write_text("", encoding="utf-8")
            job.update_meta({"build_ok": True, "build_seconds": 1.2, "wasm_bytes": 123456})
            return True

        def fake_run_app(job):
            job.update_meta(
                {
                    "run_ok": True,
                    "startup_seconds": 0.8,
                    "fps_software": 24.5,
                    "console_errors": 0,
                    "validation_errors": 0,
                    "shader_errors": 0,
                    "change_without_input": 4.2,
                    "change_with_input": 12.1,
                }
            )
            return True

        with (
            mock.patch.object(bench_run, "request_turn", side_effect=fake_request_turn),
            mock.patch.object(bench_run, "build", side_effect=fake_build),
            mock.patch.object(bench_run, "run_app", side_effect=fake_run_app),
        ):
            assert bench_run.generate(j_ok, prompt) == "ok"
            assert bench_run.build(j_ok) and bench_run.run_app(j_ok)
            j_ok.update_meta({"status": "ok", "first_try_ok": True})
            j_ok.save()

            assert bench_run.generate(j_rep, prompt) == "ok"
            assert not bench_run.build(j_rep)
            j_rep.update_meta({"first_try_ok": False})
            j_rep.save()
            assert bench_run.repair(j_rep, prompt, str(run_dir)) == "ok"
            j_rep.update_meta({"status": "ok"})
            j_rep.save()

        # First write index with both jobs, then simulate an --only pass with only j_ok
        # and verify j_rep is preserved.
        bench_run.write_index(str(run_dir), [j_ok, j_rep], prompt, run_id)
        bench_run.write_index(str(run_dir), [j_ok], prompt, run_id)

        idx = json.loads((run_dir / "index.json").read_text(encoding="utf-8"))
        runs = json.loads((Path(td) / "results" / "runs.json").read_text(encoding="utf-8"))
        assert not bench_run.validate_index_payload(idx), bench_run.validate_index_payload(idx)
        assert runs == [run_id]
        assert {e["slug"] for e in idx["entries"]} == {"smoke-ok", "smoke-repair"}
        rep_entry = next(e for e in idx["entries"] if e["slug"] == "smoke-repair")
        assert rep_entry["fixed_in"] == 1 and rep_entry["view_dir"] == "smoke-repair/t1/r1"

        gallery_html = (ROOT / "gallery" / "index.html").read_text(encoding="utf-8")
        for key in ("entries", "view_dir", "first_try_ok", "fixed_in", "fps_software", "change_with_input"):
            assert re.search(rf"\b{key}\b", gallery_html), f"gallery missing field {key}"

        return {
            "models_configured": len(cfg["models"]),
            "index_entries": len(idx["entries"]),
            "smoke_ok_turns": j_ok.snapshot_meta()["turns"],
            "smoke_repair_fixed_in": rep_entry["fixed_in"],
        }


def main() -> int:
    cpp_web = verify_cpp_and_web()
    pipe = verify_synthetic_pipeline()
    print(json.dumps({"cpp_and_web": cpp_web, "synthetic_pipeline": pipe, "status": "PASS"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
