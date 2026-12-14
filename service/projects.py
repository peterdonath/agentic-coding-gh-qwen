"""Optional GitHub Projects V2 integration.

When the config has a `project:` section, issues claimed by the service are
moved to the configured status column (e.g. "Backlog" -> "In progress").
All operations are best-effort: failures are logged and never break the
pipeline. Requires a token with Projects access (classic PAT: `project`
scope; fine-grained: Projects read/write on the organization/user).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.github.com/graphql"

_RESOLVE_PROJECT = """
query($owner: String!, $number: Int!) {
  user(login: $owner) { projectV2(number: $number) { id } }
}
"""

_RESOLVE_ORG_PROJECT = """
query($owner: String!, $number: Int!) {
  organization(login: $owner) { projectV2(number: $number) { id } }
}
"""

_RESOLVE_FIELDS = """
query($id: ID!) {
  node(id: $id) {
    ... on ProjectV2 {
      fields(first: 30) {
        nodes {
          __typename
          ... on ProjectV2Field { id name }
          ... on ProjectV2SingleSelectField { id name options { id name } }
        }
      }
    }
  }
}
"""

_ADD_ITEM = """
mutation($projectId: ID!, $contentId: ID!) {
  addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
    item { id }
  }
}
"""

_FIND_ITEMS = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on ProjectV2 {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          content {
            __typename
            ... on Issue { number repository { nameWithOwner } }
          }
        }
      }
    }
  }
}
"""

_UPDATE_STATUS = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(
    input: {
      projectId: $projectId
      itemId: $itemId
      fieldId: $fieldId
      value: { singleSelectOptionId: $optionId }
    }
  ) {
    projectV2Item { id }
  }
}
"""


@dataclass
class ProjectConfig:
    owner: str
    number: int
    status_field: str = "Status"
    in_progress: str = "In progress"


class ProjectBoard:
    """Lazy, cached Projects V2 helper; IDs are resolved once per process."""

    def __init__(self, client: httpx.Client, cfg: ProjectConfig):
        self.client = client
        self.cfg = cfg
        self._project_id: str | None = None
        self._field_id: str | None = None
        self._option_id: str | None = None
        self._item_ids: dict[tuple[str, int], str] = {}

    # -- plumbing -----------------------------------------------------

    def _gql(self, query: str, variables: dict) -> dict:
        resp = self.client.post(GRAPHQL_URL, json={"query": query, "variables": variables})
        if resp.status_code >= 400:
            raise RuntimeError(f"GraphQL HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        if data.get("errors"):
            raise RuntimeError(f"GraphQL error: {data['errors'][0].get('message')}")
        return data["data"]

    def _resolve(self) -> None:
        if self._project_id and self._field_id and self._option_id:
            return
        if self._project_id is None:
            vars_ = {"owner": self.cfg.owner, "number": self.cfg.number}
            data = self._gql(_RESOLVE_PROJECT, vars_)
            project = (data.get("user") or {}).get("projectV2")
            if project is None:
                data = self._gql(_RESOLVE_ORG_PROJECT, vars_)
                project = (data.get("organization") or {}).get("projectV2")
            if project is None:
                raise RuntimeError(
                    f"project {self.cfg.owner}/{self.cfg.number} not found "
                    "(user- or org-owned)"
                )
            self._project_id = project["id"]

        data = self._gql(_RESOLVE_FIELDS, {"id": self._project_id})
        nodes = (((data.get("node") or {}).get("fields") or {}).get("nodes")) or []
        for field in nodes:
            if field.get("__typename") != "ProjectV2SingleSelectField":
                continue
            if field.get("name") != self.cfg.status_field:
                continue
            for option in field.get("options") or []:
                if option.get("name") == self.cfg.in_progress:
                    self._field_id = field["id"]
                    self._option_id = option["id"]
                    break
            break
        if not (self._field_id and self._option_id):
            raise RuntimeError(
                f"single-select field {self.cfg.status_field!r} with option "
                f"{self.cfg.in_progress!r} not found on the project"
            )

    # -- public API ----------------------------------------------------

    def mark_in_progress(self, repo: str, issue_number: int, issue_node_id: str) -> None:
        """Best-effort: move an issue to the configured status column."""
        try:
            self._resolve()
            key = (repo, issue_number)
            item_id = self._item_ids.get(key)
            if item_id is None:
                item_id = self._find_or_add_item(issue_node_id, repo, issue_number)
                self._item_ids[key] = item_id
            self._gql(
                _UPDATE_STATUS,
                {
                    "projectId": self._project_id,
                    "itemId": item_id,
                    "fieldId": self._field_id,
                    "optionId": self._option_id,
                },
            )
            log.info("project board: %s#%s -> %s", repo, issue_number, self.cfg.in_progress)
        except Exception as exc:  # never let board updates break the pipeline
            log.warning("project board update failed for %s#%s: %s", repo, issue_number, exc)

    def _find_or_add_item(self, content_id: str, repo: str, issue_number: int) -> str:
        # The issue may already be on the board (e.g. added manually or by
        # an earlier partial run); search before trying to add.
        cursor: str | None = None
        for _ in range(5):  # up to 500 items
            data = self._gql(_FIND_ITEMS, {"id": self._project_id, "cursor": cursor})
            items_node = (data.get("node") or {})
            items = items_node.get("items") or {}
            for node in items.get("nodes") or []:
                content = node.get("content") or {}
                if (
                    content.get("__typename") == "Issue"
                    and content.get("number") == issue_number
                    and (content.get("repository") or {}).get("nameWithOwner") == repo
                ):
                    return node["id"]
            page = items.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")

        data = self._gql(
            _ADD_ITEM, {"projectId": self._project_id, "contentId": content_id}
        )
        item = ((data.get("addProjectV2ItemById") or {}).get("item")) or {}
        if not item.get("id"):
            raise RuntimeError("addProjectV2ItemById returned no item")
        return item["id"]