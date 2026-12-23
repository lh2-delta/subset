#!/usr/bin/env python3
"""subset tests. Synthetic repos only; no network, no client data."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import unittest.mock
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sampler
import subset
import archive_input
import plastic
import pr_metadata
import repo_discovery
import subset_ui


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com"}
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


def make_repo(path: Path, commits: int) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    for i in range(commits):
        (path / f"f{i}.txt").write_text(f"{i}\n")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", f"c{i}")
    return path


def add_commits(repo: Path, branch: str, n: int) -> None:
    """Add n commits on `branch` (created from the current HEAD if new), then go back to where we were."""
    back = git(repo, "symbolic-ref", "--short", "HEAD")
    exists = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo).returncode == 0
    git(repo, "checkout", "-q", *([] if exists else ["-b"]), branch)
    for i in range(n):
        (repo / f"{branch.replace('/', '_')}-{i}.txt").write_text(f"{i}\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"{branch} {i}")
    if branch != back:
        git(repo, "checkout", "-q", back)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repos = self.tmp / "repos"
        make_repo(self.repos / "acme" / "big", 40)
        make_repo(self.repos / "acme" / "small", 5)
        make_repo(self.repos / "solo", 30)
        (self.repos / "empty-dir").mkdir()


class DiscoveryTests(Base):
    def test_finds_nested_and_top_level_repos(self):
        names = [t.full_name for t in subset.discover_local_repos(self.repos)]
        self.assertEqual(names, ["acme/big", "acme/small", "solo"])

    def test_parse_remote_forms(self):
        t = subset.parse_remote("acme/widgets")
        self.assertEqual((t.platform, t.clone_url), ("github", "https://github.com/acme/widgets.git"))
        t = subset.parse_remote("https://gitlab.com/grp/sub/proj.git")
        self.assertEqual((t.platform, t.full_name), ("gitlab", "grp/sub/proj"))
        t = subset.parse_remote("git@bitbucket.org:ws/r.git")
        self.assertEqual((t.platform, t.full_name), ("bitbucket", "ws/r"))
        self.assertEqual(subset.parse_remote("a/b", "gitlab", "git.example.com").clone_url,
                         "https://git.example.com/a/b.git")
        for bad in ("", "justaname", "https://github.com/onlyowner"):
            with self.assertRaises(ValueError, msg=bad):
                subset.parse_remote(bad)

    def test_token_injection_and_redaction(self):
        t = subset.parse_remote("a/b")
        url = subset.authed_url(t, {"github": "ghp_secret"})
        self.assertIn("x-access-token:ghp_secret@", url)
        self.assertNotIn("ghp_secret", subset.redact(f"fatal: {url}", {"github": "ghp_secret"}))


class JobTests(Base):
    def run_job(self, targets, **kw):
        defaults = dict(pct=10, min_commits=20, workers=2, output_dir=self.tmp / "out")
        defaults.update(kw)
        return subset.run_job(targets, **defaults)

    def test_local_run_samples_logs_and_zips(self):
        result = self.run_job(subset.discover_local_repos(self.repos))
        report = result["report"]
        self.assertEqual({e["repo"] for e in report["sampled"]}, {"acme/big", "solo"})
        self.assertEqual([e["repo"] for e in report["skipped"]], ["acme/small"])
        self.assertIn("only 5 commits", report["skipped"][0]["reason"])
        out = result["run_dir"] / "samples" / "acme__big"
        self.assertEqual(git(out, "rev-list", "--count", "HEAD"), "4")
        self.assertEqual(git(self.repos / "acme" / "big", "rev-list", "--count", "HEAD"), "40")
        names = zipfile.ZipFile(result["zip"]).namelist()
        self.assertTrue(any("/samples/acme__big/.git/" in n for n in names))
        self.assertTrue(any(n.endswith("samples/sampling_report.json") for n in names))
        self.assertTrue(any(n.endswith("logs/subset.log") for n in names))
        # The zipped sample must still be a working git repo once extracted.
        extracted = self.tmp / "unzipped"
        zipfile.ZipFile(result["zip"]).extractall(extracted)
        unzipped = next(extracted.glob("subset-*/samples/acme__big"))
        self.assertEqual(git(unzipped, "rev-list", "--count", "HEAD"), "4")
        self.assertEqual(git(unzipped, "fsck", "--full"), "")

    def test_filter_logs_unselected_and_unmatched(self):
        targets = subset.discover_local_repos(self.repos)
        result = self.run_job(targets, repo_filter=frozenset({"big", "ghost"}))
        report = result["report"]
        self.assertEqual([e["repo"] for e in report["sampled"]], ["acme/big"])
        self.assertEqual(report["selectors_matching_no_repo"], ["ghost"])
        reasons = {e["repo"]: e["reason"] for e in report["skipped"]}
        self.assertIn("not in the selected sample list", reasons["solo"])

    def test_remote_clone_path_and_clone_failure(self):
        good = subset.Target(full_name="org/cloned", clone_url=(self.repos / "acme" / "big").as_uri(), platform="github")
        bad = subset.Target(full_name="org/missing", clone_url=(self.tmp / "nope").as_uri(), platform="github")
        result = self.run_job([good, bad])
        report = result["report"]
        self.assertEqual([e["repo"] for e in report["sampled"]], ["org/cloned"])
        self.assertIn("clone failed", report["skipped"][0]["reason"])
        self.assertFalse((result["run_dir"] / "clones").exists())
        self.assertFalse(any("/clones/" in n for n in zipfile.ZipFile(result["zip"]).namelist()))

    def test_defaults_are_five_percent_and_min_twenty(self):
        self.assertEqual((subset.SAMPLE_PCT, subset.MIN_COMMITS), (5.0, 20))
        result = subset.run_job(subset.discover_local_repos(self.repos), output_dir=self.tmp / "dflt")
        report = result["report"]
        self.assertEqual((report["sample_pct"], report["min_commits"]), (5.0, 20))
        self.assertEqual(git(result["run_dir"] / "samples" / "acme__big", "rev-list", "--count", "HEAD"), "2")
        self.assertIn("below the minimum of 20", report["skipped"][0]["reason"])

    def test_no_knob_for_pct_or_min_commits(self):
        for flag in ("--pct", "--min-commits"):
            with self.assertRaises(SystemExit):
                subset.main(["--local-repos-dir", str(self.repos), flag, "10"])
        with unittest.mock.patch.dict(os.environ, {"SAMPLE": "50", "SAMPLE_MIN_COMMITS": "1"}):
            result = subset.run_job(subset.discover_local_repos(self.repos), output_dir=self.tmp / "env")
        self.assertEqual(result["report"]["sample_pct"], 5.0)
        self.assertEqual(result["report"]["sampled_count"], 2)

    def test_cli_end_to_end(self):
        rc = subset.main(["--local-repos-dir", str(self.repos), "--repo", "solo",
                          "--output-dir", str(self.tmp / "cli-out")])
        self.assertEqual(rc, 0)
        run = next((self.tmp / "cli-out").glob("subset-*/samples/solo"))
        self.assertEqual(git(run, "rev-list", "--count", "HEAD"), "2")


class FakeForge(BaseHTTPRequestHandler):
    """One server pretending to be GitHub, GitLab, Bitbucket Cloud and Data Center."""
    seen_auth: list = []

    def log_message(self, *_a):
        pass

    def send(self, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        FakeForge.seen_auth.append(
            (self.path.split("?")[0], self.headers.get("Authorization") or self.headers.get("PRIVATE-TOKEN")))
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        page = int(q.get("page", ["1"])[0])
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        if url.path == "/gh/user/repos":
            if "bad" in (self.headers.get("Authorization") or ""):
                self.send_response(401); self.end_headers(); return
            names = [f"acme/r{i:03d}" for i in range(150)] if page <= 2 else []
            chunk = names[(page - 1) * 100: page * 100]
            self.send([{"full_name": n, "clone_url": f"https://github.com/{n}.git"} for n in chunk])
        elif url.path == "/gl/api/v4/projects":
            self.send([{"path_with_namespace": "grp/sub/p1", "http_url_to_repo": "https://gl/grp/sub/p1.git"}] if page == 1 else [])
        elif url.path == "/bb/repositories":
            if "next" in q:
                self.send({"values": [{"full_name": "ws/two", "links": {"clone": [{"name": "https", "href": "https://u@bitbucket.org/ws/two.git"}]}}]})
            else:
                self.send({"values": [{"full_name": "ws/one", "links": {"clone": [{"name": "ssh", "href": "git@x"}, {"name": "https", "href": "https://u@bitbucket.org/ws/one.git"}]}}],
                           "next": f"{base}/bb/repositories?next=1"})
        elif url.path == "/dc/rest/api/1.0/repos":
            start = int(q.get("start", ["0"])[0])
            if start == 0:
                self.send({"values": [{"slug": "alpha", "project": {"key": "PROJ"}, "links": {"clone": [
                    {"name": "ssh", "href": "ssh://git@dc/proj/alpha.git"},
                    {"name": "http", "href": "https://bob@dc.example/scm/proj/alpha.git"}]}}],
                    "isLastPage": False, "nextPageStart": 1})
            else:
                self.send({"values": [{"slug": "beta", "project": {"key": "~USER"}, "links": {"clone": [
                    {"name": "http", "href": "https://dc.example/scm/~user/beta.git"}]}}], "isLastPage": True})
        else:
            self.send_response(404); self.end_headers()


class ForgeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        FakeForge.seen_auth = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeForge)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(setattr, repo_discovery, "GITHUB_API", repo_discovery.GITHUB_API)
        self.addCleanup(setattr, repo_discovery, "BITBUCKET_CLOUD_API", repo_discovery.BITBUCKET_CLOUD_API)
        repo_discovery.GITHUB_API = f"{self.base}/gh"
        repo_discovery.BITBUCKET_CLOUD_API = f"{self.base}/bb"

    def test_github_paginates(self):
        found = repo_discovery.discover_remote("github", "tok")
        self.assertEqual(len(found), 150)
        self.assertEqual(found[0].full_name, "acme/r000")
        self.assertEqual(found[0].platform, "github")
        self.assertIn(("/gh/user/repos", "Bearer tok"), FakeForge.seen_auth)

    def test_gitlab_uses_private_token_header(self):
        found = repo_discovery.discover_remote("gitlab", "glpat", host=self.base + "/gl")
        self.assertEqual([t.full_name for t in found], ["grp/sub/p1"])
        self.assertIn(("/gl/api/v4/projects", "glpat"), FakeForge.seen_auth)

    def test_bitbucket_cloud_follows_next_and_strips_userinfo(self):
        found = repo_discovery.discover_remote("bitbucket", "tok")
        self.assertEqual([t.full_name for t in found], ["ws/one", "ws/two"])
        self.assertEqual(found[0].clone_url, "https://bitbucket.org/ws/one.git")

    def test_bitbucket_data_center(self):
        found = repo_discovery.discover_remote("bitbucket_dc", "pat", host=self.base + "/dc/")
        self.assertEqual([t.full_name for t in found], ["PROJ/alpha", "~USER/beta"])
        self.assertEqual(found[0].clone_url, "https://dc.example/scm/proj/alpha.git")
        self.assertEqual(found[0].platform, "bitbucket_dc")
        self.assertIn(("/dc/rest/api/1.0/repos", "Bearer pat"), FakeForge.seen_auth)

    def test_errors_are_readable_and_token_free(self):
        with self.assertRaisesRegex(repo_discovery.DiscoveryError, "token was rejected"):
            repo_discovery.discover_remote("github", "bad-token")
        with self.assertRaisesRegex(repo_discovery.DiscoveryError, "No GitHub token"):
            repo_discovery.discover_remote("github", "")
        with self.assertRaisesRegex(repo_discovery.DiscoveryError, "server URL"):
            repo_discovery.discover_remote("bitbucket_dc", "pat", host="")
        with self.assertRaisesRegex(repo_discovery.DiscoveryError, "not found"):
            repo_discovery.discover_remote("bitbucket_dc", "pat", host=self.base + "/nope")

    def test_dc_clone_uses_bearer_header_not_url(self):
        t = subset.Target("PROJ/alpha", clone_url="https://dc.example/scm/proj/alpha.git", platform="bitbucket_dc")
        self.assertEqual(subset.authed_url(t, {"bitbucket_dc": "pat"}), "https://dc.example/scm/proj/alpha.git")
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
        subset.git_config_env(env, [("http.extraHeader", "Authorization: Bearer pat"), ("http.sslVerify", "false")])
        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.extraHeader")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "safe.directory")

    def test_tokens_file_routes_dc_keys(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "tokens"
            f.write_text("bitbucket_token=cloud\nbitbucket_dc_token=dc1\ngithub_data=gh\nbitbucket_server=srv\n")
            saved = {k: os.environ.pop(k, None) for k in ("BITBUCKET_TOKEN", "BITBUCKET_DC_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")}
            try:
                tokens = subset.parse_tokens_file(f)
            finally:
                os.environ.update({k: v for k, v in saved.items() if v})
        self.assertEqual(tokens, {"bitbucket": "cloud", "bitbucket_dc": "dc1", "github": "gh"})

    def test_cli_discover_list_only(self):
        from io import StringIO
        from unittest import mock
        with mock.patch("sys.stdout", new=StringIO()) as out, mock.patch.dict(os.environ, {"BITBUCKET_DC_TOKEN": "pat"}):
            rc = subset.main(["--discover", "bitbucket-dc", "--host", self.base + "/dc", "--list-only",
                              "--tokens-file", "/nonexistent"])
        self.assertEqual(rc, 0)
        self.assertIn("PROJ/alpha", out.getvalue())


def commit_dated(path: Path, name: str, date: str) -> None:
    (path / name).write_text(name)
    git(path, "add", "-A")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com",
           "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    subprocess.run(["git", "commit", "-q", "-m", name], cwd=path, check=True, capture_output=True, env=env)


class HardeningTests(Base):
    def sample(self, source: Path, pct: float = 10, min_commits: int = 20, disposable: bool = False):
        import logging
        run_dir = self.tmp / "run"
        ok = sampler.take_sample(repo_name=source.name, slug=source.name, source=source,
                                 disposable=disposable, run_dir=run_dir, pct=pct,
                                 min_commits=min_commits, log=logging.getLogger("t"))
        out = run_dir / "samples" / source.name
        reason = ""
        log = run_dir / "samples" / sampler.LOG_NAME
        if log.is_file():
            reason = json.loads(log.read_text().splitlines()[-1]).get("reason", "")
        return ok, out, reason

    def test_skewed_dates_do_not_leak_history(self):
        repo = self.tmp / "skew"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        for i in range(40):  # each later commit has an OLDER date
            commit_dated(repo, f"f{i}", f"{2020 - i}-01-01T00:00:00Z")
        ok, out, _ = self.sample(repo)
        self.assertTrue(ok)
        self.assertEqual(git(out, "rev-list", "--count", "--all"), "4")
        self.assertEqual(git(out, "log", "-1", "--format=%s"), "f3")

    def test_merge_history_never_exceeds_keep(self):
        repo = make_repo(self.tmp / "merge", 10)
        git(repo, "checkout", "-q", "-b", "side", "HEAD~5")
        for i in range(8):
            (repo / f"s{i}").write_text("s")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", f"s{i}")
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
        for i in range(25):
            (repo / f"m{i}").write_text("m")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", f"m{i}")
        total = int(git(repo, "rev-list", "--count", "main"))
        ok, out, _ = self.sample(repo, pct=30)
        self.assertTrue(ok)
        keep = -(-total * 30 // 100)
        self.assertLessEqual(int(git(out, "rev-list", "--count", "--all")), keep)

    def test_all_extra_refs_and_remotes_are_dropped(self):
        repo = make_repo(self.tmp / "refs", 40)
        late = git(repo, "rev-parse", "HEAD")
        git(repo, "tag", "-a", "v1", "-m", "x")
        (repo / "wip").write_text("w")
        git(repo, "add", "wip")
        git(repo, "stash", "-q")
        git(repo, "notes", "add", "-m", "n", "HEAD")
        git(repo, "update-ref", "refs/pull/1/head", late)
        git(repo, "update-ref", "refs/original/refs/heads/main", late)
        git(repo, "update-ref", "refs/remotes/upstream/main", late)
        git(repo, "remote", "add", "upstream", "https://user:pw@example.invalid/x.git")
        git(repo, "config", "branch.main.remote", "upstream")
        (repo / ".git" / "FETCH_HEAD").write_text(late + "\t\turl\n")
        (repo / ".git" / "ORIG_HEAD").write_text(late + "\n")
        ok, out, reason = self.sample(repo)
        self.assertTrue(ok, reason)
        refs = git(out, "for-each-ref", "--format=%(refname)").splitlines()
        self.assertEqual(refs, ["refs/heads/sample10pct"])
        self.assertEqual(git(out, "rev-list", "--count", "--all"), "4")
        cfg = (out / ".git" / "config").read_text()
        self.assertNotIn("pw@", cfg)
        self.assertNotIn("remote", cfg)
        self.assertFalse((out / ".git" / "FETCH_HEAD").exists())
        self.assertFalse((out / ".git" / "ORIG_HEAD").exists())
        # post-cutoff commit objects are physically gone, not just unreachable
        missing = subprocess.run(["git", "cat-file", "-e", late], cwd=out)
        self.assertNotEqual(missing.returncode, 0)

    def test_lfs_objects_removed(self):
        repo = make_repo(self.tmp / "lfs", 40)
        blob = repo / ".git" / "lfs" / "objects" / "ab" / "cd" / "abcdef"
        blob.parent.mkdir(parents=True)
        blob.write_text("post-cutoff blob")
        ok, out, reason = self.sample(repo)
        self.assertTrue(ok, reason)
        self.assertFalse((out / ".git" / "lfs").exists())
        self.assertTrue(blob.exists(), "source repo must stay untouched")

    def test_shallow_clone_is_skipped(self):
        full = make_repo(self.tmp / "full", 40)
        shallow = self.tmp / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "30", full.as_uri(), str(shallow)],
                       check=True, capture_output=True)
        ok, _, reason = self.sample(shallow, min_commits=20)
        self.assertFalse(ok)
        self.assertIn("shallow", reason)

    def test_default_branch_prefers_main_over_checked_out_feature(self):
        repo = make_repo(self.tmp / "feat", 40)
        git(repo, "checkout", "-q", "-b", "feature")
        for i in range(10):
            (repo / f"x{i}").write_text("x")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", f"x{i}")
        ok, out, reason = self.sample(repo)
        self.assertTrue(ok, reason)
        manifest = json.loads((out / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual((manifest["branch_sampled"], manifest["total_commits"]), ("main", 40))
        self.assertIn("main", manifest["branch_chosen_by"])

    def test_source_hooks_and_fsmonitor_never_run(self):
        repo = make_repo(self.tmp / "evil", 40)
        marker = self.tmp / "ran"
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        mon = self.tmp / "mon.sh"
        mon.write_text(f"#!/bin/sh\ntouch {marker}\nprintf '\\0'\n")
        mon.chmod(0o755)
        git(repo, "config", "core.hooksPath", str(hooks))
        git(repo, "config", "core.fsmonitor", str(mon))
        marker.unlink(missing_ok=True)
        ok, out, reason = self.sample(repo)
        self.assertTrue(ok, reason)
        self.assertFalse(marker.exists())
        cfg = (out / ".git" / "config").read_text().lower()
        self.assertNotIn("hookspath", cfg)
        self.assertNotIn("fsmonitor", cfg)

    def test_fsck_failure_is_a_skip(self):
        repo = make_repo(self.tmp / "bad", 40)
        real = sampler._git

        def fake(args, cwd, check=True, timeout=sampler.GIT_TIMEOUT_SECONDS):
            if args[:1] == ["fsck"]:
                return subprocess.CompletedProcess(args, 1, "broken link", "")
            return real(args, cwd, check, timeout)

        with unittest.mock.patch.object(sampler, "_git", fake):
            ok, out, reason = self.sample(repo)
        self.assertFalse(ok)
        self.assertIn("fsck", reason)
        self.assertFalse(out.exists())

    def test_zip_stores_symlinks_not_targets(self):
        secret = self.tmp / "host-secret"
        secret.write_text("TOPSECRET")
        run_dir = self.tmp / "subset-x"
        (run_dir / "samples").mkdir(parents=True)
        (run_dir / "samples" / "link").symlink_to(secret)
        (run_dir / "samples" / "dirlink").symlink_to(self.tmp, target_is_directory=True)
        (run_dir / "samples" / "real.txt").write_text("ok")
        with zipfile.ZipFile(subset.zip_run_dir(run_dir)) as zf:
            names = zf.namelist()
            self.assertEqual(zf.read("subset-x/samples/link"), str(secret).encode())
            self.assertEqual(zf.getinfo("subset-x/samples/link").external_attr >> 28, 0o12)
            self.assertIn("subset-x/samples/dirlink", names)
            self.assertFalse(any(n.startswith("subset-x/samples/dirlink/") for n in names))
            self.assertEqual(zf.read("subset-x/samples/real.txt"), b"ok")
            self.assertNotIn(b"TOPSECRET", b"".join(zf.read(n) for n in names if not n.endswith("/")))


class RepoSelectionTests(Base):
    def test_parent_that_is_a_repo_does_not_hijack_selection(self):
        parent = make_repo(self.tmp / "parent", 3)
        make_repo(parent / "child", 40)
        self.assertEqual([t.full_name for t in subset.discover_local_repos(parent)], ["parent"])
        got = subset.resolve_local_selectors(parent, ["child"])
        self.assertEqual([t.full_name for t in got], ["child"])
        self.assertEqual(got[0].local_path, parent.resolve() / "child")

    def test_ambiguous_bare_name_errors(self):
        make_repo(self.repos / "other" / "big", 30)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            subset.resolve_local_selectors(self.repos, ["big"])
        got = subset.resolve_local_selectors(self.repos, ["acme/big"])
        self.assertEqual([t.full_name for t in got], ["acme/big"])
        rc = subset.main(["--local-repos-dir", str(self.repos), "--repo", "big",
                          "--output-dir", str(self.tmp / "o")])
        self.assertEqual(rc, 2)

    def test_squirrel_style_invocation_samples_exact_repo(self):
        parent = make_repo(self.tmp / "parent2", 3)
        make_repo(parent / "child", 40)
        rc = subset.main(["--local-repos-dir", str(parent), "--repo", "child",
                          "--output-dir", str(self.tmp / "o2")])
        self.assertEqual(rc, 0)
        out = next((self.tmp / "o2").glob("subset-*/samples/child"))
        self.assertEqual(git(out, "rev-list", "--count", "HEAD"), "2")

    def test_repo_path(self):
        rc = subset.main(["--repo-path", str(self.repos / "solo"), "--output-dir", str(self.tmp / "o3")])
        self.assertEqual(rc, 0)
        self.assertTrue(next((self.tmp / "o3").glob("subset-*/samples/solo")).is_dir())
        self.assertEqual(subset.main(["--repo-path", str(self.tmp / "nope")]), 2)


class UiTests(Base):
    def setUp(self):
        super().setUp()
        subset.DEFAULT_OUTPUT = self.tmp / "ui-out"
        subset_ui.STATE.update(running=False, progress={}, error=None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), subset_ui.Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def post(self, path, **fields):
        data = urllib.parse.urlencode({"csrf_token": subset_ui.CSRF_TOKEN, **fields}, doseq=True).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, data=data)) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_page_and_csrf(self):
        html = urllib.request.urlopen(self.base + "/").read().decode()
        self.assertIn("Create samples", html)
        self.assertNotIn("How much", html)
        self.assertNotIn('name="pct"', html)
        self.assertIn("first 5%", html)
        self.assertNotIn("__", html.replace("__init__", ""))
        req = urllib.request.Request(self.base + "/start", data=b"pct=5")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 403)

    def test_discover_and_validation(self):
        code, body = self.post("/discover", local_dir=str(self.repos))
        self.assertEqual(json.loads(body)["items"], ["acme/big", "acme/small", "solo"])
        self.assertEqual(self.post("/discover", local_dir=str(self.tmp / "none"))[0], 400)
        self.assertEqual(self.post("/start")[0], 400)  # nothing to sample
        self.assertEqual(self.post("/start", remote_repos="github|never-detected")[0], 400)

    def test_detect_then_sample_ticked_remote(self):
        # a "detected" remote that is really a local bare-ish clone reachable by file://
        src = self.repos / "acme" / "big"
        subset_ui.STATE["detected"] = {
            "github|org/cloned": subset.Target("org/cloned", clone_url=src.as_uri(), platform="github"),
            "github|org/other": subset.Target("org/other", clone_url=src.as_uri(), platform="github"),
        }
        code, _ = self.post("/start", remote_repos=["github|org/cloned"])
        self.assertEqual(code, 200)
        for _ in range(100):
            snap = json.loads(urllib.request.urlopen(self.base + "/status").read())
            if snap["progress"].get("finished") and not snap["running"]:
                break
            threading.Event().wait(0.2)
        self.assertEqual((snap["progress"]["total"], snap["progress"]["sampled"]), (1, 1))

    def test_detect_endpoint_errors(self):
        code, body = self.post("/detect", platform="bitbucket_dc", token="x")
        self.assertEqual(code, 400)
        self.assertIn("server URL", json.loads(body)["error"])
        code, body = self.post("/detect", platform="nope")
        self.assertEqual(code, 400)

    def test_full_run_via_ui(self):
        code, _ = self.post("/start", local_dir=str(self.repos), pct="50", min_commits="1",
                            local_repos=["acme/big"])
        self.assertEqual(code, 200)
        for _ in range(100):
            snap = json.loads(urllib.request.urlopen(self.base + "/status").read())
            if snap["progress"].get("finished") and not snap["running"]:
                break
            threading.Event().wait(0.2)
        self.assertEqual((snap["progress"]["sampled"], snap["progress"]["skipped"]), (1, 0))
        zipped = urllib.request.urlopen(self.base + "/download").read()
        self.assertTrue(zipped.startswith(b"PK"))


FAKE_CM = r"""#!/usr/bin/env python3
import os, shutil, sys
a = sys.argv[1:]
store = os.environ["FAKE_CM_STORE"]
if a[:2] == ["repo", "list"]:
    if a[2] == "down:8087":
        sys.exit("Error: Connection refused")
    print("game\nengine@" + a[2])
elif a[:2] == ["find", "branch"]:
    print("/main\n/main/task001")
elif a[0] == "fast-export":
    name = a[1].split("@", 1)[0]
    src = os.path.join(store, name + ".fe")
    if not os.path.exists(src):
        sys.exit("Error: The repository '" + name + "' does not exist.")
    shutil.copy(src, a[2])
else:
    sys.exit("Error: unknown command")
"""


def make_export(repo: Path, out: Path, branch: str = "master", child_commits: int = 0) -> Path:
    """A `cm fast-export`-like stream: Plastic's /main arrives as `branch`, plus a child branch."""
    git(repo, "branch", "-m", branch)
    git(repo, "branch", "main-task001")
    if child_commits:
        add_commits(repo, "main-task001", child_commits)
    out.write_bytes(subprocess.run(["git", "fast-export", "--all"], cwd=repo, check=True, capture_output=True).stdout)
    return out


class PlasticTests(Base):
    def setUp(self):
        super().setUp()
        self.store = self.tmp / "plastic-store"
        self.store.mkdir()
        make_export(make_repo(self.tmp / "src-game", 40), self.store / "game.fe")
        make_export(make_repo(self.tmp / "src-engine", 25), self.store / "engine.fe", branch="main")
        make_export(make_repo(self.tmp / "src-odd", 30), self.store / "odd.fe", branch="trunk-only")
        cm = self.tmp / "bin" / "cm"
        cm.parent.mkdir()
        cm.write_text(FAKE_CM)
        cm.chmod(0o755)
        patcher = unittest.mock.patch.dict(os.environ, {"PLASTIC_CM": str(cm), "FAKE_CM_STORE": str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_job(self, targets):
        return subset.run_job(targets, pct=5, min_commits=20, workers=2, output_dir=self.tmp / "out")

    def test_parse_repspec(self):
        t = plastic.parse_repspec("game@plastic.example.com:8087")
        self.assertEqual((t.full_name, t.clone_url, t.platform),
                         ("plastic.example.com:8087/game", "game@plastic.example.com:8087", "plastic"))
        self.assertEqual(plastic.parse_repspec("rep:art@studio@cloud").clone_url, "art@studio@cloud")
        for bad in ("game", "@server", "a b@c", ""):
            with self.assertRaises(ValueError):
                plastic.parse_repspec(bad)

    def test_server_repo_is_exported_imported_and_sampled(self):
        result = self.run_job([plastic.parse_repspec("game@srv:8087"), plastic.parse_repspec("engine@srv:8087")])
        report = result["report"]
        self.assertEqual({e["repo"]: e["sampled_commits"] for e in report["sampled"]},
                         {"srv:8087/game": 2, "srv:8087/engine": 2})
        out = result["run_dir"] / "samples" / "srv__8087__game"
        manifest = json.loads((out / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual((manifest["source_vcs"], manifest["plastic_repspec"], manifest["total_commits"]),
                         ("plastic", "game@srv:8087", 40))
        self.assertEqual(manifest["branch_sampled"], "master")
        self.assertEqual(git(out, "for-each-ref", "--format=%(refname)"), "refs/heads/sample5pct")  # child branch gone
        self.assertEqual(git(out, "fsck", "--full"), "")
        self.assertFalse((result["run_dir"] / "clones").exists())  # export files and imports cleaned up

    def test_failures_are_logged_not_raised(self):
        result = self.run_job([plastic.parse_repspec("ghost@srv:8087"), plastic.parse_repspec("odd@srv:8087")])
        reasons = {e["repo"]: e["reason"] for e in result["report"]["skipped"]}
        self.assertIn("does not exist", reasons["srv:8087/ghost"])
        self.assertIn("no main branch", reasons["srv:8087/odd"])
        with unittest.mock.patch.dict(os.environ, {"PLASTIC_CM": str(self.tmp / "no-such-cm")}):
            result = self.run_job([plastic.parse_repspec("game@srv:8087")])
        self.assertIn("`cm` is not installed", result["report"]["skipped"][0]["reason"])

    def test_list_repos(self):
        self.assertEqual([t.full_name for t in plastic.list_repos("srv:8087")], ["srv:8087/engine", "srv:8087/game"])
        with self.assertRaisesRegex(plastic.PlasticError, "Connection refused"):
            plastic.list_repos("down:8087")
        with self.assertRaises(plastic.PlasticError):
            plastic.list_repos(" ")

    def test_local_folder_finds_workspaces_and_export_files(self):
        shutil.copy(self.store / "game.fe", self.repos / "acme" / "game.fe")
        ws = self.repos / "studio" / "engine-ws"
        (ws / ".plastic").mkdir(parents=True)
        (ws / ".plastic" / "plastic.selector").write_text('repository "engine@srv:8087"\n  path "/"\n    smartbranch "/main"\n')
        bare = self.repos / "studio" / "no-selector"
        (bare / ".plastic").mkdir(parents=True)
        (self.repos / "notes.fe").write_text("not a stream")
        found = {t.full_name: t for t in subset.discover_local_repos(self.repos)}
        self.assertEqual(sorted(found), ["acme/big", "acme/game", "acme/small", "solo", "studio/engine-ws", "studio/no-selector"])
        self.assertEqual((found["acme/game"].platform, found["studio/engine-ws"].clone_url),
                         ("plastic_export", "engine@srv:8087"))
        report = self.run_job([found["acme/game"], found["studio/engine-ws"], found["studio/no-selector"]])["report"]
        self.assertEqual(sorted(e["repo"] for e in report["sampled"]), ["acme/game", "studio/engine-ws"])
        self.assertIn("plastic.selector", report["skipped"][0]["reason"])
        self.assertTrue((self.repos / "acme" / "game.fe").is_file())  # the user's file is never moved

    def test_cli_plastic_options(self):
        out = self.tmp / "cli-out"
        self.assertEqual(subset.main(["--plastic-export", str(self.store / "game.fe"), "--output-dir", str(out)]), 0)
        self.assertEqual(subset.main(["--plastic", "engine@srv:8087", "--output-dir", str(out)]), 0)
        self.assertEqual(subset.main(["--plastic", "nonsense", "--output-dir", str(out)]), 2)
        self.assertEqual(subset.main(["--plastic-export", str(self.tmp / "missing.fe"), "--output-dir", str(out)]), 2)
        out2 = self.tmp / "cli-out2"  # run folders are named per second, so keep this run apart
        self.assertEqual(subset.main(["--plastic-server", "srv:8087", "--repo", "game", "--output-dir", str(out2)]), 0)
        report = json.loads(next(out2.glob("subset-*/samples/sampling_report.json")).read_text())
        self.assertEqual([e["repo"] for e in report["sampled"]], ["srv:8087/game"])
        self.assertEqual(subset.main(["--plastic-server", "down:8087", "--output-dir", str(out)]), 2)

    def test_ui_detects_plastic_without_token(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), subset_ui.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        subset_ui.STATE.update(detected={}, running=False, progress={}, error=None)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        data = urllib.parse.urlencode({"csrf_token": subset_ui.CSRF_TOKEN, "platform": "plastic", "host": "srv:8087"}).encode()
        body = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/detect", data=data)).read())
        self.assertEqual([i["key"] for i in body["items"]], ["plastic|srv:8087/engine", "plastic|srv:8087/game"])
        self.assertIn("Plastic SCM", urllib.request.urlopen(base + "/").read().decode())

    def test_branch_candidates_and_resolve(self):
        self.assertEqual(plastic._branch_candidates("/main/task001"), ["main/task001", "main-task001", "task001"])
        clone = self.tmp / "imp"
        plastic.import_stream(self.store / "game.fe", clone)
        self.assertIsNone(plastic.resolve_branch(clone, None))
        self.assertIsNone(plastic.resolve_branch(clone, "/main"))
        self.assertEqual(plastic.resolve_branch(clone, "main/task001"), "main-task001")
        with self.assertRaisesRegex(plastic.PlasticError, "not found in the Plastic export.*main-task001"):
            plastic.resolve_branch(clone, "main/nope")

    def test_child_branch_is_sampled(self):
        make_export(make_repo(self.tmp / "src-story", 30), self.store / "story.fe", child_commits=30)
        result = subset.run_job([plastic.parse_repspec("story@srv:8087"), plastic.parse_repspec("game@srv:8087")],
                                pct=5, min_commits=20, workers=2, output_dir=self.tmp / "out",
                                branch=sampler.normalise_branch("/main/task001"))
        report = result["report"]
        self.assertEqual({e["repo"]: e["branch"] for e in report["sampled"]},
                         {"srv:8087/story": "main-task001", "srv:8087/game": "main-task001"})
        manifest = json.loads((result["run_dir"] / "samples" / "srv__8087__story" / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual((manifest["plastic_branch"], manifest["branch_sampled"], manifest["total_commits"]),
                         ("/main/task001", "main-task001", 60))
        self.assertEqual(report["branch"], "main/task001")

    def test_missing_plastic_branch_is_a_skip_and_main_needs_no_main(self):
        targets = [plastic.parse_repspec("game@srv:8087"), plastic.parse_repspec("odd@srv:8087")]
        result = subset.run_job(targets, pct=5, min_commits=20, workers=1, output_dir=self.tmp / "out",
                                repo_branches={"game": "main/nope", "odd": "trunk-only"})
        report = result["report"]
        self.assertEqual([e["repo"] for e in report["sampled"]], ["srv:8087/odd"])  # no /main needed for another branch
        skip = report["skipped"][0]
        self.assertIn("branch 'main/nope' not found in the Plastic export", skip["reason"])
        self.assertEqual(skip["requested_branch"], "main/nope")
        found = {e["repo"]: e for e in report["sampled"]}
        self.assertEqual(found["srv:8087/odd"]["branch"], "trunk-only")

    def test_plastic_list_branches(self):
        self.assertEqual(subset.list_branches(plastic.parse_repspec("game@srv:8087")), (["/main", "/main/task001"], "/main"))
        self.assertEqual(subset.list_branches(plastic.export_target("g", self.store / "game.fe")), ([], "/main"))


class BranchTests(Base):
    """--branch / --repo-branch / [branch=X] / UI branch picker. acme/big has `develop` = main + 20 commits."""

    def setUp(self):
        super().setUp()
        add_commits(self.repos / "acme" / "big", "develop", 20)

    def run_job(self, targets, **kw):
        return subset.run_job(targets, **{**dict(pct=10, min_commits=20, workers=2, output_dir=self.tmp / "out"), **kw})

    def manifest(self, result, slug):
        return json.loads((result["run_dir"] / "samples" / slug / "SAMPLE_MANIFEST.json").read_text())

    def test_default_branch_unchanged_without_option(self):
        result = self.run_job(subset.discover_local_repos(self.repos))
        m = self.manifest(result, "acme__big")
        self.assertEqual((m["branch_sampled"], m["total_commits"], m["reachable_commits_in_sample"]), ("main", 40, 4))
        self.assertEqual(result["report"]["branch"], "default")
        self.assertEqual({e["repo"]: e["branch"] for e in result["report"]["sampled"]}, {"acme/big": "main", "solo": "main"})

    def test_branch_for_every_repo_and_missing_branch_is_a_skip(self):
        result = self.run_job(subset.discover_local_repos(self.repos), branch="develop")
        m = self.manifest(result, "acme__big")
        self.assertEqual((m["branch_sampled"], m["branch_chosen_by"], m["total_commits"]), ("develop", "requested", 60))
        out = result["run_dir"] / "samples" / "acme__big"
        self.assertEqual(git(out, "rev-list", "--count", "HEAD"), "6")
        self.assertEqual(git(out, "for-each-ref", "--format=%(refname)"), "refs/heads/sample10pct")
        self.assertEqual(git(self.repos / "acme" / "big", "symbolic-ref", "--short", "HEAD"), "main")  # source untouched
        skipped = {e["repo"]: e for e in result["report"]["skipped"]}
        self.assertEqual(skipped["solo"]["reason"], "branch 'develop' not found (branches: main)")
        self.assertEqual(skipped["solo"]["requested_branch"], "develop")
        self.assertFalse((result["run_dir"] / "samples" / "solo").exists())  # never a silent fallback to main
        self.assertEqual(result["report"]["branch"], "develop")

    def test_per_repo_branch_wins(self):
        targets = subset.discover_local_repos(self.repos)
        result = self.run_job(targets, branch="nope", repo_branches={"big": "develop", "solo": "main", "ghost": "x"})
        self.assertEqual({e["repo"]: e["branch"] for e in result["report"]["sampled"]}, {"acme/big": "develop", "solo": "main"})
        self.assertIn("branch 'nope' not found", result["report"]["skipped"][0]["reason"])
        self.assertIn("--repo-branch names matching no repo: ghost",
                      (result["run_dir"] / "logs" / "subset.log").read_text())
        pinned = subset.Target("acme/big", local_path=self.repos / "acme" / "big", branch="main")
        result = self.run_job([pinned], output_dir=self.tmp / "out2", repo_branches={"big": "develop"})
        self.assertEqual(result["report"]["sampled"][0]["branch"], "main")  # Target.branch beats --repo-branch

    def test_remote_clone_samples_remote_tracking_branch(self):
        url = (self.repos / "acme" / "big").as_uri()
        good = subset.Target("org/dev", clone_url=url, platform="github", branch="develop")
        bad = subset.Target("org/gone", clone_url=url, platform="github", branch="release")
        report = self.run_job([good, bad])["report"]
        self.assertEqual([(e["repo"], e["branch"], e["total_commits"]) for e in report["sampled"]], [("org/dev", "develop", 60)])
        self.assertEqual(report["skipped"][0]["reason"], "branch 'release' not found (branches: develop, main)")

    def test_branch_name_parsing(self):
        self.assertIsNone(sampler.normalise_branch("  "))
        self.assertEqual(sampler.normalise_branch("refs/heads/release/2.0"), "release/2.0")
        self.assertEqual(sampler.normalise_branch("/main/task001"), "main/task001")
        for bad in ("-x", "a..b", "a b", "x~1", "/"):
            with self.assertRaises(sampler.SampleConfigError, msg=bad):
                sampler.normalise_branch(bad)
        self.assertEqual(sampler.parse_repo_branches(["Acme/Big=develop"]), {"acme/big": "develop"})
        for bad in (["big"], ["=dev"], ["big="], ["big=-x"]):
            with self.assertRaises(sampler.SampleConfigError, msg=bad):
                sampler.parse_repo_branches(bad)
        t = subset.parse_remote("acme/widgets [branch=release/2.0]")
        self.assertEqual((t.full_name, t.branch), ("acme/widgets", "release/2.0"))
        self.assertIsNone(subset.parse_remote("acme/widgets [some note]").branch)
        with self.assertRaises(ValueError):
            subset.parse_remote("acme/widgets [branch=a..b]")

    def test_cli_branch_options(self):
        out = self.tmp / "cli"
        rc = subset.main(["--local-repos-dir", str(self.repos), "--branch", "develop", "--repo-branch", "solo=main",
                          "--output-dir", str(out)])
        self.assertEqual(rc, 0)
        report = json.loads(next(out.glob("subset-*/samples/sampling_report.json")).read_text())
        self.assertEqual({e["repo"]: e["branch"] for e in report["sampled"]}, {"acme/big": "develop", "solo": "main"})
        self.assertEqual(report["repo_branches"], {"solo": "main"})
        self.assertEqual(subset.main(["--local-repos-dir", str(self.repos), "--branch=-rf"]), 2)
        self.assertEqual(subset.main(["--local-repos-dir", str(self.repos), "--repo-branch", "solo"]), 2)

    def test_list_branches(self):
        big = self.repos / "acme" / "big"
        self.assertEqual(subset.list_branches(subset.Target("acme/big", local_path=big)), (["develop", "main"], "main"))
        remote = subset.Target("org/x", clone_url=big.as_uri(), platform="github")
        self.assertEqual(subset.list_branches(remote, {}), (["develop", "main"], "main"))
        with self.assertRaisesRegex(RuntimeError, "listing branches failed"):
            subset.list_branches(subset.Target("org/y", clone_url=(self.tmp / "nope").as_uri(), platform="github"))


class UiBranchTests(UiTests):
    """Runs UiTests again too, so keep this one small."""

    def setUp(self):
        super().setUp()
        add_commits(self.repos / "acme" / "big", "develop", 20)

    def wait(self):
        for _ in range(150):
            snap = json.loads(urllib.request.urlopen(self.base + "/status").read())
            if snap["progress"].get("finished") and not snap["running"]:
                return snap
            threading.Event().wait(0.2)
        self.fail("run did not finish")

    def test_branches_endpoint(self):
        code, body = self.post("/branches", kind="local", local_dir=str(self.repos), name="acme/big")
        self.assertEqual((code, json.loads(body)), (200, {"branches": ["develop", "main"], "default": "main"}))
        subset_ui.STATE["detected"] = {"github|org/x": subset.Target("org/x", clone_url=(self.repos / "solo").as_uri(),
                                                                    platform="github")}
        code, body = self.post("/branches", kind="remote", key="github|org/x")
        self.assertEqual((code, json.loads(body)), (200, {"branches": ["main"], "default": "main"}))
        self.assertEqual(self.post("/branches", kind="remote", key="github|unknown")[0], 400)
        self.assertEqual(self.post("/branches", kind="local", local_dir=str(self.repos), name="nope")[0], 400)

    def test_start_with_global_and_per_repo_branch(self):
        self.assertEqual(self.post("/start", local_dir=str(self.repos), branch="a..b")[0], 400)
        code, _ = self.post("/start", local_dir=str(self.repos), local_repos=["acme/big", "solo"],
                            branch="develop", **{"lbranch:solo": "main", "lbranch:acme/small": "ignored"})
        self.assertEqual(code, 200)
        self.wait()
        run_dir = Path(subset_ui.snapshot()["progress"]["run_dir"])
        report = json.loads((run_dir / "samples" / "sampling_report.json").read_text())
        self.assertEqual({e["repo"]: e["branch"] for e in report["sampled"]}, {"acme/big": "develop", "solo": "main"})
        html = urllib.request.urlopen(self.base + "/").read().decode()
        self.assertIn('name="branch"', html)
        self.assertIn("/branches", html)


class CommitCapTests(Base):
    def test_cap_is_200_and_applies_when_five_percent_is_more(self):
        self.assertEqual(subset.MAX_COMMITS, 200)
        big = self.tmp / "huge"
        big.mkdir()
        git(big, "init", "-q", "-b", "main")
        stream = "".join(
            f"commit refs/heads/main\ncommitter t <t@e.com> {1700000000 + i} +0000\n"
            f"data 2\nc{i % 10}\n\n"
            for i in range(4100))
        subprocess.run(["git", "fast-import", "--quiet"], cwd=big, input=stream, text=True, check=True)
        result = subset.run_job([subset.Target("huge", local_path=big)], output_dir=self.tmp / "cap")
        sample = result["run_dir"] / "samples" / "huge"
        self.assertEqual(git(sample, "rev-list", "--count", "HEAD"), "200")  # 5% of 4100 = 205
        manifest = json.loads((sample / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual((manifest["max_commits"], manifest["capped_by_max_commits"]), (200, True))
        self.assertEqual(result["report"]["max_commits"], 200)

    def test_smaller_of_pct_and_cap_wins(self):
        result = subset.run_job(subset.discover_local_repos(self.repos), output_dir=self.tmp / "small")
        manifest = json.loads((result["run_dir"] / "samples" / "acme__big" / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual((manifest["cutoff_commit_index"], manifest["capped_by_max_commits"]), (2, False))

    def test_explicit_lower_cap(self):
        result = subset.run_job([subset.Target("solo", local_path=self.repos / "solo")], pct=50, max_commits=7,
                                output_dir=self.tmp / "low")
        self.assertEqual(git(result["run_dir"] / "samples" / "solo", "rev-list", "--count", "HEAD"), "7")


class PrMetadataTests(Base):
    def prs_for(self, shas):
        # PR 1 merged into the sample, PR 2 head commit inside it (short sha), PR 3 outside, PR 4 no shas
        return [
            ({"number": 1, "title": "in"}, [shas[3], "0" * 40]),
            ({"number": 2, "title": "head in"}, [None, shas[5][:10]]),
            ({"number": 3, "title": "out"}, ["1" * 40, "2" * 40]),
            ({"number": 4, "title": "none"}, [None, None]),
        ]

    def target(self, platform="github"):
        return subset.Target("org/cloned", clone_url=(self.repos / "solo").as_uri(), platform=platform)

    def test_collect_keeps_only_prs_inside_the_sample(self):
        shas = [f"{i:040x}" for i in range(10)]
        with unittest.mock.patch.dict(pr_metadata.FETCHERS, {"github": lambda *_a: self.prs_for(shas)}):
            prs, info = pr_metadata.collect(self.target(), {"github": "tok"}, set(shas))
        self.assertEqual([p["number"] for p in prs], [1, 2])
        self.assertEqual((info["status"], info["total_prs_seen"], info["relevant_prs"]), ("collected", 4, 2))

    def test_collect_reports_missing_token_and_api_failure(self):
        _, info = pr_metadata.collect(self.target(), {}, set())
        self.assertEqual((info["status"], info["reason"]), ("not_collected", "no github token"))
        err = repo_discovery.DiscoveryError("Could not list pull requests: HTTP 403.")
        with unittest.mock.patch.dict(pr_metadata.FETCHERS, {"github": unittest.mock.Mock(side_effect=err)}):
            _, info = pr_metadata.collect(self.target(), {"github": "tok"}, set())
        self.assertEqual(info["status"], "failed")
        self.assertNotIn("tok", info["reason"])

    def test_remote_run_writes_extras_manifest_and_zip(self):
        def fake(target, token, insecure):
            head = git(self.repos / "solo", "rev-list", "--reverse", "HEAD").splitlines()[0]
            return [({"number": 7, "title": "first commit"}, [head, None]),
                    ({"number": 8, "title": "late"}, ["9" * 40, None])]
        with unittest.mock.patch.dict(pr_metadata.FETCHERS, {"github": fake}):
            result = subset.run_job([self.target()], pct=10, min_commits=20, tokens={"github": "tok"},
                                    output_dir=self.tmp / "pr")
        extras = result["run_dir"] / "samples" / "extras" / "org__cloned"
        self.assertEqual([p["number"] for p in json.loads((extras / "pullrequests.json").read_text())], [7])
        info = json.loads((extras / "pr-metadata-manifest.json").read_text())
        self.assertEqual((info["status"], info["relevant_prs"], info["repo"]), ("collected", 1, "org/cloned"))
        manifest = json.loads((result["run_dir"] / "samples" / "org__cloned" / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual(manifest["pr_metadata"]["status"], "collected")
        self.assertIn("subset-" + result["run_dir"].name.split("subset-")[1] + "/samples/extras/org__cloned/pullrequests.json",
                      zipfile.ZipFile(result["zip"]).namelist())
        self.assertNotIn("tok", (extras / "pullrequests.json").read_text())

    def test_pr_failure_never_blocks_the_git_sample(self):
        with unittest.mock.patch.dict(pr_metadata.FETCHERS, {"github": unittest.mock.Mock(side_effect=RuntimeError("boom"))}):
            result = subset.run_job([self.target()], pct=10, tokens={"github": "tok"}, output_dir=self.tmp / "prfail")
        self.assertEqual(result["report"]["sampled_count"], 1)
        manifest = json.loads((result["run_dir"] / "samples" / "org__cloned" / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual(manifest["pr_metadata"]["status"], "failed")
        self.assertFalse((result["run_dir"] / "samples" / "extras").exists())

    def test_local_repo_records_not_collected(self):
        result = subset.run_job([subset.Target("solo", local_path=self.repos / "solo")], pct=10,
                                output_dir=self.tmp / "loc")
        manifest = json.loads((result["run_dir"] / "samples" / "solo" / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual(manifest["pr_metadata"]["status"], "not_collected")
        self.assertFalse((result["run_dir"] / "samples" / "extras").exists())

    def test_github_fetcher_paginates_via_api(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakePulls)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(setattr, repo_discovery, "GITHUB_API", repo_discovery.GITHUB_API)
        repo_discovery.GITHUB_API = f"http://127.0.0.1:{server.server_address[1]}/gh"
        sample = {f"{5:040x}", f"{150:040x}"}
        prs, info = pr_metadata.collect(subset.Target("acme/widgets", platform="github"), {"github": "tok"}, sample)
        self.assertEqual([p["number"] for p in prs], [5, 150])
        self.assertEqual(info["total_prs_seen"], 152)


class FakePulls(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlsplit(self.path)
        page = int(urllib.parse.parse_qs(url.query).get("page", ["1"])[0])
        if url.path != "/gh/repos/acme/widgets/pulls":
            self.send_response(404); self.end_headers(); return
        rows = [{"number": i, "merge_commit_sha": f"{i:040x}", "head": {"sha": f"f{i:039x}"}} for i in range(152)]
        data = json.dumps(rows[(page - 1) * 100: page * 100]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ArchiveInputTests(Base):
    """migration-downloader archives (GitHub / GitLab / Bitbucket layouts), synthetic."""

    def setUp(self):
        super().setUp()
        self.src = self.repos / "solo"                      # 30 commits on main
        self.shas = git(self.src, "rev-list", "--reverse", "HEAD").splitlines()
        self.bare = self.tmp / "bare.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.src), str(self.bare))
        self.arch = self.tmp / "archives"
        self.arch.mkdir()

    def make(self, name, entries, git_arc=None, bundle=False):
        """entries: {arcname: json-able | list-of-dicts for ndjson}; adds the bare repo at git_arc or a bundle."""
        import tarfile
        path = self.arch / name
        with tarfile.open(path, "w:gz") as tar:
            if git_arc:
                tar.add(self.bare, arcname=git_arc)
            if bundle:
                b = self.tmp / "project.bundle"
                git(self.src, "bundle", "create", str(b), "--all")
                tar.add(b, arcname="project.bundle")
            for arc, data in entries.items():
                raw = ("\n".join(json.dumps(r) for r in data) if arc.endswith(".ndjson") else json.dumps(data)).encode()
                info = tarfile.TarInfo(arc)
                info.size = len(raw)
                tar.addfile(info, __import__("io").BytesIO(raw))
        return path

    def sample(self, path):
        return subset.run_job([subset.archive_target(path)], pct=10, min_commits=20, output_dir=self.tmp / "o")

    def assert_sample(self, result, slug, numbers):
        sample = result["run_dir"] / "samples" / slug
        self.assertEqual(git(sample, "rev-list", "--count", "HEAD"), "3")
        extras = result["run_dir"] / "samples" / "extras" / slug
        got = [p.get("number", p.get("iid", p.get("id"))) for p in json.loads((extras / "pullrequests.json").read_text())]
        self.assertEqual(got, numbers)
        manifest = json.loads((sample / "SAMPLE_MANIFEST.json").read_text())
        self.assertEqual((manifest["pr_metadata"]["source"], manifest["pr_metadata"]["status"]), ("archive", "collected"))
        return extras

    def test_github_archive(self):
        path = self.make("acme-widgets-123.tar.gz", {
            "pull_requests_000001.json": [
                {"number": 1, "repository": "https://github.com/acme/widgets", "head": {"sha": "a" * 40},
                 "merge_commit_sha": self.shas[1], "title": "in"},
                {"number": 2, "repository": "https://github.com/acme/widgets", "head": {"sha": self.shas[2]}, "title": "head in"},
                {"number": 3, "repository": "https://github.com/acme/widgets", "head": {"sha": self.shas[20]},
                 "merge_commit_sha": self.shas[25], "title": "out"}],
            "pull_request_reviews_000001.json": [
                {"pull_request": "https://github.com/acme/widgets/pull/1", "state": "APPROVED"},
                {"pull_request": "https://github.com/acme/widgets/pull/3", "state": "APPROVED"}],
        }, git_arc="repositories/acme/widgets.git")
        result = self.sample(path)
        extras = self.assert_sample(result, "acme__widgets", [1, 2])
        reviews = json.loads((extras / "pull_request_reviews_000001.json").read_text())
        self.assertEqual([r["pull_request"][-1] for r in reviews], ["1"])
        self.assertEqual(result["report"]["sampled"][0]["repo"], "acme/widgets")

    def test_github_archive_with_two_repos_splits_prs(self):
        import tarfile
        two = self.arch / "multi2.tar.gz"
        with tarfile.open(two, "w:gz") as tar:
            tar.add(self.bare, arcname="repositories/acme/one.git")
            twin = self.tmp / "twin.git"
            shutil.copytree(self.bare, twin)  # tar stores a second add of the same inodes as hardlinks
            tar.add(twin, arcname="repositories/acme/two.git")
            raw = json.dumps([
                {"number": 1, "repository": "https://github.com/acme/one", "merge_commit_sha": self.shas[1]},
                {"number": 1, "repository": "https://github.com/acme/two", "merge_commit_sha": "b" * 40}]).encode()
            info = tarfile.TarInfo("pull_requests_000001.json")
            info.size = len(raw)
            tar.addfile(info, __import__("io").BytesIO(raw))
        result = self.sample(two)
        self.assertEqual(sorted(e["repo"] for e in result["report"]["sampled"]), ["acme/one", "acme/two"])
        base = result["run_dir"] / "samples" / "extras"
        self.assertEqual(len(json.loads((base / "acme__one" / "pullrequests.json").read_text())), 1)
        self.assertEqual(json.loads((base / "acme__two" / "pullrequests.json").read_text()), [])

    def test_gitlab_archive(self):
        path = self.make("grp-proj-77.tar.gz", {
            "tree/project.json": {"path_with_namespace": "grp/proj"},
            "tree/project/merge_requests.ndjson": [
                {"iid": 1, "title": "in", "merge_commit_sha": self.shas[1]},
                {"iid": 2, "title": "diff head", "merge_request_diff": {"head_commit_sha": self.shas[2]}},
                {"iid": 3, "title": "out", "merge_commit_sha": self.shas[27]}]}, bundle=True)
        result = self.sample(path)
        extras = self.assert_sample(result, "grp__proj", [1, 2])
        self.assertEqual(json.loads((extras / "pr-metadata-manifest.json").read_text())["archive_kind"], "gitlab")

    def test_bitbucket_archive(self):
        path = self.make("ws-repo.tar.gz", {
            "repositories_000001.json": [{"full_name": "ws/repo"}],
            "pull_requests_000001.json": [
                {"id": 4, "title": "in", "merge_commit": {"hash": self.shas[1][:12]}},
                {"id": 5, "title": "out", "merge_commit": {"hash": self.shas[26][:12]}}]}, git_arc="repo.git")
        extras = self.assert_sample(self.sample(path), "ws__repo", [4])
        self.assertEqual(json.loads((extras / "pr-metadata-manifest.json").read_text())["relevant_prs"], 1)

    def test_no_token_or_network_is_used(self):
        path = self.make("ws-repo.tar.gz", {"pull_requests_000001.json": []}, git_arc="repo.git")
        with unittest.mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            result = self.sample(path)
        self.assertEqual(result["report"]["sampled_count"], 1)

    def test_bad_archives_are_skips(self):
        import tarfile
        empty = self.make("nothing.tar.gz", {"readme.txt": "x"})
        evil = self.arch / "evil.tar.gz"
        with tarfile.open(evil, "w:gz") as tar:
            raw = b"x"
            info = tarfile.TarInfo("../escape.txt")
            info.size = 1
            tar.addfile(info, __import__("io").BytesIO(raw))
        junk = self.arch / "junk.tar.gz"
        junk.write_bytes(b"not a tar")
        for p, text in ((empty, "no git data"), (evil, "unsafe path"), (junk, "cannot read archive")):
            result = subset.run_job([subset.archive_target(p)], output_dir=self.tmp / ("o-" + p.stem))
            self.assertEqual(result["report"]["sampled_count"], 0)
            self.assertIn(text, result["report"]["skipped"][0]["reason"])
        self.assertFalse((self.arch / ".." / "escape.txt").exists())

    def test_found_in_local_folder_and_cli(self):
        path = self.make("ws-repo.tar.gz", {"pull_requests_000001.json": []}, git_arc="repo.git")
        found = subset.discover_local_repos(self.arch)
        self.assertEqual([(t.full_name, t.platform) for t in found], [("ws-repo", "archive")])
        self.assertEqual(subset.list_branches(found[0]), ([], None))
        rc = subset.main(["--archive", str(path), "--output-dir", str(self.tmp / "cli")])
        self.assertEqual(rc, 0)
        self.assertEqual(subset.main(["--archive", str(self.tmp / "nope.zip")]), 2)


if __name__ == "__main__":
    unittest.main()
