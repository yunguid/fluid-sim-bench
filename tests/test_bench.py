"""Focused property and state-machine tests for fluid-sim-bench."""

from __future__ import annotations

import concurrent.futures as cf
import importlib.util
import json
import random
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bench_run = _load_module("bench_run", "bench/run.py")
sandbox_job = _load_module("sandbox_job", "bench/sandbox/job.py")


class ExtractCodeAndStitchPropertyTests(unittest.TestCase):
    """PRNG property tests & fence-parser regression tests."""

    def test_extract_code_prefers_cpp_then_bare_and_sokol_marker(self) -> None:
        rng = random.Random(20261215)
        tags = ["", "cpp", "c++", "cc", "cxx", "C++", "bash", "python", "json"]
        cpp_tags = {"cpp", "c++", "cc", "cxx", "C++"}
        for _ in range(250):
            blocks: list[tuple[str, str, bool]] = []
            parts: list[str] = ["Here is an explanation with inline ```not_a_fence``` prose.\n"]
            n_blocks = rng.randint(0, 5)
            for idx in range(n_blocks):
                tag = rng.choice(tags)
                is_empty = rng.random() < 0.25
                if is_empty:
                    body = rng.choice(["", "   \n  \t \n", "\n\n"])
                    has_marker = False
                else:
                    has_marker = rng.random() < 0.5
                    marker = rng.choice(['#include "bench.h"\n', "sapp_desc sokol_main(int, char**) {}\n"])
                    filler = f"// block {idx}\n" + ("int x = 1;\n" * rng.randint(1, 15))
                    body = (marker if has_marker else "") + filler
                blocks.append((tag, body, has_marker))
                sep = "\r\n" if rng.random() < 0.3 else "\n"
                parts.append(f"```{tag}{sep}{body}```{sep}Trailing prose.{sep}")

            text = "".join(parts)
            extracted = bench_run.extract_code(text)

            cpp_non_empty = [(b.replace("\r\n", "\n"), m) for t, b, m in blocks if t in cpp_tags and b.strip()]
            bare_non_empty = [(b.replace("\r\n", "\n"), m) for t, b, m in blocks if t == "" and b.strip()]
            tier = cpp_non_empty or bare_non_empty

            if not tier:
                self.assertIsNone(extracted)
            else:
                self.assertIsNotNone(extracted)
                assert extracted is not None
                self.assertTrue(extracted.strip())
                preferred = [b for b, m in tier if m]
                pool = preferred or [b for b, _ in tier]
                self.assertIn(extracted, pool)
                self.assertEqual(len(extracted), max(len(b) for b in pool))

    def test_preceding_non_cpp_fence_does_not_corrupt_extraction(self) -> None:
        resp = (
            "First build it:\n"
            "```bash\n"
            "make -C bench/sdk\n"
            "```\n"
            "Code:\n"
            "```cpp\n"
            '#include "bench.h"\n'
            "sapp_desc sokol_main(int, char**) { return {}; }\n"
            "```\n"
        )
        extracted = bench_run.extract_code(resp)
        assert extracted is not None
        self.assertIn('#include "bench.h"', extracted)
        self.assertNotIn("Code:", extracted)
        self.assertNotIn("make -C", extracted)

    def test_preceding_non_cpp_fence_falls_back_to_bare_block(self) -> None:
        resp = (
            "```bash\n"
            "echo run\n"
            "```\n"
            "Code:\n"
            "```\n"
            '#include "bench.h"\n'
            "sapp_desc sokol_main(int, char**) { return {}; }\n"
            "```\n"
        )
        extracted = bench_run.extract_code(resp)
        assert extracted is not None
        self.assertIn('#include "bench.h"', extracted)
        self.assertNotIn("Code:", extracted)

    def test_inner_backticks_in_four_backtick_fence_handled_cleanly(self) -> None:
        resp = (
            "````cpp\n"
            '#include "bench.h"\n'
            "// comment mentioning ```inner```\n"
            'const char* doc = R"(\n'
            "```\n"
            "hello\n"
            "```\n"
            ')";\n'
            "sapp_desc sokol_main(int, char**) { return {}; }\n"
            "````\n"
        )
        extracted = bench_run.extract_code(resp)
        assert extracted is not None
        self.assertIn("sokol_main", extracted)
        self.assertIn("```inner```", extracted)

    def test_only_non_cpp_fence_returns_none(self) -> None:
        self.assertIsNone(bench_run.extract_code("```bash\necho hi\n```\n"))

    def test_unclosed_fence_returns_none(self) -> None:
        truncated = 'Thinking...\n```cpp\n#include "bench.h"\nint main() {\n'
        self.assertIsNone(bench_run.extract_code(truncated))

    def test_stitch_drops_reopened_mid_code_fence_and_preserves_code(self) -> None:
        rng = random.Random(77)
        for _ in range(100):
            tag = rng.choice(["cpp", "c++", "cc", "cxx", ""])
            p1 = '```cpp\n#include "bench.h"\nint f() {\n'
            p2 = f"  ```{tag}\n    return 42;\n}}\n```\n"
            stitched = bench_run.stitch([p1, p2])
            extracted = bench_run.extract_code(stitched)
            assert extracted is not None
            self.assertIn("return 42;", extracted)
            self.assertNotIn("```", extracted)


class DragPathInvariantTests(unittest.TestCase):
    """Geometric invariants for the sandbox browser mouse drag path."""

    def test_drag_path_stays_in_window_and_outside_imgui_panel(self) -> None:
        pts = sandbox_job.drag_path()
        self.assertEqual(len(pts), 61)
        for x, y in pts:
            self.assertGreaterEqual(x, 0.0)
            self.assertLess(x, float(sandbox_job.W))
            self.assertGreaterEqual(y, 0.0)
            self.assertLess(y, float(sandbox_job.H))
            self.assertFalse(x < 350.0 and y < 200.0, f"point {(x, y)} overlaps top-left ImGui zone")


class JobAndRepairStateMachineTests(unittest.TestCase):
    """Resumability, continuation, repair loop, concurrency, and index invariants."""

    def setUp(self) -> None:
        self.model = {"slug": "test-model", "provider": "openrouter", "model": "test/model", "effort": "high"}
        self.provider = {
            "kind": "openai",
            "base_url": "https://example.invalid/v1",
            "key_env": "TEST_KEY",
        }

    def test_generate_resumes_when_main_cpp_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job = bench_run.Job(self.model, self.provider, 1, td)
            Path(job.path("main.cpp")).write_text("int sokol_main() { return 0; }\n", encoding="utf-8")
            with mock.patch.object(bench_run, "request_turn", side_effect=AssertionError("must not call API")):
                self.assertEqual(bench_run.generate(job, "prompt"), "ok")

    def test_generate_clears_stale_failure_meta_and_continues_on_length(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job = bench_run.Job(self.model, self.provider, 1, td)
            job.update_meta({"stage": "build", "error": "old", "build_ok": False, "run_ok": False})
            job.save()

            turns = [
                {
                    "text": '```cpp\n#include "bench.h"\n',
                    "reasoning": "step1",
                    "finish": "length",
                    "back": {"role": "assistant", "content": "..."},
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "cost": 0.01,
                },
                {
                    "text": "```cpp\nsapp_desc sokol_main(int, char**) { return {}; }\n```",
                    "reasoning": "step2",
                    "finish": "stop",
                    "back": {"role": "assistant", "content": "..."},
                    "prompt_tokens": 15,
                    "completion_tokens": 6,
                    "cost": 0.02,
                },
            ]
            with mock.patch.object(bench_run, "request_turn", side_effect=turns):
                res = bench_run.generate(job, "prompt")

            self.assertEqual(res, "ok")
            meta = job.snapshot_meta()
            for cleared in ("stage", "error", "build_ok", "run_ok"):
                self.assertNotIn(cleared, meta)
            self.assertEqual(meta["turns"], 2)
            self.assertAlmostEqual(meta["cost"], 0.03)

    def test_generate_stops_when_no_progress_continuations_hit_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job = bench_run.Job(self.model, self.provider, 1, td)
            empty_turn = {
                "text": "",
                "reasoning": "",
                "finish": "length",
                "back": {"role": "assistant", "content": ""},
                "prompt_tokens": 10,
                "completion_tokens": 0,
                "cost": 0.0,
            }
            with mock.patch.object(bench_run, "request_turn", return_value=empty_turn):
                res = bench_run.generate(job, "prompt")
            self.assertEqual(res, "failed")
            self.assertIn("stuck", job.snapshot_meta()["error"])

    def test_repair_stops_on_identical_code_and_same_error_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / "2026-12-15"
            run_dir.mkdir()
            job = bench_run.Job(self.model, self.provider, 1, str(run_dir))
            Path(job.path("main.cpp")).write_text("int a() { return 1; }\n", encoding="utf-8")
            Path(job.path("build.log")).write_text("line 1: error: boom\n", encoding="utf-8")
            job.update_meta({"stage": "build", "error": "error: boom", "build_ok": False, "cost": 0.01})

            same_code = {
                "text": "```cpp\nint a() { return 1; }\n```",
                "reasoning": "",
                "finish": "stop",
                "back": {"role": "assistant", "content": "..."},
                "cost": 0.01,
            }
            with mock.patch.object(bench_run, "request_turn", return_value=same_code):
                self.assertEqual(bench_run.repair(job, "prompt", str(run_dir)), "failed")
            self.assertIn("identical", job.snapshot_meta()["repair_stop"])

            # Distinct code each round, but identical normalized compiler error 3 times total
            job2 = bench_run.Job(
                {"slug": "test-model-2", "provider": "openrouter", "model": "test/model"},
                self.provider,
                1,
                str(run_dir),
            )
            Path(job2.path("main.cpp")).write_text("int x0 = ;", encoding="utf-8")
            Path(job2.path("build.log")).write_text("main.cpp:1: error: bad syntax\n", encoding="utf-8")
            job2.update_meta({"stage": "build", "error": "main.cpp:1: error: bad syntax", "build_ok": False})

            counter = {"n": 0}

            def next_turn(_job, _msgs):
                counter["n"] += 1
                return {
                    "text": f"```cpp\nint x{counter['n']} = ;\n```",
                    "reasoning": "",
                    "finish": "stop",
                    "back": {"role": "assistant", "content": "..."},
                    "cost": 0.01,
                }

            def fake_build(r):
                Path(r.path("build.log")).write_text(
                    f"main.cpp:{counter['n'] + 10}: error: bad syntax\n",
                    encoding="utf-8",
                )
                r.update_meta({"stage": "build", "error": f"main.cpp:{counter['n'] + 10}: error: bad syntax"})
                return False

            with (
                mock.patch.object(bench_run, "request_turn", side_effect=next_turn),
                mock.patch.object(bench_run, "build", side_effect=fake_build),
            ):
                self.assertEqual(bench_run.repair(job2, "prompt", str(run_dir)), "failed")
            self.assertEqual(job2.snapshot_meta()["repair_rounds"], 2)
            self.assertIn("3 times", job2.snapshot_meta()["repair_stop"])

    def test_write_index_preserves_unselected_entries_and_runs_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            results_root = Path(td)
            run_a = results_root / "2026-12-14a"
            run_b = results_root / "2026-12-15b"
            run_a.mkdir()
            run_b.mkdir()

            m2 = {"slug": "other-model", "provider": "ollama", "model": "other:7b"}
            j1 = bench_run.Job(self.model, self.provider, 1, str(run_a))
            j2 = bench_run.Job(m2, {"kind": "ollama", "base_url": "http://localhost:11434"}, 1, str(run_a))
            j1.update_meta({"status": "ok"})
            j2.update_meta({"status": "failed"})

            bench_run.write_index(str(run_a), [j1, j2], "prompt text", "2026-12-14a")
            bench_run.write_index(str(run_a), [j1], "prompt text", "2026-12-14a")
            bench_run.write_index(str(run_b), [j1], "prompt text", "2026-12-15b")

            runs = json.loads((results_root / "runs.json").read_text(encoding="utf-8"))
            self.assertEqual(runs, ["2026-12-15b", "2026-12-14a"])
            idx = json.loads((run_a / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(bench_run.validate_index_payload(idx), [])
            self.assertEqual({e["slug"] for e in idx["entries"]}, {"test-model", "other-model"})

    def test_concurrent_write_json_save_and_write_index_are_race_free(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / "results" / "2026-12-15-race"
            run_dir.mkdir(parents=True)
            jobs = [bench_run.Job(self.model, self.provider, t, str(run_dir)) for t in range(1, 5)]

            def worker(idx: int) -> None:
                job = jobs[idx % len(jobs)]
                for step in range(25):
                    job.update_meta({"cost": round(step * 0.01, 2), "lines": step + 1})
                    job.save()
                    bench_run.write_index(str(run_dir), jobs, "prompt", "2026-12-15-race")

            with cf.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(worker, i) for i in range(4)]
                for fut in futs:
                    fut.result()

            idx = json.loads((run_dir / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(bench_run.validate_index_payload(idx), [])
            for job in jobs:
                meta = json.loads(Path(job.meta_path).read_text(encoding="utf-8"))
                self.assertEqual(meta["lines"], 25)

    def test_write_json_rejects_nan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "bad.json"
            with self.assertRaises(ValueError):
                bench_run.write_json(str(target), {"cost": float("nan")})
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(td).iterdir()), [])


class ValidationSchemaTests(unittest.TestCase):
    """Negative tests for validate_models_config and validate_index_payload."""

    def test_validate_models_config_rejects_malformed_inputs(self) -> None:
        self.assertTrue(bench_run.validate_models_config(["not", "a", "dict"]))
        self.assertTrue(bench_run.validate_models_config("not-a-dict"))
        bad_cfg = {
            "providers": {
                "openai_no_key": {
                    "kind": "openai",
                    "base_url": "https://api.example.com",
                    "concurrency": True,
                },
            },
            "models": [{"slug": "m1", "provider": "openai_no_key", "model": "gpt-test", "max_tokens": False}],
        }
        errs = bench_run.validate_models_config(bad_cfg)
        joined = "\n".join(errs)
        self.assertIn("key_env", joined)
        self.assertIn("concurrency", joined)
        self.assertIn("max_tokens", joined)

    def test_validate_index_payload_rejects_malformed_inputs(self) -> None:
        self.assertTrue(bench_run.validate_index_payload([]))
        self.assertTrue(bench_run.validate_index_payload(None))
        bad_idx = {
            "run": "2026-12-15",
            "updated": "2026-12-15T10:00:00",
            "prompt": 123,
            "entries": [
                {
                    "slug": "m1",
                    "model": "x/y",
                    "provider": "openrouter",
                    "trial": -1,
                    "dir": "m1/t-1",
                    "cost": float("nan"),
                    "lines": True,
                    "first_try_ok": "yes",
                },
                {
                    "slug": "m2",
                    "model": "x/z",
                    "provider": "openrouter",
                    "trial": True,
                    "dir": "m2/t1",
                    "cost": False,
                },
            ],
        }
        errs = bench_run.validate_index_payload(bad_idx)
        joined = "\n".join(errs)
        self.assertIn("index.prompt", joined)
        self.assertIn("trial", joined)
        self.assertIn("cost", joined)
        self.assertIn("lines", joined)
        self.assertIn("first_try_ok", joined)


class RepoContractTests(unittest.TestCase):
    """Static contracts across models.json, prompt.md, and HTML pages."""

    def test_models_json_valid(self) -> None:
        cfg = json.loads((ROOT / "bench" / "models.json").read_text(encoding="utf-8"))
        self.assertEqual(bench_run.validate_models_config(cfg), [])

    def test_prompt_expands_skeleton_cleanly(self) -> None:
        prompt = bench_run.build_prompt()
        self.assertNotIn("{{SKELETON}}", prompt)
        self.assertIn("sokol_main", prompt)
        self.assertIn("#version 300 es", prompt)

    def test_html_inline_js_syntax(self) -> None:
        for rel in ("gallery/index.html", "bench/web/shell.html"):
            html = (ROOT / rel).read_text(encoding="utf-8")
            scripts = [s for s in re.findall(r"<script>(.*?)</script>", html, re.DOTALL) if s.strip()]
            self.assertTrue(scripts, f"no inline script found in {rel}")
            for s in scripts:
                with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as tmp:
                    tmp.write(s)
                    tmp.flush()
                    res = subprocess.run(["node", "--check", tmp.name], capture_output=True, text=True, check=False)
                    self.assertEqual(res.returncode, 0, f"{rel}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
