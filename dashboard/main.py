"""Entry point for the read-only status dashboard (agent-dashboard)."""

from __future__ import annotations

import argparse
import sys

from service.config import load


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only pipeline status dashboard")
    parser.add_argument("--config", default="config.yaml", help="path to config YAML")
    args = parser.parse_args(argv)

    try:
        cfg = load(args.config)
    except (OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if not cfg.dashboard.enabled:
        print(
            "dashboard is disabled — set 'dashboard.enabled: true' in the config",
            file=sys.stderr,
        )
        return 1

    import uvicorn

    from .app import create_app

    uvicorn.run(
        create_app(cfg),
        host=cfg.dashboard.host,
        port=cfg.dashboard.port,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())