#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

MODE="--fast"
if [[ $# -gt 0 ]]; then
  MODE="$1"
fi

usage() {
  cat <<'EOF'
Usage: ./scripts/verify.sh [--fast | --full | --help]

Modes:
  --fast  (default) Repo invariants + core API pytest + frontend typecheck/lint/vitest
  --full  Full backend pytest + frontend typecheck/lint/vitest/build + fullstack Playwright E2E
EOF
}

case "$MODE" in
  --fast|--full) ;;
  -h|--help)
    usage
    exit 0
    ;;
  *)
    echo "[verify] Unknown option: $MODE" >&2
    usage >&2
    exit 2
    ;;
esac

# 1. Resolve Python virtualenv
VENV_PY="$REPO_ROOT/.venv/bin/python"
VENV_PYTEST="$REPO_ROOT/.venv/bin/pytest"
VENV_RUFF="$REPO_ROOT/.venv/bin/ruff"
if [[ ! -x "$VENV_PY" || ! -x "$VENV_PYTEST" || ! -x "$VENV_RUFF" ]]; then
  echo "[verify] Missing .venv tools (expected pytest & ruff in .venv/bin). Run 'uv sync' first." >&2
  exit 1
fi

# 2. Ensure Node >= 24 on PATH (auto-detect nvm v24* if current node is missing or < 24)
node_major() {
  if command -v node >/dev/null 2>&1; then
    node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0
  else
    echo 0
  fi
}

if (( $(node_major) < 24 )); then
  NVM_NODE_BIN="$(ls -d "$HOME"/.nvm/versions/node/v24*/bin 2>/dev/null | sort -V | tail -n 1 || true)"
  if [[ -n "$NVM_NODE_BIN" && -x "$NVM_NODE_BIN/node" ]]; then
    export PATH="$NVM_NODE_BIN:$PATH"
  fi
fi

if (( $(node_major) < 24 )); then
  echo "[verify] Node >= 24 is required (found $(node -v 2>/dev/null || echo 'none'))." >&2
  exit 1
fi

echo "[verify] Mode: $MODE | Python: $($VENV_PY --version) | Node: $(node -v)"

if [[ "$MODE" == "--fast" ]]; then
  echo "[verify] 1/5 Backend ruff static check..."
  "$VENV_RUFF" check src tests

  echo "[verify] 2/5 Backend invariants & core contract tests..."
  "$VENV_PYTEST" -q \
    tests/test_repo_invariants.py \
    tests/test_front_decision_freshness.py \
    tests/test_etf_pool_overview.py

  echo "[verify] 3/5 Frontend typecheck..."
  (cd frontend && npm run typecheck)

  echo "[verify] 4/5 Frontend eslint..."
  (cd frontend && npm run lint)

  echo "[verify] 5/5 Frontend unit tests (vitest)..."
  (cd frontend && npm test)
else
  echo "[verify] 1/7 Backend ruff static check..."
  "$VENV_RUFF" check src tests

  echo "[verify] 2/7 Full backend pytest suite (includes OpenAPI & architecture invariants)..."
  "$VENV_PYTEST" -q

  echo "[verify] 3/7 Frontend typecheck..."
  (cd frontend && npm run typecheck)

  echo "[verify] 4/7 Frontend eslint..."
  (cd frontend && npm run lint)

  echo "[verify] 5/7 Frontend unit tests (vitest)..."
  (cd frontend && npm test)

  echo "[verify] 6/7 Frontend production build..."
  (cd frontend && npm run build)

  echo "[verify] 7/7 Fullstack Playwright E2E..."
  (cd frontend && npm run test:e2e:fullstack)
fi

echo "[verify] PASS ($MODE)"
