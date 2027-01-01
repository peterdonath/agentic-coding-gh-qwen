#!/usr/bin/env bash
# Create the agent:* pipeline labels in a target repository (idempotent).
#
# Usage:
#   ./scripts/create_labels.sh                # uses the repo of the current checkout
#   ./scripts/create_labels.sh owner/repo     # explicit target repo
#
# Requires: gh CLI, authenticated with write access to the target repo.

set -euo pipefail

REPO="${1:-$(gh repo view --json nameWithOwner -q .nameWithOwner)}"

# name|color|description  (keep in sync with service/bootstrap_labels.py)
LABELS=(
  "agent:po|1d76db|Hand the issue to the PO agent (business requirements)"
  "agent:po_in_progress|fbca04|PO agent is working on this issue"
  "agent:po_needs_info|e99695|PO agent is waiting for answers from the user"
  "agent:architect|1d76db|Hand the issue to the architect agent"
  "agent:architect_in_progress|fbca04|Architect agent is working on this issue"
  "agent:architect_needs_info|e99695|Architect agent is waiting for answers"
  "agent:developer|1d76db|Hand the issue to the developer agent"
  "agent:developer_in_progress|fbca04|Developer agent is implementing"
  "agent:reviewer|1d76db|Hand the PR to the reviewer agent"
  "agent:reviewer_in_progress|fbca04|Reviewer agent is reviewing the PR"
  "agent:pr_review|1d76db|Hand the PR to the PR-review agent (e.g. Dependabot)"
  "agent:pr_review_in_progress|fbca04|PR-review agent is reviewing the PR"
  "agent:deploy|0e8a16|Deploy the merged change"
  "agent:human_review_needed|d93f0b|Pipeline needs a human; re-label to resume"
)

echo "Target repo: $REPO"

existing=$(gh label list --repo "$REPO" --limit 200 --json name -q '.[].name' || true)

created=0
skipped=0
for entry in "${LABELS[@]}"; do
  IFS='|' read -r name color desc <<< "$entry"
  if grep -qxF "$name" <<< "$existing"; then
    echo "exists:  $name"
    skipped=$((skipped + 1))
  else
    gh label create "$name" --repo "$REPO" --color "$color" --description "$desc" >/dev/null
    echo "created: $name"
    created=$((created + 1))
  fi
done

echo "Done: $created created, $skipped already present."