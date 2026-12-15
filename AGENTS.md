# `fluid-sim-bench` Agent Instructions

- **Canonical gate**: Run `make check` (`./scripts/check.sh`) before finishing any change; zero active-code suppressions allowed.
- **Cold-start verification**: Run `./scripts/verify.sh` to validate config/prompt/HTML contracts, C++ header/syntax checks (and WebAssembly build when `em++` is available), and zero-network synthetic runner/repair/index verification.
- **Read-only historical/vendored code**: Do not edit `archive/` or `third_party/` (`sokol`, `imgui`) unless explicitly upgrading the SDK.
- **Benchmark rules & sandbox contract**: Keep `bench/sdk/Makefile` (`em++`/`emar`), `bench/web/shell.html`, and `bench/prompt.md` aligned with `bench/RULES.md`.
- **SDLC audit**: Keep `docs/sdlc-audit.md` grounded in concrete paths and counts; promote recurring rules into `pyproject.toml`, `scripts/check.sh`, or `tests/` instead of adding prose here.
