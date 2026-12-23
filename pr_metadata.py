"""Pull-request metadata for a sample (GitHub, GitLab, Bitbucket Cloud, Bitbucket Data Center).

Stdlib only. `collect` lists a repo's pull/merge requests through the forge API and keeps the
ones that belong to the sampled history: a PR is relevant when its merge commit (merge, squash or
rebase result) or its head commit is one of the commits kept in the sample. Everything else is
dropped, so the metadata never describes history the sample does not contain.

Nothing here raises: a failure comes back as an `info` dict with status "failed" and a token-free reason.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import repo_discovery
from repo_discovery import DiscoveryError, Target, http_get

PR_FILE = "pullrequests.json"
INFO_FILE = "pr-metadata-manifest.json"
EXTRAS_DIRNAME = "extras"
PAGE_SIZE = 100
MAX_PAGES = 100  # 10k PRs; guards a server that never reports the last page
MIN_SHA_PREFIX = 7
MATCH_RULE = "merge commit or head commit is in the sampled history"


def _commit_in(candidate: str | None, sample: set[str]) -> bool:
    c = (candidate or "").strip().lower()
    if len(c) < MIN_SHA_PREFIX:
        return False
    return c in sample or (len(c) < 40 and any(s.startswith(c) for s in sample))


def _get(url: str, headers: dict, token: str, insecure: bool):
    try:
        return http_get(url, headers, insecure=insecure, token=token)[0]
    except DiscoveryError as exc:
        # http_get words its errors for repo listing; say what this call was doing.
        raise DiscoveryError(str(exc).replace("Could not list repos", "Could not list pull requests")) from None


def _github(target: Target, token: str, insecure: bool) -> list[tuple[dict, list[str]]]:
    out = []
    for page in range(1, MAX_PAGES + 1):
        q = urlencode({"state": "all", "per_page": PAGE_SIZE, "page": page, "sort": "created", "direction": "asc"})
        data = _get(f"{repo_discovery.GITHUB_API}/repos/{target.full_name}/pulls?{q}",
                    {"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"}, token, insecure)
        if not isinstance(data, list) or not data:
            break
        out += [(pr, [pr.get("merge_commit_sha"), (pr.get("head") or {}).get("sha")]) for pr in data]
        if len(data) < PAGE_SIZE:
            break
    return out


def _host_base(target: Target) -> str:
    parts = urlsplit(target.clone_url or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""


def _gitlab(target: Target, token: str, insecure: bool) -> list[tuple[dict, list[str]]]:
    base = _host_base(target)
    out = []
    for page in range(1, MAX_PAGES + 1):
        q = urlencode({"state": "all", "per_page": PAGE_SIZE, "page": page, "order_by": "created_at", "sort": "asc"})
        data = _get(f"{base}/api/v4/projects/{quote(target.full_name, safe='')}/merge_requests?{q}",
                    {"PRIVATE-TOKEN": token}, token, insecure)
        if not isinstance(data, list) or not data:
            break
        out += [(mr, [mr.get("merge_commit_sha"), mr.get("squash_commit_sha"), mr.get("sha")]) for mr in data]
        if len(data) < PAGE_SIZE:
            break
    return out


def _bitbucket_cloud(target: Target, token: str, insecure: bool) -> list[tuple[dict, list[str]]]:
    states = "&".join(f"state={s}" for s in ("OPEN", "MERGED", "DECLINED", "SUPERSEDED"))
    url = f"{repo_discovery.BITBUCKET_CLOUD_API}/repositories/{target.full_name}/pullrequests?{states}&pagelen=50"
    out = []
    for _ in range(MAX_PAGES):
        data = _get(url, {"Authorization": f"Bearer {token}"}, token, insecure)
        for pr in data.get("values", []):
            out.append((pr, [(pr.get("merge_commit") or {}).get("hash"),
                             ((pr.get("source") or {}).get("commit") or {}).get("hash")]))
        url = data.get("next") or ""
        if not url:
            break
    return out


def _bitbucket_dc(target: Target, token: str, insecure: bool) -> list[tuple[dict, list[str]]]:
    project, _, slug = target.full_name.partition("/")
    base = _host_base(target)
    out = []
    start = 0
    for _ in range(MAX_PAGES):
        q = urlencode({"state": "ALL", "limit": PAGE_SIZE, "start": start})
        data = _get(f"{base}/rest/api/1.0/projects/{quote(project, safe='~')}/repos/{quote(slug, safe='')}/pull-requests?{q}",
                    {"Authorization": f"Bearer {token}"}, token, insecure)
        for pr in data.get("values", []):
            out.append((pr, [((pr.get("properties") or {}).get("mergeCommit") or {}).get("id"),
                             (pr.get("fromRef") or {}).get("latestCommit")]))
        if data.get("isLastPage", True):
            break
        start = data.get("nextPageStart", start + PAGE_SIZE)
    return out


FETCHERS = {"github": _github, "gitlab": _gitlab, "bitbucket": _bitbucket_cloud, "bitbucket_dc": _bitbucket_dc}


def collect(target: Target, tokens: dict[str, str], sample_shas: set[str],
            insecure: bool = False) -> tuple[list[dict], dict]:
    """(relevant PRs, info). info["status"] is "collected" or "failed" (with "reason")."""
    info = {"platform": target.platform, "match_rule": MATCH_RULE}
    fetch = FETCHERS.get(target.platform)
    if fetch is None:
        return [], {**info, "status": "not_collected", "reason": f"no pull-request API for platform {target.platform!r}"}
    token = tokens.get(target.platform, "")
    if not token:
        return [], {**info, "status": "not_collected", "reason": f"no {target.platform} token"}
    sample = {s.lower() for s in sample_shas}
    try:
        everything = fetch(target, token, insecure)
    except DiscoveryError as exc:
        return [], {**info, "status": "failed", "reason": str(exc)[:300]}
    except (KeyError, TypeError, AttributeError) as exc:
        return [], {**info, "status": "failed", "reason": f"unexpected API response: {type(exc).__name__}"}
    relevant = [pr for pr, shas in everything if any(_commit_in(s, sample) for s in shas)]
    return relevant, {**info, "status": "collected", "total_prs_seen": len(everything),
                      "relevant_prs": len(relevant)}


def write(extras_root: Path, slug: str, prs: list[dict], info: dict, *, repo: str, cutoff_sha: str,
          files: dict[str, list[dict]] | None = None) -> Path:
    """extras/<slug>/pullrequests.json + pr-metadata-manifest.json, the layout Squirrel pairs by name."""
    dest = extras_root / slug
    dest.mkdir(parents=True, exist_ok=True)
    (dest / PR_FILE).write_text(json.dumps(prs, indent=2), encoding="utf-8")
    for fname, records in (files or {}).items():   # reviews, comments, events of the kept PRs
        (dest / Path(fname).name).write_text(json.dumps(records, indent=2), encoding="utf-8")
    manifest = {"repo": repo, "cutoff_commit_sha": cutoff_sha,
                "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), **info}
    (dest / INFO_FILE).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return dest
