#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SDLC_CHECK="/Users/luke/atlas/projects/.agents/skills/reinvent-sdlc/scripts/check-sdlc.sh"

echo "[check] 1/6 Active-code zero-suppression & SDLC artifact gate..."
"$SDLC_CHECK" --strict .

echo "[check] 2/6 Python bytecode compile check..."
python3 -m py_compile bench/run.py bench/sandbox/job.py tests/test_bench.py tests/verify_smoke.py

echo "[check] 3/6 Ruff lint & format + ty type check..."
uvx --offline ruff check .
uvx --offline ruff format --check .
uvx --offline ty check

echo "[check] 4/6 HTML inline JS syntax check (node --check)..."
python3 - <<'PY'
import re
import subprocess
import tempfile

for path in ("gallery/index.html", "bench/web/shell.html"):
    with open(path, encoding="utf-8") as f:
        html = f.read()
    scripts = [s for s in re.findall(r"<script>(.*?)</script>", html, re.DOTALL) if s.strip()]
    assert scripts, f"expected inline <script> in {path}"
    for s in scripts:
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as tmp:
            tmp.write(s)
            tmp.flush()
            subprocess.run(["node", "--check", tmp.name], check=True)
    print(f"  {path} inline JS syntax OK ({len(scripts)} script block)")
PY

echo "[check] 5/6 C++17 strict syntax check (and WebAssembly SDK build if em++ is installed)..."
clang++ -std=c++17 -Wall -Wextra -Werror -fsyntax-only \
  -Ibench/sdk -Ithird_party/sokol -Ithird_party/imgui bench/sdk/skeleton.cpp
if command -v em++ >/dev/null 2>&1 && command -v emar >/dev/null 2>&1; then
  make -C bench/sdk skeleton
else
  echo "  note: em++/emar not installed on host; skipped WebAssembly link"
fi

echo "[check] 6/6 Unit, property & state-machine tests..."
python3 -m unittest discover -s tests -v
uvx --offline pytest -q
