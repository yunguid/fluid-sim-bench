#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "[verify] Running cold-start zero-network self-verification..."
python3 tests/verify_smoke.py
