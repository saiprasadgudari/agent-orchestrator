"""GitHub Search MCP Server — cross-repo search and browsing for Claude Code.

Subset of GitHub functionality focused on discovery and quick lookups.
For deep work (grepping, running tests, tracing call chains), clone
the repo locally with `gh repo clone` and use shell tools.

Configuration:
    GITHUB_TOKEN - GitHub personal access token

Usage:
    python -m tools.github
"""

from __future__ import annotations

import base64
import os

import requests
from fastmcp import FastMCP

mcp = FastMCP("github-search")

API_BASE = "https://api.github.com"
DEFAULT_ORG = "Maestro"


def _get_headers() -> dict[str, str]:
    """Return auth headers from GITHUB_TOKEN env var."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError("GITHUB_TOKEN environment variable must be set.")
    return {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }


@mcp.tool()
def code(
    query: str,
    org: str = DEFAULT_ORG,
    repo: str = "",
    language: str = "",
    path_filter: str = "",
    max_results: int = 15,
) -> str:
    """
    <usecase>
        Find code across repos without cloning. Function names, imports, constants, config keys.
    </usecase>
    <instructions>
        Use `repo` to scope to one repo, or leave empty for org-wide.
        Rate limit: 30 req/min. For deep exploration, clone with `gh repo clone` instead.
        Combine with file() to read full files once you find them.
    </instructions>
    """
    if not query.strip():
        return "Error: query cannot be empty."

    try:
        headers = _get_headers()
    except RuntimeError as e:
        return str(e)

    q_parts = [query]
    if repo:
        q_parts.append(f"repo:{org}/{repo}")
    else:
        q_parts.append(f"org:{org}")
    if language:
        q_parts.append(f"language:{language}")
    if path_filter:
        q_parts.append(f"path:{path_filter}")

    q = " ".join(q_parts)

    try:
        search_headers = {
            **headers,
            "Accept": "application/vnd.github.text-match+json",
        }
        resp = requests.get(
            f"{API_BASE}/search/code",
            headers=search_headers,
            params={"q": q, "per_page": min(max_results, 100)},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return f"Error searching code: {e}"

    total = data.get("total_count", 0)
    items = data.get("items", [])

    if not items:
        return f"No results found for: {q}"

    lines = [f"Found {total} results for: `{q}` (showing {len(items)}):\n"]
    for item in items:
        repo_name = item.get("repository", {}).get("full_name", "?")
        path = item.get("path", "?")
        html_url = item.get("html_url", "")
        lines.append(f"**{repo_name}** — `{path}`")
        lines.append(f"  {html_url}")

        text_matches = item.get("text_matches", [])
        for tm in text_matches[:2]:
            fragment = tm.get("fragment", "").strip()
            if fragment:
                if len(fragment) > 200:
                    fragment = fragment[:200] + "..."
                lines.append(f"  ```\n  {fragment}\n  ```")
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
def repos(
    query: str,
    org: str = DEFAULT_ORG,
    max_results: int = 15,
) -> str:
    """
    <usecase>
        Discover which repos exist in the org. Find repos by name, topic, or description.
    </usecase>
    <instructions>
        Returns name, description, language, visibility, default branch.
        Use file() to browse structure, or `gh repo clone` to work locally.
    </instructions>
    """
    if not query.strip():
        return "Error: query cannot be empty."

    try:
        headers = _get_headers()
    except RuntimeError as e:
        return str(e)

    q = f"{query} org:{org}"

    try:
        resp = requests.get(
            f"{API_BASE}/search/repositories",
            headers=headers,
            params={"q": q, "per_page": min(max_results, 100), "sort": "updated"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return f"Error searching repos: {e}"

    items = data.get("items", [])
    total = data.get("total_count", 0)

    if not items:
        return f"No repositories found for: {q}"

    lines = [f"Found {total} repos matching `{query}` in {org} (showing {len(items)}):\n"]
    for item in items:
        name = item.get("full_name", "?")
        desc = item.get("description", "") or "(no description)"
        lang = item.get("language", "") or "—"
        visibility = "private" if item.get("private") else "public"
        updated = item.get("updated_at", "?")[:10]
        default_branch = item.get("default_branch", "main")
        lines.append(f"**{name}** [{visibility}, {lang}]")
        lines.append(f"  {desc}")
        lines.append(f"  Default branch: `{default_branch}` | Updated: {updated}")
        lines.append("")

    return "\n".join(lines)


@mcp.tool()
def file(
    repo: str,
    path: str,
    ref: str = "",
    org: str = DEFAULT_ORG,
) -> str:
    """
    <usecase>
        Read a file or list a directory from any repo/branch without cloning.
        Quick lookups of specific files found via code().
    </usecase>
    <instructions>
        For files: returns decoded text. For directories: returns entry listing.
        Use ref for specific branches (e.g. "develop") or commit SHAs.
        For reading many files or grepping, clone with `gh repo clone` instead.
    </instructions>
    """
    try:
        headers = _get_headers()
    except RuntimeError as e:
        return str(e)

    params = {}
    if ref:
        params["ref"] = ref

    try:
        resp = requests.get(
            f"{API_BASE}/repos/{org}/{repo}/contents/{path}",
            headers=headers,
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return f"Error fetching {org}/{repo}/{path}: {e}"

    # Directory listing
    if isinstance(data, list):
        lines = [f"Directory: `{org}/{repo}/{path}`" + (f" (ref: {ref})" if ref else "") + "\n"]
        for entry in sorted(data, key=lambda x: (x.get("type") != "dir", x.get("name", ""))):
            etype = entry.get("type", "file")
            name = entry.get("name", "?")
            size = entry.get("size", 0)
            prefix = "dir " if etype == "dir" else "    "
            size_str = f" ({size:,}B)" if etype == "file" and size else ""
            lines.append(f"  {prefix}{name}{size_str}")
        return "\n".join(lines)

    # Single file
    encoding = data.get("encoding", "")
    content = data.get("content", "")
    size = data.get("size", 0)
    sha = data.get("sha", "")[:8]

    if encoding == "base64" and content:
        try:
            decoded = base64.b64decode(content).decode("utf-8", errors="replace")
        except Exception:
            return f"File `{path}` ({size:,}B, sha: {sha}) — could not decode as text."
        header = f"File: `{org}/{repo}/{path}`" + (f" (ref: {ref})" if ref else "") + f" — {size:,}B\n"
        return header + decoded

    return f"File `{path}` ({size:,}B) — unsupported encoding '{encoding}'."


@mcp.tool()
def branches(
    repo: str,
    org: str = DEFAULT_ORG,
    max_results: int = 15,
) -> str:
    """
    <usecase>
        See what branches exist in a repo before checking out or reading files.
    </usecase>
    <instructions>
        Use with file(ref="branch_name") to read from specific branches.
        For working on a branch, clone with `gh repo clone` and `git checkout`.
    </instructions>
    """
    try:
        headers = _get_headers()
    except RuntimeError as e:
        return str(e)

    try:
        resp = requests.get(
            f"{API_BASE}/repos/{org}/{repo}/branches",
            headers=headers,
            params={"per_page": min(max_results, 100)},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return f"Error listing branches for {org}/{repo}: {e}"

    if not data:
        return f"No branches found for {org}/{repo}."

    lines = [f"Branches in `{org}/{repo}` ({len(data)}):\n"]
    for b in data:
        name = b.get("name", "?")
        sha = b.get("commit", {}).get("sha", "?")[:8]
        protected = " (protected)" if b.get("protected") else ""
        lines.append(f"  `{name}` ({sha}){protected}")

    return "\n".join(lines)


@mcp.tool()
def prs(
    repo: str,
    state: str = "open",
    org: str = DEFAULT_ORG,
    max_results: int = 15,
) -> str:
    """
    <usecase>
        See open/closed PRs in a repo. Quick overview before diving into a specific PR.
    </usecase>
    <instructions>
        Use pr() for full details on a specific PR.
        For deep review, clone the repo and use `gh pr checkout`.
    </instructions>
    """
    try:
        headers = _get_headers()
    except RuntimeError as e:
        return str(e)

    try:
        resp = requests.get(
            f"{API_BASE}/repos/{org}/{repo}/pulls",
            headers=headers,
            params={
                "state": state,
                "per_page": min(max_results, 100),
                "sort": "updated",
                "direction": "desc",
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return f"Error listing PRs for {org}/{repo}: {e}"

    if not data:
        return f"No {state} pull requests in {org}/{repo}."

    lines = [f"{state.capitalize()} PRs in `{org}/{repo}` ({len(data)}):\n"]
    for item in data:
        number = item.get("number", "?")
        title = item.get("title", "?")
        user = item.get("user", {}).get("login", "?")
        updated = item.get("updated_at", "?")[:10]
        draft = " [DRAFT]" if item.get("draft") else ""
        base_ref = item.get("base", {}).get("ref", "?")
        head_ref = item.get("head", {}).get("ref", "?")
        lines.append(f"  #{number} — {title}{draft}")
        lines.append(f"    by {user} | {head_ref} -> {base_ref} | updated {updated}")

    return "\n".join(lines)


@mcp.tool()
def pr(
    repo: str,
    pr_number: int,
    org: str = DEFAULT_ORG,
    include_diff: bool = False,
) -> str:
    """
    <usecase>
        Get PR details: description, changed files, and optionally the diff.
        Quick PR triage without cloning.
    </usecase>
    <instructions>
        For deep review (running tests, grepping for downstream effects), clone with
        `gh repo clone` and `gh pr checkout {number}` instead.
        include_diff can be large — use sparingly.
    </instructions>
    """
    try:
        headers = _get_headers()
    except RuntimeError as e:
        return str(e)

    try:
        resp = requests.get(
            f"{API_BASE}/repos/{org}/{repo}/pulls/{pr_number}",
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return f"Error fetching PR #{pr_number}: {e}"

    title = data.get("title", "?")
    number = data.get("number", "?")
    state = data.get("state", "?")
    user = data.get("user", {}).get("login", "?")
    body = data.get("body", "") or "(no description)"
    created = data.get("created_at", "?")[:10]
    updated = data.get("updated_at", "?")[:10]
    base_ref = data.get("base", {}).get("ref", "?")
    head_ref = data.get("head", {}).get("ref", "?")
    additions = data.get("additions", 0)
    deletions = data.get("deletions", 0)
    changed_files = data.get("changed_files", 0)
    mergeable = data.get("mergeable_state", "?")
    draft = " [DRAFT]" if data.get("draft") else ""

    lines = [
        f"## PR #{number} — {title}{draft}",
        f"**State:** {state} | **Mergeable:** {mergeable}",
        f"**Author:** {user} | **Created:** {created} | **Updated:** {updated}",
        f"**Branch:** `{head_ref}` -> `{base_ref}`",
        f"**Changes:** +{additions} / -{deletions} across {changed_files} files\n",
        f"### Description\n{body}\n",
    ]

    try:
        files_resp = requests.get(
            f"{API_BASE}/repos/{org}/{repo}/pulls/{pr_number}/files",
            headers=headers,
            params={"per_page": 100},
            timeout=30,
        )
        files_resp.raise_for_status()
        files = files_resp.json()

        lines.append("### Changed Files")
        for f in files:
            fname = f.get("filename", "?")
            fstatus = f.get("status", "?")
            fadd = f.get("additions", 0)
            fdel = f.get("deletions", 0)
            lines.append(f"  {fstatus}: `{fname}` (+{fadd}/-{fdel})")
        lines.append("")
    except requests.RequestException:
        pass

    if include_diff:
        try:
            diff_headers = {**headers, "Accept": "application/vnd.github.diff"}
            diff_resp = requests.get(
                f"{API_BASE}/repos/{org}/{repo}/pulls/{pr_number}",
                headers=diff_headers,
                timeout=30,
            )
            diff_resp.raise_for_status()
            diff_text = diff_resp.text
            if len(diff_text) > 50000:
                diff_text = diff_text[:50000] + "\n\n... (diff truncated at 50KB)"
            lines.append(f"### Diff\n```diff\n{diff_text}\n```")
        except requests.RequestException:
            lines.append("(Could not fetch diff)")

    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run(transport="stdio")
