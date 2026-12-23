"""Sample from a migration-downloader archive (`.tar.gz`): no token, no network.

Reads the three layouts the downloader writes, in one streaming pass:

  GitHub      repositories/<owner>/<repo>.git/   bare repo (one archive may hold several)
              pull_requests_NNNNNN.json, pull_request_reviews_*.json, ... (records name their repo by URL)
  GitLab      project.bundle                     git bundle
              tree/project/merge_requests.ndjson, tree/project.json
  Bitbucket   <repo>.git/                        bare mirror at the archive root
              pull_requests_NNNNNN.json, pull_request_reviews_*.json, repositories_NNNNNN.json, ...

`unpack` returns one `Unit` per repo; `make_clone` turns a unit into a normal working-tree clone that
sampler.take_sample cuts; `collect` keeps the PRs whose merge commit or head commit is in the sample.
Untrusted input: member paths are checked, links are never extracted, and the repo is only ever read by
`git clone` from a local path (config and hooks inside the archive are not used).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import pr_metadata

ARCHIVE_SUFFIXES = (".tar.gz", ".tgz")
MAX_JSON_BYTES = 2 * 1024 * 1024 * 1024
MIN_FREE_BYTES = 512 * 1024 * 1024
GIT_TIMEOUT = 3600
GH_GIT = re.compile(r"^repositories/([^/]+)/([^/]+)\.git(?:/(.*))?$")
BB_GIT = re.compile(r"^([^/]+)\.git(?:/(.*))?$")
PR_FILE = re.compile(r"^pull_requests_\d+\.json$")
LINKED_FILE = re.compile(r"^(pull_request_reviews|pull_request_review_comments|issue_comments|issue_events)_\d+\.json$")
REPO_FILE = re.compile(r"^repositories_\d+\.json$")
GITLAB_MR_FILE = "tree/project/merge_requests.ndjson"
GITLAB_PROJECT_FILE = "tree/project.json"
# Commit fields that say "this PR's result / tip is that commit". Base and target commits are left out on
# purpose: a PR that only branched from a sampled commit is not inside the sample.
SHA_KEYS = ("merge_commit_sha", "squash_commit_sha", "in_progress_merge_commit_sha", "diff_head_sha", "head_commit_sha")


class ArchiveError(RuntimeError):
    """Readable reason an archive (or one repo in it) cannot be sampled."""


@dataclass
class Unit:
    name: str
    kind: str                       # github | gitlab | bitbucket
    archive: str
    git_dir: Path | None = None
    bundle: Path | None = None
    prs: list[dict] = field(default_factory=list)
    linked: dict[str, list[dict]] = field(default_factory=dict)
    meta: dict = field(default_factory=dict)


def is_archive(path: Path) -> bool:
    return path.is_file() and path.name.lower().endswith(ARCHIVE_SUFFIXES)


def archive_stem(path: Path) -> str:
    name = path.name
    for suffix in ARCHIVE_SUFFIXES:
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name


def _url_repo(url: str) -> str:
    path = re.sub(r"^https?://[^/]+/", "", str(url or "")).strip("/")
    path = re.sub(r"^(?:api/v3/)?repos/", "", path)
    parts = path.split("/")
    return f"{parts[0]}/{parts[1].removesuffix('.git')}".lower() if len(parts) >= 2 and parts[0] else ""


def _safe_parts(rel: str) -> tuple[str, ...]:
    pure = PurePosixPath(rel)
    if pure.is_absolute() or ".." in pure.parts:
        raise ArchiveError(f"unsafe path in archive: {rel!r}")
    return pure.parts


def _read_json(tar: tarfile.TarFile, ti: tarfile.TarInfo):
    if ti.size > MAX_JSON_BYTES:
        raise ArchiveError(f"{ti.name}: too large to read ({ti.size} bytes)")
    fh = tar.extractfile(ti)
    return json.loads(fh.read().decode("utf-8", "replace")) if fh else None


def _records(data) -> list[dict]:
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [data])
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _ndjson(tar: tarfile.TarFile, ti: tarfile.TarInfo) -> list[dict]:
    if ti.size > MAX_JSON_BYTES:
        raise ArchiveError(f"{ti.name}: too large to read ({ti.size} bytes)")
    fh = tar.extractfile(ti)
    out = []
    for line in (fh.read().decode("utf-8", "replace").splitlines() if fh else []):
        if line.strip():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _write_member(tar: tarfile.TarFile, ti: tarfile.TarInfo, dest: Path) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = tar.extractfile(ti)
    if src is None:
        return 0
    with src, dest.open("wb") as out:
        shutil.copyfileobj(src, out, 1024 * 1024)
    return ti.size


def unpack(archive: Path, work: Path, log=None) -> list[Unit]:
    """Stream `archive` once: git data into `work`, PR/metadata JSON into memory. One Unit per repo found."""
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    git_dirs: dict[str, Path] = {}            # GitHub repo key -> bare dir
    names: dict[str, str] = {}                # GitHub repo key -> name as written in the path
    single_git: Path | None = None
    bundle: Path | None = None
    gh_prs: list[dict] = []
    other_prs: list[dict] = []
    linked: dict[str, list[dict]] = {}
    meta: dict = {}
    repo_records: list[dict] = []
    written = 0

    def guard(size: int) -> None:
        nonlocal written
        written += size
        if written > 256 * 1024 * 1024:
            written = 0
            if shutil.disk_usage(work).free < MIN_FREE_BYTES:
                raise ArchiveError("not enough free disk to unpack the archive")

    try:
        with tarfile.open(archive, "r|*") as tar:
            for ti in tar:
                name = re.sub(r"^(\./)+", "", ti.name)
                if not name or name == ".":
                    continue
                _safe_parts(name)
                m = GH_GIT.match(name)
                if m:
                    key = f"{m.group(1)}/{m.group(2)}".lower()
                    names.setdefault(key, f"{m.group(1)}/{m.group(2)}")
                    root = git_dirs.setdefault(key, work / f"gh-{len(git_dirs)}.git")
                    rel = m.group(3)
                    if rel is None:
                        root.mkdir(parents=True, exist_ok=True)
                    elif ti.isdir():
                        (root / Path(*_safe_parts(rel))).mkdir(parents=True, exist_ok=True)
                    elif ti.isfile():
                        guard(_write_member(tar, ti, root / Path(*_safe_parts(rel))))
                    continue
                if name == "project.bundle":
                    if ti.isfile():
                        bundle = work / "project.bundle"
                        guard(_write_member(tar, ti, bundle))
                    continue
                m = BB_GIT.match(name)
                if m:
                    single_git = single_git or work / "bb.git"
                    rel = m.group(2)
                    if rel is None:
                        single_git.mkdir(parents=True, exist_ok=True)
                    elif ti.isdir():
                        (single_git / Path(*_safe_parts(rel))).mkdir(parents=True, exist_ok=True)
                    elif ti.isfile():
                        guard(_write_member(tar, ti, single_git / Path(*_safe_parts(rel))))
                    continue
                if not ti.isfile():
                    continue
                try:
                    if PR_FILE.match(name):
                        gh_prs += _records(_read_json(tar, ti))
                    elif LINKED_FILE.match(name):
                        linked.setdefault(name, []).extend(_records(_read_json(tar, ti)))
                    elif REPO_FILE.match(name):
                        repo_records += _records(_read_json(tar, ti))
                    elif name == GITLAB_MR_FILE:
                        other_prs += _ndjson(tar, ti)
                    elif name == GITLAB_PROJECT_FILE:
                        data = _read_json(tar, ti)
                        meta = data if isinstance(data, dict) else {}
                except ValueError as exc:
                    raise ArchiveError(f"{name}: not valid JSON ({str(exc)[:120]})") from None
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise ArchiveError(f"cannot read archive: {type(exc).__name__}: {str(exc)[:160]}") from None

    stem = re.sub(r"-\d+$", "", archive_stem(archive))
    units: list[Unit] = []
    if git_dirs:
        for key, gdir in git_dirs.items():
            unit = Unit(name=names[key], kind="github", archive=archive.name, git_dir=gdir)
            for rec in gh_prs:
                ref = rec.get("repository")
                if isinstance(ref, dict):
                    ref = ref.get("html_url") or ref.get("url")
                rkey = _url_repo(ref or "") or _url_repo(rec.get("html_url") or rec.get("url") or "")
                if rkey == key or (not rkey and len(git_dirs) == 1):
                    unit.prs.append(rec)
            for fname, recs in linked.items():
                unit.linked[fname] = [r for r in recs if linked_repo(r) in (key, "") or len(git_dirs) == 1]
            units.append(unit)
    elif bundle is not None:
        label = str(meta.get("path_with_namespace") or meta.get("path") or stem)
        units.append(Unit(name=label, kind="gitlab", archive=archive.name, bundle=bundle,
                          prs=other_prs or gh_prs, linked=linked, meta=meta))
    elif single_git is not None:
        rec = repo_records[0] if repo_records else {}
        label = str(rec.get("full_name") or stem)
        units.append(Unit(name=label, kind="bitbucket", archive=archive.name, git_dir=single_git,
                          prs=gh_prs, linked=linked, meta=rec))
    if not units:
        raise ArchiveError("no git data in the archive (expected repositories/<owner>/<repo>.git, project.bundle or <repo>.git)")
    if log:
        log.info("ARCHIVE %s: %s, %s repo(s)", archive.name, units[0].kind, len(units))
    return units


def make_clone(unit: Unit, dest: Path) -> None:
    """A normal working-tree clone of the unit's git data (what take_sample expects)."""
    src = unit.git_dir or unit.bundle
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    try:
        proc = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=", "clone", "--quiet",
             "--no-local", "--", str(src), str(dest)],
            capture_output=True, text=True, timeout=GIT_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        shutil.rmtree(dest, ignore_errors=True)
        raise ArchiveError(f"git clone of the archive's data timed out after {GIT_TIMEOUT}s") from None
    if proc.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        err = (proc.stderr or proc.stdout or "clone failed").strip().splitlines()
        raise ArchiveError(f"archive git data unreadable: {err[-1][:200] if err else proc.returncode}")


def pr_number(rec: dict) -> int | None:
    for k in ("number", "iid", "id"):
        v = rec.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int) or (isinstance(v, str) and v.strip().isdigit()):
            return int(v)
    for k in ("html_url", "url"):
        m = re.search(r"/(?:pull|pulls|pull-requests|merge_requests|pullrequests)/(\d+)(?:/|$)", str(rec.get(k) or ""))
        if m:
            return int(m.group(1))
    return None


def candidate_shas(rec: dict) -> list[str]:
    out = [rec.get(k) for k in SHA_KEYS]
    for outer, inner in (("head", "sha"), ("merge_commit", "hash"), ("merge_request_diff", "head_commit_sha"),
                         ("merge_request_diff", "merge_commit_sha")):
        node = rec.get(outer)
        if isinstance(node, dict):
            out.append(node.get(inner))
    node = ((rec.get("source") or {}).get("commit") or {}) if isinstance(rec.get("source"), dict) else {}
    out.append(node.get("hash"))
    node = ((rec.get("properties") or {}).get("mergeCommit") or {}) if isinstance(rec.get("properties"), dict) else {}
    out.append(node.get("id"))
    return [s for s in out if isinstance(s, str)]


_REF = re.compile(r"https?://[^/]+/([^/]+)/([^/]+)/(?:pull|pulls|issues)/(\d+)")


def _ref_of(value) -> tuple[str, int | None]:
    """(repo key or '', PR number) from a URL string, an id, or a small dict naming a PR."""
    if isinstance(value, str):
        m = _REF.search(value)
        if m:
            return f"{m.group(1)}/{m.group(2)}".lower(), int(m.group(3))
        return "", int(value) if value.strip().isdigit() else None
    if isinstance(value, int) and not isinstance(value, bool):
        return "", value
    if isinstance(value, dict):
        for k in ("html_url", "url"):
            if value.get(k):
                hit = _ref_of(value[k])
                if hit[1] is not None:
                    return hit
        n = pr_number(value)
        return "", n
    return "", None


def linked_repo(rec: dict) -> str:
    for k in ("pull_request", "issue", "pull_request_review"):
        if k in rec:
            repo, _ = _ref_of(rec[k])
            if repo:
                return repo
    return ""


def linked_number(rec: dict) -> int | None:
    for k in ("pull_request", "issue", "pull_request_review"):
        if k in rec:
            _, n = _ref_of(rec[k])
            if n is not None:
                return n
    return None


def collect(unit: Unit, sample_shas: set[str]) -> tuple[list[dict], dict]:
    """(relevant PR records, info) from the archive's own files. info["extra_files"] holds the linked records."""
    sample = {s.lower() for s in sample_shas}
    relevant = [r for r in unit.prs if any(pr_metadata._commit_in(s, sample) for s in candidate_shas(r))]
    numbers = {n for n in (pr_number(r) for r in relevant) if n is not None}
    extra = {}
    for fname, recs in unit.linked.items():
        kept = [r for r in recs if linked_number(r) in numbers]
        if kept:
            extra[fname] = kept
    info = {"status": "collected", "source": "archive", "archive": unit.archive, "archive_kind": unit.kind,
            "match_rule": pr_metadata.MATCH_RULE, "total_prs_seen": len(unit.prs), "relevant_prs": len(relevant),
            "extra_files": extra}
    return relevant, info
