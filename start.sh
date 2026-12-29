#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

DEV_MODE=false
NO_BOT=false
NO_DOCKER=false
SKIP_MIGRATE=false
API_PORT=8000
WEB_PORT=3000

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dev) DEV_MODE=true; shift ;;
    --no-bot) NO_BOT=true; shift ;;
    --no-docker) NO_DOCKER=true; shift ;;
    --skip-migrate) SKIP_MIGRATE=true; shift ;;
    --api-port) API_PORT="$2"; shift 2 ;;
    --web-port) WEB_PORT="$2"; shift 2 ;;
    -h|--help)
      cat <<EOF
Usage: ./start.sh [options]
  --dev             Run Next.js frontend in dev mode (hot reload)
  --no-bot          Skip starting Telegram HITL bot
  --no-docker       Do not start Docker Postgres/Redis automatically
  --skip-migrate    Skip alembic upgrade head
  --api-port PORT   FastAPI port (default: 8000)
  --web-port PORT   Next.js port (default: 3000)
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if [[ ! -f ".env" && -f ".env.example" ]]; then
  cp .env.example .env
  echo "[start.sh] Created .env from .env.example"
fi

# Resolve Python virtualenv (Linux/macOS or Windows Git Bash)
if [[ -x ".venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
elif [[ -x ".venv/Scripts/python.exe" ]]; then
  PYTHON_BIN="$ROOT_DIR/.venv/Scripts/python.exe"
else
  PYTHON_BIN="$(command -v python3 || command -v python)"
fi

if [[ -z "${PYTHON_BIN:-}" ]]; then
  echo "[start.sh] Python not found. Create .venv and install dependencies first." >&2
  exit 1
fi

# Load simple KEY=VALUE lines from .env safely
if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env || true
  set +a
fi
API_HOST="${API_HOST:-127.0.0.1}"

read -r PG_HOST PG_PORT REDIS_HOST REDIS_PORT < <("$PYTHON_BIN" - <<'PY'
from urllib.parse import urlparse
import os

def parse(dsn, dh, dp):
    if "://" in dsn:
        s, rest = dsn.split("://", 1)
        if "+" in s:
            dsn = f"{s.split('+', 1)[0]}://{rest}"
    u = urlparse(dsn)
    return u.hostname or dh, u.port or dp

ph, pp = parse(os.getenv("DATABASE_URL", "postgresql://localhost:5432"), "localhost", 5432)
rh, rp = parse(os.getenv("REDIS_URL", "redis://localhost:6379/0"), "localhost", 6379)
print(ph, pp, rh, rp)
PY
)

tcp_ready() {
  "$PYTHON_BIN" -c "import socket, sys; s = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=1.0); s.close()" "$1" "$2" >/dev/null 2>&1
}

echo "[start.sh] Checking PostgreSQL ($PG_HOST:$PG_PORT) and Redis ($REDIS_HOST:$REDIS_PORT)..."
if ! tcp_ready "$PG_HOST" "$PG_PORT" || ! tcp_ready "$REDIS_HOST" "$REDIS_PORT"; then
  if [[ "$NO_DOCKER" == "true" ]]; then
    echo "[start.sh] Postgres ($PG_HOST:$PG_PORT) or Redis ($REDIS_HOST:$REDIS_PORT) is not reachable." >&2
    exit 1
  fi
  if command -v docker >/dev/null 2>&1; then
    echo "[start.sh] Database services are unavailable; checking Docker..."
    if ! "$PYTHON_BIN" -c '
import subprocess
import sys
try:
    result = subprocess.run(
        ["docker", "info"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)
'; then
      echo "[start.sh] Docker Engine is not responding. Start Docker Desktop, then rerun start.sh." >&2
      exit 1
    fi
    NAMES="$(docker ps -a --format '{{.Names}}')"
    if ! tcp_ready "$PG_HOST" "$PG_PORT" && grep -qx "social-pgvector" <<<"$NAMES"; then
      echo "[start.sh] Starting existing container: social-pgvector"
      docker start social-pgvector >/dev/null
    fi
    REDIS_CONT="$(grep -i 'redis' <<<"$NAMES" | head -n 1 || true)"
    if ! tcp_ready "$REDIS_HOST" "$REDIS_PORT" && [[ -n "$REDIS_CONT" ]]; then
      echo "[start.sh] Starting existing container: $REDIS_CONT"
      docker start "$REDIS_CONT" >/dev/null
    fi
    if ! tcp_ready "$PG_HOST" "$PG_PORT" || ! tcp_ready "$REDIS_HOST" "$REDIS_PORT"; then
      echo "[start.sh] Running docker compose up -d postgres redis"
      docker compose up -d postgres redis
    fi
    for _ in $(seq 1 30); do
      if tcp_ready "$PG_HOST" "$PG_PORT" && tcp_ready "$REDIS_HOST" "$REDIS_PORT"; then
        break
      fi
      sleep 1
    done
  fi
fi

if [[ "$SKIP_MIGRATE" != "true" ]]; then
  echo "[start.sh] Running Alembic migrations..."
  "$PYTHON_BIN" -m alembic upgrade head
fi

if [[ -d "$ROOT_DIR/web" ]]; then
  if [[ ! -d "$ROOT_DIR/web/node_modules" ]]; then
    echo "[start.sh] Installing frontend npm dependencies..."
    (cd "$ROOT_DIR/web" && npm install)
  fi
  if [[ "$DEV_MODE" != "true" && ! -f "$ROOT_DIR/web/.next/BUILD_ID" ]]; then
    echo "[start.sh] Building Next.js production frontend..."
    (cd "$ROOT_DIR/web" && npm run build)
  fi
fi

PIDS=()
cleanup() {
  echo ""
  echo "[start.sh] Stopping all backend and frontend services..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "[start.sh] Starting FastAPI backend on $API_HOST:$API_PORT ..."
UVICORN_PROXY_ARGS=()
if [[ -n "${FORWARDED_ALLOW_IPS:-}" && "${FORWARDED_ALLOW_IPS}" != "127.0.0.1" ]]; then
  UVICORN_PROXY_ARGS=(--proxy-headers --forwarded-allow-ips "$FORWARDED_ALLOW_IPS")
fi
"$PYTHON_BIN" -m uvicorn src.api.main:app --host "$API_HOST" --port "$API_PORT" "${UVICORN_PROXY_ARGS[@]}" 2>&1 | sed -u 's/^/[api] /' &
PIDS+=($!)

echo "[start.sh] Starting ARQ background worker ..."
"$PYTHON_BIN" -m arq src.workers.tasks.WorkerSettings 2>&1 | sed -u 's/^/[worker] /' &
PIDS+=($!)

if [[ "$NO_BOT" != "true" && -n "${TELEGRAM_BOT_TOKEN:-}" ]]; then
  echo "[start.sh] Starting Telegram HITL bot ..."
  "$PYTHON_BIN" -m src.api.telegram_bot 2>&1 | sed -u 's/^/[bot] /' &
  PIDS+=($!)
fi

if [[ -d "$ROOT_DIR/web" ]]; then
  export BACKEND_API_URL="http://127.0.0.1:$API_PORT"
  WEB_CMD="start"
  if [[ "$DEV_MODE" == "true" ]]; then
    WEB_CMD="dev"
  fi
  echo "[start.sh] Starting Next.js frontend on http://localhost:$WEB_PORT ..."
  (cd "$ROOT_DIR/web" && npm run "$WEB_CMD" -- --port "$WEB_PORT") 2>&1 | sed -u 's/^/[web] /' &
  PIDS+=($!)
fi

echo ""
echo "[start.sh] Whole stack is running:"
echo "  Frontend UI : http://localhost:$WEB_PORT"
echo "  Backend API : http://localhost:$API_PORT/docs"
echo "Press Ctrl+C to stop everything."
echo ""

wait
