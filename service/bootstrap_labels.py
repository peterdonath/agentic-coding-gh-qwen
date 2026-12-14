"""Create the agent:* labels in the target repo if missing (idempotent).

Usage: python -m service.bootstrap_labels --config config.yaml
"""

from __future__ import annotations

import argparse

from .config import load
from .github import GitHub
from . import stages

# color, description
LABEL_SPECS = {
    "agent:po": ("1d76db", "Hand the issue to the PO agent (business requirements)"),
    "agent:po_in_progress": ("fbca04", "PO agent is working on this issue"),
    "agent:po_needs_info": ("e99695", "PO agent is waiting for answers from the user"),
    "agent:architect": ("1d76db", "Hand the issue to the architect agent"),
    "agent:architect_in_progress": ("fbca04", "Architect agent is working on this issue"),
    "agent:architect_needs_info": ("e99695", "Architect agent is waiting for answers"),
    "agent:developer": ("1d76db", "Hand the issue to the developer agent"),
    "agent:developer_in_progress": ("fbca04", "Developer agent is implementing"),
    "agent:reviewer": ("1d76db", "Hand the PR to the reviewer agent"),
    "agent:reviewer_in_progress": ("fbca04", "Reviewer agent is reviewing the PR"),
    "agent:deploy": ("0e8a16", "Deploy the merged change"),
    "agent:human_review_needed": ("d93f0b", "Pipeline needs a human; re-label to resume"),
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Bootstrap agent:* labels")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    cfg = load(args.config)
    gh = GitHub(cfg.token, cfg.repo)
    try:
        existing = {label["name"] for label in gh.client.get(
            gh._repo_url("/labels"), params={"per_page": 100}
        ).json()}

        # Include every label the state machine references, even if not in specs.
        referenced = (
            set(stages.TRIGGER_TO_STAGE)
            | set(stages.IN_PROGRESS.values())
            | set(stages.NEEDS_INFO.values())
            | {stages.HUMAN_REVIEW}
        )
        for name in sorted(referenced):
            if name in existing:
                print(f"exists:  {name}")
                continue
            color, description = LABEL_SPECS.get(name, ("bfd4f2", "Agent pipeline label"))
            gh.client.post(
                gh._repo_url("/labels"),
                json={"name": name, "color": color, "description": description},
            )
            print(f"created: {name}")
    finally:
        gh.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())