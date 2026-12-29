"""Tests for the unified launcher and CLI entrypoints."""
from __future__ import annotations

from src.cli import _parse_host_port, build_parser


def test_parse_host_port_handles_asyncpg_and_redis_urls():
    assert _parse_host_port(
        "postgresql+asyncpg://postgres:postgres@localhost:5433/social_agent",
        "localhost",
        5432,
    ) == ("localhost", 5433)
    assert _parse_host_port(
        "redis://redis:6379/0",
        "localhost",
        6379,
    ) == ("redis", 6379)


def test_cli_parser_subcommands():
    parser = build_parser()
    start_args = parser.parse_args(["start", "--dev", "--no-bot", "--api-port", "8080"])
    assert start_args.command == "start"
    assert start_args.dev is True
    assert start_args.no_bot is True
    assert start_args.api_port == 8080

    status_args = parser.parse_args(["status"])
    assert status_args.command == "status"

    retry_args = parser.parse_args(
        ["campaigns", "retry", "abc-123", "--mode", "publish", "--inline"]
    )
    assert retry_args.campaign_id == "abc-123"
    assert retry_args.mode == "publish"
    assert retry_args.inline is True
