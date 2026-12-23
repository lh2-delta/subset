"""Browser UI for subset (stdlib http.server; no framework)."""

from __future__ import annotations

import dataclasses
import json
import os
import secrets
import threading
import webbrowser
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import plastic
import repo_discovery
import sampler
import subset

CSRF_TOKEN = secrets.token_urlsafe(32)
LOCK = threading.Lock()
STATE: dict = {"running": False, "progress": {}, "error": None,
               "detected": {}, "detect_tokens": {}, "detect_insecure": {}}


def default_local_dir() -> str:
    return os.environ.get("DEFAULT_LOCAL_REPOS_DIR", "").strip() or str(subset.HERE / "repos")


def tokens_file_path() -> Path:
    return Path(os.environ.get("DEFAULT_TOKENS_FILE", "") or subset.HERE / "tokens")


def is_docker() -> bool:
    return os.environ.get("SUBSET_DOCKER") == "1"


def snapshot() -> dict:
    with LOCK:
        progress = dict(STATE["progress"])
        out = {"running": STATE["running"], "error": STATE["error"]}
    out["progress"] = {
        **{k: v for k, v in progress.items() if k not in {"recent", "current", "report"}},
        "recent": list(progress.get("recent", []))[-60:],
        "current": list(progress.get("current", [])),
    }
    report = progress.get("report")
    if report:
        out["progress"]["skipped_list"] = report["skipped"]
    return out


def start_job(targets: list[subset.Target], tokens: dict[str, str], insecure_tls: bool = False,
              branch: str | None = None) -> None:
    progress: dict = {}

    def runner() -> None:
        try:
            subset.run_job(targets, output_dir=subset.DEFAULT_OUTPUT, tokens=tokens, insecure_tls=insecure_tls,
                           progress=progress, branch=branch)
        except Exception as exc:  # surfaced in the UI; the server keeps running
            with LOCK:
                STATE["error"] = subset.redact(str(exc), tokens)[:500]
        finally:
            with LOCK:
                STATE["running"] = False

    with LOCK:
        STATE.update(running=True, progress=progress, error=None)
    threading.Thread(target=runner, daemon=True).start()


def page() -> str:
    docker_note = (
        '<p class="note"><b>Docker:</b> local clones are read from <code>/data/repos</code> '
        "(the <code>LOCAL_REPOS_DIR</code> folder on your computer). Results land in <code>./outputs</code>.</p>"
        if is_docker() else ""
    )
    return (PAGE.replace("__CSRF__", CSRF_TOKEN).replace("__DC_URL_JS__", json.dumps(subset.dc_url_from_env()).replace("<", "\\u003c")).replace("__DC_URL__", escape(subset.dc_url_from_env())).replace("__DOCKER_NOTE__", docker_note)
            .replace("__LOCAL_DIR__", escape(default_local_dir()))
            .replace("__KEEP__", f"{subset.SAMPLE_PCT:g}").replace("__MIN__", str(subset.MIN_COMMITS)).replace("__MAX__", str(subset.MAX_COMMITS)))


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a) -> None:
        pass

    def respond(self, status: int, ctype: str, body: str | bytes) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text") or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            self.respond(HTTPStatus.OK, "text/html", page())
        elif path == "/status":
            self.respond(HTTPStatus.OK, "application/json", json.dumps(snapshot()))
        elif path == "/logo.svg":
            logo = subset.HERE / "LH2-DataLabs.svg"
            if logo.is_file():
                self.respond(HTTPStatus.OK, "image/svg+xml", logo.read_bytes())
            else:
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "no logo")
        elif path == "/download":
            zip_path = snapshot()["progress"].get("zip")
            if not zip_path or not Path(zip_path).is_file():
                self.respond(HTTPStatus.NOT_FOUND, "text/plain", "No finished run yet.")
                return
            data = Path(zip_path).read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{Path(zip_path).name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Not found")

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        fields = parse_qs(self.rfile.read(length).decode("utf-8"))
        if not secrets.compare_digest(fields.get("csrf_token", [""])[0], CSRF_TOKEN):
            self.respond(HTTPStatus.FORBIDDEN, "text/plain", "Bad CSRF token; reload the page.")
            return
        path = urlparse(self.path).path
        one = lambda k, d="": fields.get(k, [d])[0].strip()  # noqa: E731

        if path == "/discover":
            root = Path(one("local_dir")).expanduser()
            if not root.is_dir():
                self.respond(HTTPStatus.BAD_REQUEST, "application/json",
                             json.dumps({"error": f"Not a folder: {root}"}))
                return
            items = [t.full_name for t in subset.discover_local_repos(root)]
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items}))
            return

        if path == "/branches":
            # One repo's branches for the per-repo picker; fetched only when its "branch" button is clicked.
            with LOCK:
                detected = dict(STATE["detected"])
                tokens = {**subset.parse_tokens_file(tokens_file_path()), **STATE["detect_tokens"]}
                insecure_by_platform = dict(STATE["detect_insecure"])
            if one("kind") == "local":
                root = Path(one("local_dir")).expanduser()
                target = next((t for t in subset.discover_local_repos(root) if t.full_name == one("name")),
                              None) if root.is_dir() else None
            else:
                target = detected.get(one("key"))
            if target is None:
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": "Unknown repo."}))
                return
            try:
                names, default = subset.list_branches(target, tokens, bool(insecure_by_platform.get(target.platform)))
            except (RuntimeError, OSError) as exc:  # PlasticError is a RuntimeError
                self.respond(HTTPStatus.BAD_REQUEST, "application/json",
                             json.dumps({"error": subset.redact(str(exc), tokens)[:400]}))
                return
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"branches": names, "default": default}))
            return

        if path == "/detect" and one("platform") == plastic.PLATFORM:
            # Plastic SCM: listed with the cm client's own login, so no token here
            try:
                found = plastic.list_repos(one("host"))
            except plastic.PlasticError as exc:
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": str(exc)}))
                return
            with LOCK:
                STATE["detected"] = {k: v for k, v in STATE["detected"].items() if v.platform != plastic.PLATFORM}
                STATE["detected"].update({t.key: t for t in found})
                items = [{"key": t.key, "name": t.full_name, "platform": t.platform}
                         for t in STATE["detected"].values()]
            items.sort(key=lambda i: (i["platform"], i["name"].lower()))
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items, "found": len(found)}))
            return

        if path == "/detect":
            platform = one("platform", "github")
            if platform not in repo_discovery.PLATFORMS:
                self.respond(HTTPStatus.BAD_REQUEST, "application/json", json.dumps({"error": "Unknown platform."}))
                return
            token = one("token") or subset.parse_tokens_file(tokens_file_path()).get(platform, "")
            host = one("host") or (subset.dc_url_from_env() if platform == "bitbucket_dc" else "")
            insecure = one("insecure") == "on"
            try:
                found = repo_discovery.discover_remote(
                    platform, token, host=host, workspace=one("workspace"), insecure=insecure)
            except repo_discovery.DiscoveryError as exc:
                self.respond(HTTPStatus.BAD_REQUEST, "application/json",
                             json.dumps({"error": subset.redact(str(exc), {platform: token})}))
                return
            with LOCK:
                STATE["detected"] = {k: v for k, v in STATE["detected"].items() if v.platform != platform}
                STATE["detected"].update({t.key: t for t in found})
                STATE["detect_tokens"][platform] = token
                STATE["detect_insecure"][platform] = insecure
                items = [{"key": t.key, "name": t.full_name, "platform": t.platform}
                         for t in STATE["detected"].values()]
            items.sort(key=lambda i: (i["platform"], i["name"].lower()))
            self.respond(HTTPStatus.OK, "application/json", json.dumps({"items": items, "found": len(found)}))
            return

        if path != "/start":
            self.respond(HTTPStatus.NOT_FOUND, "text/plain", "Not found")
            return

        def bad(msg: str) -> None:
            self.respond(HTTPStatus.BAD_REQUEST, "text/plain", msg)

        try:
            branch = sampler.normalise_branch(one("branch"))
            per_repo = {k: sampler.normalise_branch(v[0]) for k, v in fields.items()
                        if k.startswith(("lbranch:", "rbranch:")) and v and v[0].strip()}
        except sampler.SampleConfigError as exc:
            return bad(str(exc))

        def with_branch(t: subset.Target, field: str) -> subset.Target:
            return dataclasses.replace(t, branch=per_repo[field]) if per_repo.get(field) else t

        targets: list[subset.Target] = []
        if one("local_dir"):
            root = Path(one("local_dir")).expanduser()
            if not root.is_dir():
                return bad(f"Not a folder: {root}")
            found = subset.discover_local_repos(root)
            ticked = {v.strip() for v in fields.get("local_repos", []) if v.strip()}
            targets += [with_branch(t, f"lbranch:{t.full_name}") for t in found if not ticked or t.full_name in ticked]
        with LOCK:
            detected = dict(STATE["detected"])
            tokens = {**subset.parse_tokens_file(tokens_file_path()), **STATE["detect_tokens"]}
            insecure_by_platform = dict(STATE["detect_insecure"])
        remote = [with_branch(detected[k], f"rbranch:{k}") for k in fields.get("remote_repos", []) if k in detected]
        targets += remote
        if not targets:
            return bad("Nothing to sample: pick a local folder with repos, or detect and tick remote repos.")
        insecure_tls = any(insecure_by_platform.get(t.platform) for t in remote)

        with LOCK:
            if STATE["running"]:
                self.respond(HTTPStatus.CONFLICT, "text/plain", "A run is already in progress.")
                return
        start_job(targets, tokens, insecure_tls, branch)
        self.respond(HTTPStatus.OK, "application/json", json.dumps({"ok": True, "repos": len(targets)}))


def serve(host: str = "127.0.0.1", port: int = 8768) -> None:
    allowed = {"127.0.0.1", "localhost", "::1"} | ({"0.0.0.0"} if is_docker() else set())
    if host not in allowed:
        raise ValueError("The UI may only bind to localhost (tokens can be pasted into it).")
    server = LocalServer((host, port), Handler)
    url = f"http://{'localhost' if host == '0.0.0.0' else host}:{port}"
    print(f"subset UI: {url}", flush=True)
    if not is_docker():
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nUI stopped.")
    finally:
        server.server_close()


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Subset · LH2 AI Labs</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;800&family=Instrument+Serif:ital@0;1&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
/* LH2 AI Labs look: near-monochrome, hairlines, mono eyebrows, pill buttons. Tokens mirror the LH2 tools reference (migration-downloader). */
:root{
  color-scheme:dark light;
  --bg:#000; --panel:#212121; --panel-2:#282828; --line:rgba(255,255,255,.16);
  --fg:#fff; --muted:#a1a1a1; --dim:#737373;
  --accent:#f2c14b; --accent-fg:#000; --btn:#fff; --btn-fg:#000;
  --ok:#57c98a; --warn:#f2c14b; --bad:#ff6b6b; --glow:rgba(255,255,255,.22);
  --logo-filter:invert(1) hue-rotate(180deg);
  --disp:"Inter","Helvetica Neue",Arial,sans-serif;
  --serif:"Instrument Serif",Georgia,serif;
  --mono:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
  --r-card:14px; --r-panel:12px; --r-input:8px;
  --ease:cubic-bezier(.2,.7,.2,1);
  --pad:28px;
}
@media (prefers-color-scheme:light){
  :root{ --bg:#fff; --panel:#fff; --panel-2:#f5f5f5; --line:#e5e5e5;
         --fg:#0a0a0a; --muted:#5c5c5c; --dim:#737373;
         --accent:#8a5d00; --accent-fg:#fff; --btn:#0a0a0a; --btn-fg:#fff;
         --ok:#1a7f4b; --warn:#8a5d00; --bad:#c62828; --glow:rgba(0,0,0,.18);
         --logo-filter:none; }
}
*{box-sizing:border-box}
html,body{max-width:100%;overflow-x:hidden}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 var(--disp);-webkit-text-size-adjust:100%;-webkit-font-smoothing:antialiased}
header{padding:18px var(--pad);border-bottom:1px solid var(--line);display:flex;align-items:center;gap:16px;flex-wrap:wrap;position:sticky;top:0;background:var(--bg);z-index:5}
.brand{font-family:var(--mono);font-size:12px;font-weight:500;letter-spacing:.16em;text-transform:uppercase;color:var(--fg);padding-right:16px;border-right:1px solid var(--line);white-space:nowrap}
header h1{font-size:20px;margin:0;font-weight:500;letter-spacing:-.01em;max-width:none}
h1 em{font-family:var(--serif);font-style:italic;font-weight:400;font-size:1.15em}
header .sub{color:var(--muted);font-family:var(--mono);font-size:11px;letter-spacing:.06em;text-transform:uppercase;margin:0;max-width:none}
header img.logo{margin-left:auto}
img.logo{height:26px;filter:var(--logo-filter)}
main{max-width:900px;margin:0 auto;padding:24px var(--pad) 80px}
.eyebrow{font-family:var(--mono);font-size:11px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);margin:0 0 10px}
h2.hero{font-size:max(24px,min(3.4vw,32px));font-weight:500;line-height:1.15;letter-spacing:-.015em;margin:0 0 12px;max-width:760px}
h2.hero em{font-size:1.1em}
p.sub{color:var(--muted);font-size:15px;max-width:680px;margin:0 0 24px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-card);overflow:hidden;min-width:0;padding:0 18px 18px;margin-bottom:18px}
.card h2{margin:0 -18px 16px;font-family:var(--mono);font-size:11px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);padding:14px 18px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
label.f{display:block;font-family:var(--mono);font-size:10.5px;font-weight:500;color:var(--muted);margin:16px 0 6px;text-transform:uppercase;letter-spacing:.14em}
input[type=text],input[type=number],input[type=password],select,textarea{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:var(--r-input);background:transparent;color:var(--fg);font:inherit;font-size:14px;min-height:44px;transition:border-color .2s}
select option{background:var(--panel);color:var(--fg)}
input:focus,select:focus,textarea:focus{outline:0;border-color:var(--accent);box-shadow:0 0 0 3px var(--glow)}
button:focus-visible,a:focus-visible,summary:focus-visible{outline:2px solid var(--fg);outline-offset:2px}
input::placeholder,textarea::placeholder{color:var(--dim)}
input[type=checkbox]{accent-color:var(--btn);width:15px;height:15px;margin:0;min-height:0}
.row{display:flex;gap:14px;flex-wrap:wrap}.row>div{flex:1;min-width:150px}
button{font:500 14px var(--disp);padding:11px 22px;min-height:44px;border-radius:100px;border:1px solid var(--btn);background:var(--btn);color:var(--btn-fg);cursor:pointer;transition:all .2s}
button:hover:not(:disabled){box-shadow:0 0 0 4px var(--glow)}
button.sec{background:transparent;color:var(--fg);border:1px solid var(--line);padding:7px 14px;font-size:13px;min-height:34px;white-space:nowrap}
button.sec:hover:not(:disabled){border-color:var(--fg);box-shadow:none}
button:disabled{opacity:.4;cursor:default}
.small,.note{color:var(--muted);font-size:13px;margin:6px 0}
.note{background:var(--panel-2);border:1px solid var(--line);border-left:2px solid var(--accent);border-radius:var(--r-panel);padding:12px 16px;font-size:13.5px}
.picks,#picker{max-height:260px;overflow:auto;border:1px solid var(--line);border-radius:var(--r-input);padding:6px 14px;margin-top:10px;font:13px var(--mono);background:transparent}
.err{color:var(--bad);font-weight:600}.ok{color:var(--ok);font-weight:600}
.bar{height:6px;background:var(--panel-2);border-radius:100px;overflow:hidden;margin:12px 0}.bar>i{display:block;height:100%;background:var(--accent);width:0;transition:width .4s}
pre{background:transparent;border:1px solid var(--line);border-radius:var(--r-input);padding:14px;max-height:min(50vh,520px);overflow:auto;font:12.5px var(--mono);white-space:pre-wrap;word-break:break-word;color:var(--fg)}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{width:100%;border-collapse:collapse;font-size:13.5px}
td,th{text-align:left;padding:12px 18px;border-bottom:1px solid var(--line);vertical-align:middle}
th{font-family:var(--mono);font-weight:500;font-size:10.5px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);white-space:nowrap}
tbody tr:hover,table tr:hover td{background:var(--panel-2)}
tr:last-child td{border-bottom:0}
.pill{display:inline-block;padding:2px 10px;border-radius:100px;font-family:var(--mono);font-size:10.5px;letter-spacing:.08em;text-transform:uppercase;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.pill.run{color:var(--accent);border-color:var(--accent)}.pill.ok{color:var(--ok);border-color:var(--ok)}.pill.bad{color:var(--bad);border-color:var(--bad)}.pill.warn{color:var(--warn);border-color:var(--warn)}
a{color:var(--fg);text-underline-offset:3px}
.picks details{border-bottom:1px solid var(--line)}.picks summary{cursor:pointer;padding:7px 0;list-style-position:inside}.picks details label{display:flex;gap:10px;padding:3px 0 3px 28px}.picks .gc{margin-left:6px}
hr{border:0;border-top:1px solid var(--line);margin:22px 0}details>summary.small{cursor:pointer}
.picks .br{margin-left:auto;padding-left:10px;white-space:nowrap}.picks .br select,.picks .br input{width:auto;max-width:240px;padding:2px 8px;font:12px var(--mono);border-radius:6px;min-height:0}
button.brbtn{padding:1px 10px;min-height:0;font:500 11.5px var(--mono);background:transparent;color:var(--muted);border-color:var(--line)}button.brbtn:hover:not(:disabled){color:var(--fg);border-color:var(--fg);background:transparent;box-shadow:none}
#msg{margin-left:14px}.hidden,[hidden]{display:none!important}
code{font-family:var(--mono);font-size:12px;background:var(--panel-2);padding:1px 5px;border-radius:3px}
@media (max-width:900px){
  :root{--pad:16px}
  header{position:static}
  .brand{border-right:0;padding-right:0}
  .scroll table{min-width:420px}
  .scroll td,.scroll th{padding:9px 12px}
  pre{font-size:12px;max-height:44vh}
}
@media (max-width:420px){.scroll table{min-width:320px}.card{padding:0 14px 14px}.card h2{margin:0 -14px 14px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
<header><span class="brand">LH2 AI Labs</span><h1><em>Subset</em></h1><span class="sub">Commit-history sampling</span><img class="logo" src="/logo.svg" alt="LH2 DataLabs" onerror="this.remove()"></header>
<main>
<div class="eyebrow">Commit-history sampling</div>
<h2 class="hero">Keep the first <em>__KEEP__%</em> of every repo.</h2>
<p class="sub">Pick repos from a folder or straight from your access token, and download a zip of history samples. Each sample is the first __KEEP__% of commits (at most __MAX__), plus the pull requests inside it for remote repos; repos with fewer than __MIN__ commits are skipped and listed with the reason. Sampling only: no metrics, no profiling.</p>
__DOCKER_NOTE__
<form id="f" onsubmit="return false">
<input type="hidden" name="csrf_token" value="__CSRF__">
<div class="card"><h2>1. Which repos</h2>
<label class="f">Local folder of git clones</label>
<div class="row"><div style="flex:3"><input type="text" name="local_dir" id="local_dir" value="__LOCAL_DIR__"></div><div style="flex:0"><button class="sec" id="load" type="button">Load repos</button></div></div>
<p class="small">Repos are found up to 3 folders deep. They are copied, never modified. Leave the folder empty to use only the remote list.</p>
<div id="pickwrap" class="hidden"><div class="row"><button class="sec" type="button" id="all">Select all</button><button class="sec" type="button" id="none">Clear</button><span class="small" id="count"></span></div>
<div id="picker" class="picks"></div><p class="small">Tick the repos to sample. Nothing ticked = every repo found.</p></div>
<hr>
<label class="f">Or detect remote repos with an access token</label>
<div class="row"><div><label class="f">Platform</label><select name="platform" id="platform"><option value="github">GitHub</option><option value="gitlab">GitLab</option><option value="bitbucket">Bitbucket Cloud</option><option value="bitbucket_dc">Bitbucket Data Center</option><option value="plastic">Unity Version Control (Plastic SCM)</option></select></div>
<div id="hostbox" class="hidden"><label class="f" id="hostlabel">Server URL</label><input type="text" name="host" id="host" value="__DC_URL__"></div>
<div id="wsbox" class="hidden"><label class="f">Workspace (optional)</label><input type="text" name="workspace" placeholder="blank = repos you are a member of"></div></div>
<div class="row"><div style="flex:3" id="tokbox"><label class="f">Access token</label><input type="password" name="token" autocomplete="off" placeholder="blank = use GH_TOKEN / GITLAB_TOKEN / BITBUCKET_TOKEN / BITBUCKET_DC_TOKEN or the tokens file"></div>
<div style="flex:0;align-self:flex-end"><button class="sec" id="detect" type="button">Detect repos</button></div></div>
<label class="small" id="tlsbox" style="display:none"><input type="checkbox" name="insecure"> Skip TLS verification (self-signed server only; this disables certificate checks)</label>
<p class="small" id="toknote">The token is kept in memory for this session only. Detection lists every repo the token can see. Run it again for another platform; results are combined below.</p>
<p class="small hidden" id="plasticnote">Plastic SCM uses the <code>cm</code> client's own login (<code>cm configure</code> or a <code>cm profile</code>), not a token. Each ticked repo is exported with <code>cm fast-export</code>, imported into git and sampled from its <code>/main</code> branch (or the branch you pick below). A folder above can also hold Plastic workspaces or <code>.fe</code> export files.</p>
<div id="rpickwrap" class="hidden"><div class="row"><input type="text" id="rfilter" placeholder="Filter by name" style="flex:2"><button class="sec" type="button" id="rall">Tick shown</button><button class="sec" type="button" id="rnone">Clear</button><span class="small" id="rcount"></span></div>
<div id="rpicker" class="picks"></div>
<p class="small">Unlike local repos, <b>nothing ticked here means none</b>: detected lists can hold thousands of repos.</p></div>
<hr>
<label class="f">Branch (optional)</label>
<input type="text" name="branch" id="branch" placeholder="blank = each repo's default branch (Plastic: /main)">
<p class="small">Applies to every repo, except one you set with its <b>branch</b> button in the lists above (that lists the repo's branches). A repo without the branch is listed as not sampled; it is never swapped for its default branch.</p></div>
<button id="go" type="button">Create samples</button> <span id="msg"></span></form>
<div class="card hidden" id="runcard" style="margin-top:16px"><h2>Progress</h2><div class="bar"><i id="bar"></i></div>
<div id="stats" class="small"></div><pre id="log"></pre>
<div id="done" class="hidden"><p class="ok">Finished.</p><button id="dl" type="button">Download zip</button>
<h2 style="margin-top:16px">Repos not sampled</h2><div class="scroll"><table id="skips"></table></div></div></div>
<script>
const $=s=>document.querySelector(s), csrf=$('[name=csrf_token]').value;
const post=(p,d)=>fetch(p,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:d});
const esc=t=>String(t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const openSets={}, brOpts={}, brSel={};
// Per-repo branch: a "branch" button that, once clicked, fetches the repo's branches and becomes a dropdown
// (a text box when the branches can't be listed, e.g. a Plastic .fe file). Blank = the global Branch field / default.
function brCtl(k,v){ const id=k+'|'+v, o=brOpts[id], nm=(k==='l'?'lbranch:':'rbranch:')+v, cur=brSel[id]||'';
  if(!o) return '<span class="br"><button type="button" class="sec brbtn" data-k="'+k+'" data-v="'+esc(v)+'">branch</button></span>';
  const dflt='default'+(o.default?' ('+o.default+')':'');
  if(!o.branches.length) return '<span class="br"><input type="text" name="'+esc(nm)+'" data-id="'+esc(id)+'" value="'+esc(cur)+'" placeholder="'+esc(dflt)+'"></span>';
  return '<span class="br"><select name="'+esc(nm)+'" data-id="'+esc(id)+'"><option value="">'+esc(dflt)+'</option>'+o.branches.map(b=>'<option value="'+esc(b)+'"'+(b===cur?' selected':'')+'>'+esc(b)+'</option>').join('')+'</select></span>'; }
async function loadBranches(b){
  const k=b.dataset.k, v=b.dataset.v, d=new URLSearchParams({csrf_token:csrf});
  if(k==='l'){ d.set('kind','local'); d.set('local_dir',$('#local_dir').value); d.set('name',v); } else { d.set('kind','remote'); d.set('key',v); }
  b.disabled=true; b.textContent='loading...';
  try{ const r=await post('/branches',d), j=await r.json();
    if(!r.ok){ $('#msg').innerHTML='<span class="err">'+esc(j.error)+'</span>'; b.textContent='branch'; return; }
    brOpts[k+'|'+v]=j; b.parentNode.outerHTML=brCtl(k,v);
  } finally { b.disabled=false; } }
function syncGroup(d){ const boxes=[...d.querySelectorAll('label input')], n=boxes.filter(e=>e.checked).length, g=d.querySelector('.grp');
  g.checked=n>0&&n===boxes.length; g.indeterminate=n>0&&n<boxes.length; d.querySelector('.gc').textContent=n+' / '+boxes.length; }
function syncAll(box){ box.querySelectorAll('details').forEach(syncGroup); }
function renderGroups(box,items,name,q,emptyMsg){
  const keep=new Set([...box.querySelectorAll('input[name='+name+']:checked')].map(e=>e.value)), open=openSets[name]||(openSets[name]=new Set());
  // Groups a filter force-opened are not the user's choice: don't remember them.
  if(!box.dataset.forced) box.querySelectorAll('details').forEach(d=>{ if(d.open) open.add(d.dataset.g); else open.delete(d.dataset.g); });
  box.dataset.forced=q?'1':'';
  const groups=new Map();
  items.filter(i=>!q||i.label.toLowerCase().includes(q)||keep.has(i.value)).forEach(i=>{ if(!groups.has(i.group)) groups.set(i.group,[]); groups.get(i.group).push(i); });
  if(!groups.size){ box.innerHTML='<span class="small">'+esc(emptyMsg)+'</span>'; return; }
  box.innerHTML=[...groups].map(([g,list])=>'<details data-g="'+esc(g)+'"'+((q||open.has(g))?' open':'')+'><summary><input type="checkbox" class="grp" title="Tick all in this group"> <b>'+esc(g)+'</b> <span class="small gc"></span></summary>'+list.map(i=>'<label><input type="checkbox" name="'+name+'" value="'+esc(i.value)+'"'+(keep.has(i.value)?' checked':'')+'>'+esc(i.display)+(i.tag?' <span class="small">'+esc(i.tag)+'</span>':'')+brCtl(name==='local_repos'?'l':'r',i.value)+'</label>').join('')+'</details>').join('');
  syncAll(box); }
function wireGroups(box,name,after){
  box.addEventListener('change',e=>{ const t=e.target, d=t.closest('details'); if(!d) return;
    if(t.classList.contains('grp')) d.querySelectorAll('label input').forEach(x=>x.checked=t.checked);
    syncGroup(d); after(); });
  box.addEventListener('click',e=>{ if(e.target.classList.contains('grp')) e.stopPropagation();
    const b=e.target.closest('.brbtn'); if(b){ e.preventDefault(); e.stopPropagation(); loadBranches(b); } });
  const keepBranch=e=>{ if(e.target.dataset.id) brSel[e.target.dataset.id]=e.target.value; };
  box.addEventListener('change',keepBranch); box.addEventListener('input',keepBranch); }
function setAll(box,name,val){ box.querySelectorAll('input[name='+name+']').forEach(e=>e.checked=val); syncAll(box); }
function splitName(n,fallback){ const i=n.indexOf('/'); return i<0?[fallback,n]:[n.slice(0,i),n.slice(i+1)]; }
let localItems=[];
function count(){ const n=document.querySelectorAll('#picker input[name=local_repos]:checked').length; $('#count').textContent=n?n+' ticked':'none ticked: all will be sampled'; }
function lrender(){ renderGroups($('#picker'),localItems,'local_repos','','No git repos found in that folder.'); count(); }
$('#load').onclick=async()=>{
  $('#msg').textContent=''; const r=await post('/discover',new URLSearchParams({csrf_token:csrf,local_dir:$('#local_dir').value}));
  const j=await r.json(); if(!r.ok){$('#msg').innerHTML='<span class="err">'+esc(j.error)+'</span>';return;}
  Object.keys(brOpts).filter(k=>k.startsWith('l|')).forEach(k=>{ delete brOpts[k]; delete brSel[k]; });
  localItems=j.items.map(n=>{ const [g,d]=splitName(n,'(top level)'); return {value:n,label:n,group:g,display:d}; });
  $('#pickwrap').classList.remove('hidden'); lrender(); };
wireGroups($('#picker'),'local_repos',count);
$('#all').onclick=()=>{setAll($('#picker'),'local_repos',true);count();};
$('#none').onclick=()=>{setAll($('#picker'),'local_repos',false);count();};
$('#go').onclick=async()=>{
  $('#msg').textContent='';
  const r=await post('/start',new URLSearchParams(new FormData($('#f'))));
  const t=await r.text(); if(!r.ok){$('#msg').innerHTML='<span class="err">'+esc(t)+'</span>';return;}
  $('#runcard').classList.remove('hidden'); $('#done').classList.add('hidden'); poll(); };
$('#dl').onclick=()=>{location.href='/download';};
const PLAT={github:['',''],gitlab:['Host (blank = gitlab.com)','https://gitlab.example.com'],bitbucket:['',''],bitbucket_dc:['Server URL','https://bitbucket.example.com'],plastic:['Plastic server','myserver:8087 or myorg@cloud']};
function platUi(){ const p=$('#platform').value, pl=p==='plastic';
  $('#hostbox').classList.toggle('hidden',!(p==='gitlab'||p==='bitbucket_dc'||pl));
  $('#tokbox').style.visibility=pl?'hidden':''; $('#toknote').classList.toggle('hidden',pl); $('#plasticnote').classList.toggle('hidden',!pl);
  if(pl&&$('#host').value===__DC_URL_JS__) $('#host').value=''; $('#wsbox').classList.toggle('hidden',p!=='bitbucket');
  $('#hostlabel').textContent=PLAT[p][0]||'Host'; $('#host').placeholder=PLAT[p][1];
  $('#tlsbox').style.display=(p==='gitlab'||p==='bitbucket_dc')?'block':'none'; }
$('#platform').onchange=platUi; platUi();
let detected=[];
function rcount(){ const n=document.querySelectorAll('#rpicker input[name=remote_repos]:checked').length; $('#rcount').textContent=n+' ticked'; }
function rrender(){
  const items=detected.map(i=>{ const [o,d]=splitName(i.name,'(none)'); return {value:i.key,label:i.name,group:i.platform+' / '+o,display:d}; });
  renderGroups($('#rpicker'),items,'remote_repos',$('#rfilter').value.toLowerCase(),'No repos match.'); rcount(); }
wireGroups($('#rpicker'),'remote_repos',rcount);
$('#detect').onclick=async()=>{
  $('#msg').textContent=''; $('#detect').disabled=true; $('#detect').textContent='Detecting...';
  try{ const d=new URLSearchParams({csrf_token:csrf}); for(const n of ['platform','host','workspace','token']){ const el=document.querySelector('[name='+n+']'); if(el&&el.value) d.set(n,el.value); }
    if(document.querySelector('[name=insecure]').checked) d.set('insecure','on');
    const r=await post('/detect',d); const j=await r.json();
    if(!r.ok){ $('#msg').innerHTML='<span class="err">'+esc(j.error)+'</span>'; return; }
    detected=j.items; $('#rpickwrap').classList.remove('hidden'); rrender();
    $('#msg').innerHTML='<span class="ok">Found '+j.found+' repo(s).</span>';
  } finally { $('#detect').disabled=false; $('#detect').textContent='Detect repos'; } };
$('#rfilter').oninput=rrender;
$('#rall').onclick=()=>{setAll($('#rpicker'),'remote_repos',true);rcount();};
$('#rnone').onclick=()=>{setAll($('#rpicker'),'remote_repos',false);rcount();};
let timer=null;
async function poll(){
  clearTimeout(timer); const s=await (await fetch('/status')).json(), p=s.progress||{};
  const total=p.total||0, done=p.done||0;
  $('#bar').style.width=(total?100*done/total:0)+'%';
  $('#stats').textContent=total?(done+' / '+total+' done, '+(p.sampled||0)+' sampled, '+(p.skipped||0)+' not sampled'+((p.current||[]).length?'. Working on: '+p.current.join(', '):'')):'Starting...';
  $('#log').textContent=(p.recent||[]).join('\\n'); $('#log').scrollTop=1e9;
  $('#go').disabled=s.running;
  if(s.error){$('#msg').innerHTML='<span class="err">'+esc(s.error)+'</span>';}
  if(p.finished&&!s.running){ $('#done').classList.remove('hidden');
    $('#skips').innerHTML=(p.skipped_list||[]).length?'<tr><th>Repo</th><th>Reason</th></tr>'+p.skipped_list.map(e=>'<tr><td>'+esc(e.repo)+'</td><td>'+esc(e.reason)+'</td></tr>').join(''):'<tr><td>All repos were sampled.</td></tr>'; return; }
  if(s.running||!p.finished) timer=setTimeout(poll,1200); }
fetch('/status').then(r=>r.json()).then(s=>{ if(s.running||(s.progress&&s.progress.total)){ $('#runcard').classList.remove('hidden'); poll(); } });
</script></main></body></html>"""
