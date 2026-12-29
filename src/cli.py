"""Unified CLI and single-command launcher for the Social Agent platform."""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent


def _parse_host_port(url: str, default_host: str, default_port: int) -> tuple[str, int]:
    """Extract (host, port) from a database or Redis DSN."""
    # Strip SQLAlchemy driver suffix like postgresql+asyncpg:// -> postgresql://
    normalized = url
    if "://" in url:
        scheme, rest = url.split("://", 1)
        if "+" in scheme:
            normalized = f"{scheme.split('+', 1)[0]}://{rest}"
    parsed = urlparse(normalized)
    return parsed.hostname or default_host, parsed.port or default_port


def _tcp_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_for_port(host: str, port: int, label: str, timeout_s: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _tcp_open(host, port, timeout=1.0):
            return True
        time.sleep(0.75)
    print(f"[cli] Timed out waiting for {label} on {host}:{port}", file=sys.stderr)
    return False


def _resolve_python_bin() -> str:
    win_venv = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    if win_venv.exists():
        return str(win_venv)
    unix_venv = ROOT_DIR / ".venv" / "bin" / "python"
    if unix_venv.exists():
        return str(unix_venv)
    return sys.executable


def _resolve_npm_bin() -> str:
    for candidate in ("npm.cmd", "npm"):
        found = shutil.which(candidate)
        if found:
            return found
    return "npm"


def _ensure_env_file() -> None:
    env_file = ROOT_DIR / ".env"
    example_file = ROOT_DIR / ".env.example"
    if not env_file.exists() and example_file.exists():
        shutil.copyfile(example_file, env_file)
        print("[cli] Created .env from .env.example (fill keys before live publishing).")


def _ensure_infra(no_docker: bool) -> bool:
    from src.core.config import get_settings

    settings = get_settings()
    pg_host, pg_port = _parse_host_port(settings.database_url, "localhost", 5432)
    redis_host, redis_port = _parse_host_port(settings.redis_url, "localhost", 6379)

    pg_ready = _tcp_open(pg_host, pg_port)
    redis_ready = _tcp_open(redis_host, redis_port)
    if pg_ready and redis_ready:
        return True

    if no_docker:
        if not pg_ready:
            print(f"[cli] PostgreSQL not reachable on {pg_host}:{pg_port}", file=sys.stderr)
        if not redis_ready:
            print(f"[cli] Redis not reachable on {redis_host}:{redis_port}", file=sys.stderr)
        return False

    docker_bin = shutil.which("docker")
    if not docker_bin:
        print("[cli] Docker not found in PATH; start PostgreSQL and Redis manually.", file=sys.stderr)
        return False

    # Try starting existing named containers first if present, else fall back to docker compose
    ps_res = subprocess.run(
        [docker_bin, "ps", "-a", "--format", "{{.Names}}"],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    existing_names = {line.strip() for line in ps_res.stdout.splitlines() if line.strip()}
    if not pg_ready and "social-pgvector" in existing_names:
        print("[cli] Starting Docker container: social-pgvector")
        subprocess.run([docker_bin, "start", "social-pgvector"], cwd=ROOT_DIR, check=False)
    if not redis_ready:
        redis_candidates = [n for n in existing_names if "redis" in n.lower()]
        if redis_candidates:
            print(f"[cli] Starting Docker container: {redis_candidates[0]}")
            subprocess.run([docker_bin, "start", redis_candidates[0]], cwd=ROOT_DIR, check=False)

    if not _tcp_open(pg_host, pg_port) or not _tcp_open(redis_host, redis_port):
        services_to_start: list[str] = []
        if not _tcp_open(pg_host, pg_port):
            services_to_start.append("postgres")
        if not _tcp_open(redis_host, redis_port):
            services_to_start.append("redis")
        if services_to_start:
            print(f"[cli] Running docker compose up -d {' '.join(services_to_start)}")
            subprocess.run(
                [docker_bin, "compose", "up", "-d", *services_to_start],
                cwd=ROOT_DIR,
                check=False,
            )

    ok_pg = _tcp_open(pg_host, pg_port) or _wait_for_port(pg_host, pg_port, "PostgreSQL")
    ok_redis = _tcp_open(redis_host, redis_port) or _wait_for_port(redis_host, redis_port, "Redis")
    return ok_pg and ok_redis


def _run_migrations(python_bin: str) -> bool:
    print("[cli] Applying database migrations (alembic upgrade head)...")
    res = subprocess.run([python_bin, "-m", "alembic", "upgrade", "head"], cwd=ROOT_DIR, check=False)
    return res.returncode == 0


def _stream_output(label: str, proc: subprocess.Popen[str]) -> None:
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            sys.stdout.write(f"[{label}] {line}")
            sys.stdout.flush()
    except Exception:
        pass


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            proc.terminate()
            proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _cmd_start(args: argparse.Namespace) -> int:
    _ensure_env_file()
    from src.core.config import get_settings

    settings = get_settings()
    python_bin = _resolve_python_bin()
    npm_bin = _resolve_npm_bin()

    if not _ensure_infra(no_docker=args.no_docker):
        return 1

    if not args.skip_migrate and not _run_migrations(python_bin):
        print("[cli] Database migration failed.", file=sys.stderr)
        return 1

    web_dir = ROOT_DIR / "web"
    if not args.dev and web_dir.exists() and not (web_dir / ".next" / "BUILD_ID").exists():
        print("[cli] Building Next.js production bundle (web/.next missing)...")
        build_res = subprocess.run([npm_bin, "run", "build"], cwd=web_dir, check=False)
        if build_res.returncode != 0:
            print("[cli] Frontend build failed.", file=sys.stderr)
            return 1

    child_env = os.environ.copy()
    child_env["BACKEND_API_URL"] = f"http://127.0.0.1:{args.api_port}"

    api_cmd = [
        python_bin,
        "-m",
        "uvicorn",
        "src.api.main:app",
        "--host",
        settings.api_host,
        "--port",
        str(args.api_port),
    ]
    if settings.trusted_proxies:
        api_cmd.extend(["--proxy-headers", "--forwarded-allow-ips", ",".join(settings.trusted_proxies)])

    specs: list[tuple[str, list[str], Path]] = [
        ("api", api_cmd, ROOT_DIR),
        (
            "worker",
            [python_bin, "-m", "arq", "src.workers.tasks.WorkerSettings"],
            ROOT_DIR,
        ),
    ]

    if not args.no_bot and settings.telegram_bot_token:
        specs.append(("bot", [python_bin, "-m", "src.api.telegram_bot"], ROOT_DIR))
    elif not args.no_bot:
        print("[cli] TELEGRAM_BOT_TOKEN is empty; skipping Telegram bot daemon.")

    if web_dir.exists():
        web_script = "dev" if args.dev else "start"
        specs.append(
            ("web", [npm_bin, "run", web_script, "--", "--port", str(args.web_port)], web_dir)
        )

    procs: list[tuple[str, subprocess.Popen[str]]] = []
    threads: list[threading.Thread] = []
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        for label, cmd, cwd in specs:
            print(f"[cli] Starting {label}: {' '.join(cmd)}")
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            procs.append((label, proc))
            t = threading.Thread(target=_stream_output, args=(label, proc), daemon=True)
            t.start()
            threads.append(t)

        print(
            f"\n[cli] All services launched!\n"
            f"  Web UI : http://localhost:{args.web_port}\n"
            f"  API    : http://localhost:{args.api_port}/docs\n"
            f"Press Ctrl+C to stop all services.\n"
        )

        while not stop_event.is_set():
            for label, proc in procs:
                code = proc.poll()
                if code is not None:
                    print(f"[cli] Process '{label}' exited with code {code}; shutting down.", file=sys.stderr)
                    stop_event.set()
                    return code if code != 0 else 1
            time.sleep(0.5)
    finally:
        print("\n[cli] Stopping all services...")
        for _, proc in reversed(procs):
            _terminate_process_tree(proc)
        for t in threads:
            t.join(timeout=2)

    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from src.core.config import get_settings

    settings = get_settings()
    pg_host, pg_port = _parse_host_port(settings.database_url, "localhost", 5432)
    redis_host, redis_port = _parse_host_port(settings.redis_url, "localhost", 6379)

    checks = [
        ("PostgreSQL", _tcp_open(pg_host, pg_port), f"{pg_host}:{pg_port}"),
        ("Redis", _tcp_open(redis_host, redis_port), f"{redis_host}:{redis_port}"),
    ]

    api_ok = False
    try:
        r = httpx.get(f"http://127.0.0.1:{args.api_port}/health", timeout=2.0)
        api_ok = r.status_code == 200
    except Exception:
        pass
    checks.append(("FastAPI API", api_ok, f"http://127.0.0.1:{args.api_port}/health"))

    web_ok = False
    try:
        r = httpx.get(f"http://127.0.0.1:{args.web_port}", timeout=2.0)
        web_ok = r.status_code < 500
    except Exception:
        pass
    checks.append(("Next.js Web UI", web_ok, f"http://127.0.0.1:{args.web_port}"))

    for name, up, target in checks:
        mark = "UP  " if up else "DOWN"
        print(f"[{mark}] {name:<15} {target}")
    return 0 if all(up for _, up, _ in checks) else 1


def _cmd_migrate(_args: argparse.Namespace) -> int:
    return 0 if _run_migrations(_resolve_python_bin()) else 1


async def _list_tenants_async() -> None:
    from sqlalchemy import select

    from src.db.models import Tenant
    from src.db.session import dispose_engine, get_session_factory

    try:
        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.execute(select(Tenant).order_by(Tenant.created_at))).scalars().all()
            if not rows:
                print("No workspaces found.")
                return
            for t in rows:
                print(
                    f"{t.tenant_id} | {t.name} | tier={t.service_tier} | "
                    f"mode={t.workspace_mode} | spend=${float(t.current_month_spend_usd):.4f}/${float(t.monthly_budget_usd):.2f}"
                )
    finally:
        await dispose_engine()


async def _list_campaigns_async(tenant_id: str | None) -> None:
    from uuid import UUID

    from sqlalchemy import select

    from src.db.models import Campaign
    from src.db.session import dispose_engine, get_session_factory

    try:
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Campaign).order_by(Campaign.created_at.desc()).limit(30)
            if tenant_id:
                stmt = stmt.where(Campaign.tenant_id == UUID(tenant_id))
            rows = (await session.execute(stmt)).scalars().all()
            if not rows:
                print("No campaigns found.")
                return
            for c in rows:
                reason = f" | reason={c.failure_reason}" if c.failure_reason else ""
                print(f"{c.campaign_id} | {c.status:<13} | ${float(c.usd_spent):.4f} | {c.raw_seed[:60]}{reason}")
    finally:
        await dispose_engine()


def _cmd_tenants_list(_args: argparse.Namespace) -> int:
    asyncio.run(_list_tenants_async())
    return 0


def _cmd_campaigns_list(args: argparse.Namespace) -> int:
    asyncio.run(_list_campaigns_async(args.tenant_id))
    return 0


def _cmd_campaigns_retry(args: argparse.Namespace) -> int:
    from src.core.config import get_settings

    headers: dict[str, str] = {}
    api_key = get_settings().api_key
    if api_key:
        headers["X-API-Key"] = api_key

    url = f"http://127.0.0.1:{args.api_port}/campaigns/{args.campaign_id}/retry"
    resp = httpx.post(
        url,
        json={"mode": args.mode, "run_immediately": args.inline},
        headers=headers,
        timeout=120.0,
    )
    if resp.status_code >= 400:
        print(f"Error {resp.status_code}: {resp.text}", file=sys.stderr)
        return 1
    data = resp.json()
    print(f"{data['campaign_id']} -> {data['status']} ({data.get('confirmation_message') or ''})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="social-agent",
        description="Unified launcher & management CLI for Multi-Tenant Social Media Manager",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start Postgres/Redis, run migrations, and launch API, Worker, Bot, and Web UI")
    p_start.add_argument("--dev", action="store_true", help="Run Next.js in dev hot-reload mode")
    p_start.add_argument("--no-bot", action="store_true", help="Skip starting Telegram HITL bot")
    p_start.add_argument("--no-docker", action="store_true", help="Do not start Docker containers automatically")
    p_start.add_argument("--skip-migrate", action="store_true", help="Skip alembic upgrade head")
    p_start.add_argument("--api-port", type=int, default=8000, help="FastAPI port (default: 8000)")
    p_start.add_argument("--web-port", type=int, default=3000, help="Next.js port (default: 3000)")
    p_start.set_defaults(func=_cmd_start)

    p_status = sub.add_parser("status", help="Check live health of Postgres, Redis, FastAPI, and Web UI")
    p_status.add_argument("--api-port", type=int, default=8000)
    p_status.add_argument("--web-port", type=int, default=3000)
    p_status.set_defaults(func=_cmd_status)

    p_migrate = sub.add_parser("migrate", help="Apply Alembic database migrations (upgrade head)")
    p_migrate.set_defaults(func=_cmd_migrate)

    p_tenants = sub.add_parser("tenants", help="Manage workspaces")
    tenants_sub = p_tenants.add_subparsers(dest="tenants_cmd", required=True)
    p_tenants_list = tenants_sub.add_parser("list", help="List configured workspaces")
    p_tenants_list.set_defaults(func=_cmd_tenants_list)

    p_camps = sub.add_parser("campaigns", help="Inspect or retry campaigns")
    camps_sub = p_camps.add_subparsers(dest="campaigns_cmd", required=True)
    p_camps_list = camps_sub.add_parser("list", help="List recent campaigns")
    p_camps_list.add_argument("--tenant-id", default=None, help="Filter by workspace UUID")
    p_camps_list.set_defaults(func=_cmd_campaigns_list)

    p_camps_retry = camps_sub.add_parser("retry", help="Retry a FAILED campaign via the API")
    p_camps_retry.add_argument("campaign_id", help="Campaign UUID")
    p_camps_retry.add_argument("--mode", choices=["auto", "publish", "full"], default="auto")
    p_camps_retry.add_argument("--inline", action="store_true", help="Run full retry synchronously")
    p_camps_retry.add_argument("--api-port", type=int, default=8000)
    p_camps_retry.set_defaults(func=_cmd_campaigns_retry)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
