"""Issues, pull requests and issue timelines through GraphQL (stage 2).

Listing is cheap and light (no timelines); timelines and PR metadata are then fetched in aliased batches, only for the items
whose text matched a keyword. Field lists come from stage2.graphql in the config.
"""
from __future__ import annotations

from typing import Any, Iterator

from .common import GitHubClient, get_logger

log = get_logger()


def _order(g: dict[str, Any]) -> str:
    return f"orderBy: {{field: {g['order']['field']}, direction: {g['order']['direction']}}}"


def _listing(cfg: dict[str, Any], gh: GitHubClient, name: str, connection: str, states: list[str], extra: str) -> Iterator[dict[str, Any]]:
    g = cfg["stage2"]["graphql"]
    owner, repo = name.split("/", 1)
    fields = f"{g['item_fields']} {extra}".strip()
    after: str | None = None
    while True:
        q = (f"query($owner: String!, $name: String!, $after: String) {{ repository(owner: $owner, name: $name) {{ "
             f"{connection}(first: {g['page_size']}, after: $after, states: [{', '.join(states)}], {_order(g)}) {{ "
             f"pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }} }} }}")
        data = (gh.graphql(q, {"owner": owner, "name": repo, "after": after}).get("data") or {}).get("repository") or {}
        conn = data.get(connection) or {}
        for node in conn.get("nodes") or []:
            if node:
                node["labels"] = [l["name"] for l in ((node.get("labels") or {}).get("nodes") or [])]
                yield node
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return
        after = page["endCursor"]


def list_issues(cfg: dict[str, Any], gh: GitHubClient, name: str) -> Iterator[dict[str, Any]]:
    g = cfg["stage2"]["graphql"]
    return _listing(cfg, gh, name, "issues", g["issue_states"], g["issue_extra_fields"])


def list_prs(cfg: dict[str, Any], gh: GitHubClient, name: str) -> Iterator[dict[str, Any]]:
    g = cfg["stage2"]["graphql"]
    return _listing(cfg, gh, name, "pullRequests", g["pr_states"], g["pr_extra_fields"])


def _batches(numbers: list[int], size: int) -> Iterator[list[int]]:
    for i in range(0, len(numbers), size):
        yield numbers[i : i + size]


def issue_timelines(cfg: dict[str, Any], gh: GitHubClient, name: str, numbers: list[int]) -> dict[int, list[dict[str, Any]]]:
    """{issue number: timeline items} (commits that closed/referenced it, cross-referencing pull requests)."""
    g = cfg["stage2"]["graphql"]
    owner, repo = name.split("/", 1)
    types = ", ".join(g["timeline_item_types"])
    tl = f"timelineItems(first: {g['timeline_page_size']}, itemTypes: [{types}]%s) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {g['timeline_fields']} }} }}"
    out: dict[int, list[dict[str, Any]]] = {}
    for batch in _batches(sorted(set(numbers)), g["batch_size"]):
        parts = [f"i{n}: issue(number: {n}) {{ id number {tl % ''} }}" for n in batch]
        q = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {' '.join(parts)} }} }}"
        repo_data = (gh.graphql(q, {"owner": owner, "name": repo}).get("data") or {}).get("repository") or {}
        for n in batch:
            issue = repo_data.get(f"i{n}")
            if not issue:
                out[n] = []
                continue
            items = list((issue.get("timelineItems") or {}).get("nodes") or [])
            page = (issue.get("timelineItems") or {}).get("pageInfo") or {}
            while page.get("hasNextPage"):  # rare: more than timeline_page_size relevant events
                more = _more_timeline(cfg, gh, issue["id"], page["endCursor"], tl)
                items += more["nodes"]
                page = more["pageInfo"]
            out[n] = [i for i in items if i]
    return out


def _more_timeline(cfg: dict[str, Any], gh: GitHubClient, node_id: str, after: str, tl_template: str) -> dict[str, Any]:
    q = (f"query($id: ID!, $after: String) {{ node(id: $id) {{ ... on Issue {{ "
         f"{tl_template % ', after: $after'} }} }} }}")
    node = (gh.graphql(q, {"id": node_id, "after": after}).get("data") or {}).get("node") or {}
    t = node.get("timelineItems") or {}
    return {"nodes": t.get("nodes") or [], "pageInfo": t.get("pageInfo") or {}}


def pr_details(cfg: dict[str, Any], gh: GitHubClient, name: str, numbers: list[int]) -> dict[int, dict[str, Any] | None]:
    """{PR number: metadata or None}: merge state, merge commit, base/head ids."""
    g = cfg["stage2"]["graphql"]
    owner, repo = name.split("/", 1)
    out: dict[int, dict[str, Any] | None] = {}
    for batch in _batches(sorted(set(numbers)), g["batch_size"]):
        parts = [f"p{n}: pullRequest(number: {n}) {{ {g['pr_detail_fields']} }}" for n in batch]
        q = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {' '.join(parts)} }} }}"
        repo_data = (gh.graphql(q, {"owner": owner, "name": repo}).get("data") or {}).get("repository") or {}
        for n in batch:
            out[n] = repo_data.get(f"p{n}")
    return out
