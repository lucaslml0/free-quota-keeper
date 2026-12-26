#!/usr/bin/env python3
"""Free Quota Keeper — a sleepy little agent that watches free-tier expiries.

Runs on a Fly.io Sprite, wakes on a schedule (Sprites Automations), checks a
list of free platforms / credits / keep-alive chores, and opens or updates a
GitHub issue — through the Sprites GitHub connector gateway, so no GitHub
token ever lives inside the Sprite. Pure standard library, zero LLM calls:
the judgement is a few date comparisons, and dates don't need a model.

Usage:
  python3 keeper.py check [--config config.json] [--state state.json]
                          [--dry-run] [--today YYYY-MM-DD] [--html out.html]
  python3 keeper.py serve [--port 8080] [--config config.json]

Environment (inside a Sprite):
  FQK_GATEWAY_BASE_URL  gateway base for the GitHub connector, e.g.
                        http://sprite.internal/v1/gateway/github/conn_xxx
                        If unset, we discover it via
                        `sprite-env connectors find github`.
  FQK_REPO              owner/repo that receives the reminder issues.
  FQK_BOX_SNAPSHOT      optional: "1" enables a daily status snapshot
                        (JSON + Markdown) uploaded to Box through the
                        Sprites Box connector gateway. Unset = skipped
                        entirely; the GitHub issue flow is unaffected.
  FQK_BOX_GATEWAY_BASE_URL
                        gateway base for the Box connector, e.g.
                        http://sprite.internal/v1/gateway/box/conn_xxx
                        If unset, discovered via
                        `sprite-env connectors find box`.
  FQK_BOX_FOLDER_ID     Box folder id for snapshots (default: find or
                        create a folder named FQK_BOX_FOLDER_NAME).
  FQK_BOX_FOLDER_NAME   snapshot folder name (default "free-quota-keeper").
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import secrets
import signal
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

RUN_TIMEOUT_SECONDS = 120          # hard cap per check run (usage guardrail)
HTTP_TIMEOUT_SECONDS = 15
ISSUE_LABEL = "free-quota-keeper"
MARKER = "<!-- free-quota-keeper:{id} -->"


# --------------------------------------------------------------------------
# Config / evaluation
# --------------------------------------------------------------------------

@dataclass
class Entry:
    id: str
    platform: str
    kind: str                      # "expiry" | "credit" | "keepalive" | "deadline"
    quota: str = ""                # human label, e.g. "$10 credit", "free tier"
    expires: str = ""              # ISO date, for expiry/credit/deadline
    remind_days: int = 14
    interval_days: int = 0         # for keepalive chores
    last_done: str = ""            # ISO date, for keepalive
    note: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "Entry":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Verdict:
    entry: Entry
    status: str                    # ok | due_soon | expired | chore_due
    days_left: int | None
    headline: str

    @property
    def needs_issue(self) -> bool:
        return self.status in ("due_soon", "expired", "chore_due")

    @property
    def fingerprint(self) -> str:
        """Changes only when something a human should re-read changes."""
        raw = "|".join([self.entry.id, self.status, self.entry.expires,
                        self.entry.quota, self.entry.last_done])
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def evaluate(entry: Entry, today: date) -> Verdict:
    if entry.kind == "keepalive" and entry.interval_days:
        last = date.fromisoformat(entry.last_done) if entry.last_done else today
        due = last + timedelta(days=entry.interval_days)
        left = (due - today).days
        if left <= 0:
            return Verdict(entry, "chore_due", left,
                           f"{entry.platform}: keep-alive login due "
                           f"({-left} day(s) overdue)" if left < 0 else
                           f"{entry.platform}: keep-alive login due today")
        if left <= entry.remind_days:
            return Verdict(entry, "due_soon", left,
                           f"{entry.platform}: keep-alive login in {left} day(s)")
        return Verdict(entry, "ok", left,
                       f"{entry.platform}: next keep-alive in {left} day(s)")

    expiry = date.fromisoformat(entry.expires)
    left = (expiry - today).days
    label = f"{entry.platform} ({entry.quota})" if entry.quota else entry.platform
    if left < 0:
        return Verdict(entry, "expired", left,
                       f"{label} expired {-left} day(s) ago ({entry.expires})")
    if left <= entry.remind_days:
        when = "today" if left == 0 else f"in {left} day(s)"
        return Verdict(entry, "due_soon", left,
                       f"{label} expires {when} ({entry.expires})")
    return Verdict(entry, "ok", left, f"{label} fine until {entry.expires}")


def load_config(path: Path) -> list[Entry]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Entry.from_dict(d) for d in data["entries"]]


# --------------------------------------------------------------------------
# State (dedup): remember which fingerprint we already filed an issue for
# --------------------------------------------------------------------------

def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"warn: corrupt state {path}, starting fresh", file=sys.stderr)
    return {}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def plan_actions(verdicts: list[Verdict], state: dict) -> list[dict]:
    """Decide create / update / close / skip per entry. Pure, testable."""
    actions = []
    for v in verdicts:
        prev = state.get(v.entry.id, {})
        if v.needs_issue:
            if prev.get("fingerprint") == v.fingerprint and prev.get("issue"):
                actions.append({"action": "skip", "verdict": v,
                                "reason": "already filed, nothing changed"})
            elif prev.get("issue"):
                actions.append({"action": "update", "verdict": v,
                                "issue": prev["issue"],
                                "reason": "status/quota changed"})
            else:
                actions.append({"action": "create", "verdict": v,
                                "reason": "new reminder"})
        elif prev.get("issue") and prev.get("fingerprint") != v.fingerprint:
            actions.append({"action": "close", "verdict": v,
                            "issue": prev["issue"],
                            "reason": "back to ok"})
        else:
            actions.append({"action": "skip", "verdict": v, "reason": "ok"})
    return actions


# --------------------------------------------------------------------------
# GitHub via the Sprites connector gateway (no token in the Sprite)
# --------------------------------------------------------------------------

def discover_gateway_base(provider: str = "github") -> str:
    """Ask sprite-env where a connector gateway lives."""
    out = subprocess.run(
        ["sprite-env", "connectors", "find", provider],
        capture_output=True, text=True, timeout=HTTP_TIMEOUT_SECONDS, check=True)
    info = json.loads(out.stdout)
    if info.get("match") != "connected":
        raise RuntimeError(f"{provider} connector not usable: match={info.get('match')!r} "
                           f"next_step={info.get('next_step')!r}")
    return info["connector"]["gateway_base_url"].rstrip("/")


class GitHubGateway:
    """GitHub REST calls routed through the Sprites gateway.

    No Authorization header: the gateway identifies the calling Sprite,
    checks the connector access policy, and attaches the stored OAuth
    credential. See NOTES.md.
    """

    def __init__(self, base_url: str, repo: str):
        self.base = base_url.rstrip("/")
        self.repo = repo

    def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"{self.base}{path}", method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json",
                     "Accept": "application/vnd.github+json",
                     "User-Agent": "free-quota-keeper"})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode() or "{}")

    def create_issue(self, title: str, body: str) -> int:
        r = self._call("POST", f"/repos/{self.repo}/issues",
                       {"title": title, "body": body, "labels": [ISSUE_LABEL]})
        return int(r["number"])

    def update_issue(self, number: int, title: str, body: str) -> None:
        self._call("PATCH", f"/repos/{self.repo}/issues/{number}",
                   {"title": title, "body": body, "state": "open"})

    def close_issue(self, number: int, comment: str) -> None:
        self._call("POST", f"/repos/{self.repo}/issues/{number}/comments",
                   {"body": comment})
        self._call("PATCH", f"/repos/{self.repo}/issues/{number}",
                   {"state": "closed"})


def issue_title(v: Verdict) -> str:
    icon = {"expired": "🔴", "due_soon": "🟡", "chore_due": "🟠"}.get(v.status, "🟢")
    return f"{icon} {v.headline}"


def issue_body(v: Verdict, today: date) -> str:
    e = v.entry
    lines = [MARKER.format(id=e.id), "",
             f"**{v.headline}**", "",
             f"- Platform: {e.platform}",
             f"- Kind: {e.kind}"]
    if e.quota:
        lines.append(f"- Quota: {e.quota}")
    if e.expires:
        lines.append(f"- Expires: {e.expires}")
    if e.interval_days:
        lines.append(f"- Keep-alive interval: every {e.interval_days} day(s), "
                     f"last done {e.last_done or 'unknown'}")
    if e.note:
        lines.append(f"- Note: {e.note}")
    lines += ["",
              f"_Filed by Free Quota Keeper on {today.isoformat()} from a Fly.io "
              f"Sprite via the GitHub connector. It will update this issue only "
              f"when something changes, and close it when all is well again. "
              f"The keeper is mostly asleep; please do not poke it._"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Optional Box snapshot via the Sprites Box connector gateway
# --------------------------------------------------------------------------
# Off unless FQK_BOX_SNAPSHOT is truthy. When on, each check uploads a
# dated JSON + Markdown status snapshot to a Box folder. Same gateway
# rules as GitHub: no Authorization header, no Box token in the Sprite.
# Gateway path quirks (see NOTES.md): uploads go to /upload/files/content
# (NOT /2.0/files/content, which the connector rejects with 403), while
# folder listing/creation use the regular /2.0/... Box API paths.

def box_snapshot_enabled(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get("FQK_BOX_SNAPSHOT", "").strip().lower() in ("1", "true", "yes", "on")


def snapshot_dict(verdicts: list[Verdict], today: date) -> dict:
    """Desensitized snapshot: platform / dates / quota labels only.

    Deliberately excludes entry notes and ids — a snapshot may be shared
    more widely than the config it came from.
    """
    return {
        "checked": today.isoformat(),
        "entries": [
            {"platform": v.entry.platform,
             "kind": v.entry.kind,
             "quota": v.entry.quota,
             "expires": v.entry.expires or None,
             "status": v.status,
             "days_left": v.days_left,
             "headline": v.headline}
            for v in verdicts
        ],
    }


def snapshot_json(verdicts: list[Verdict], today: date) -> str:
    return json.dumps(snapshot_dict(verdicts, today), indent=2,
                      ensure_ascii=False) + "\n"


def snapshot_markdown(verdicts: list[Verdict], today: date) -> str:
    icons = {"ok": "🟢", "due_soon": "🟡", "chore_due": "🟠", "expired": "🔴"}
    lines = [f"# Free Quota Keeper — status {today.isoformat()}", "",
             "| | Platform | Quota | Expires | Status | Left |",
             "|---|---|---|---|---|---|"]
    for v in verdicts:
        left = "—" if v.days_left is None else f"{v.days_left}d"
        lines.append(
            f"| {icons.get(v.status, '')} | {v.entry.platform} "
            f"| {v.entry.quota or v.entry.kind} "
            f"| {v.entry.expires or 'recurring'} | {v.status} | {left} |")
    lines += ["",
              "_Filed by Free Quota Keeper from a Fly.io Sprite via the "
              "Box connector. Platform names, dates, and quota labels only._",
              ""]
    return "\n".join(lines)


def snapshot_files(verdicts: list[Verdict], today: date) -> list[tuple[str, bytes, str]]:
    """(filename, content, content-type) for one day's snapshot pair."""
    stem = f"free-quota-keeper-{today.isoformat()}"
    return [
        (f"{stem}.json", snapshot_json(verdicts, today).encode(), "application/json"),
        (f"{stem}.md", snapshot_markdown(verdicts, today).encode(), "text/markdown"),
    ]


def build_multipart(filename: str, parent_id: str, content: bytes,
                    content_type: str, boundary: str) -> bytes:
    """Box upload body. The attributes part MUST precede the file part
    (Box returns 400 metadata_after_file_contents otherwise)."""
    attributes = json.dumps(
        {"name": filename, "parent": {"id": str(parent_id)}}).encode()
    return b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="attributes"\r\n',
        b"Content-Type: application/json\r\n\r\n",
        attributes, b"\r\n",
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\n'.encode(),
        f"Content-Type: {content_type}\r\n\r\n".encode(),
        content, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])


class BoxGateway:
    """Box API calls routed through the Sprites gateway (no token here)."""

    def __init__(self, base_url: str, opener=None):
        self.base = base_url.rstrip("/")
        self._open = opener or urllib.request.urlopen

    def _request(self, method: str, path: str, data: bytes | None = None,
                 content_type: str = "application/json") -> dict:
        req = urllib.request.Request(
            f"{self.base}{path}", method=method, data=data,
            headers={"Content-Type": content_type,
                     "Accept": "application/json",
                     "User-Agent": "free-quota-keeper"})
        with self._open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode() or "{}")

    def ensure_folder(self, name: str) -> str:
        """Find (or create) a top-level folder by name; return its id."""
        listing = self._request("GET", "/2.0/folders/0/items?limit=1000")
        for item in listing.get("entries", []):
            if item.get("type") == "folder" and item.get("name") == name:
                return str(item["id"])
        created = self._request(
            "POST", "/2.0/folders",
            json.dumps({"name": name, "parent": {"id": "0"}}).encode())
        return str(created["id"])

    def upload(self, filename: str, content: bytes, content_type: str,
               folder_id: str) -> str:
        """Upload a file; same-name re-runs become a new version instead
        of failing, so the daily snapshot is idempotent within a day."""
        boundary = f"fqk-{secrets.token_hex(16)}"
        body = build_multipart(filename, folder_id, content, content_type, boundary)
        try:
            r = self._request("POST", "/upload/files/content", body,
                              f"multipart/form-data; boundary={boundary}")
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            conflict = json.loads(exc.read().decode() or "{}")
            file_id = (conflict.get("context_info", {})
                       .get("conflicts", {}).get("id"))
            if not file_id:
                raise
            r = self._request("POST", f"/upload/files/{file_id}/content", body,
                              f"multipart/form-data; boundary={boundary}")
        entries = r.get("entries") or [r]
        return str(entries[0]["id"])


def maybe_box_snapshot(verdicts: list[Verdict], today: date,
                       dry_run: bool = False,
                       env: dict | None = None) -> bool:
    """Upload today's snapshot if enabled. Returns True if it ran.

    Never raises: Box is an optional extra, a Box failure must not break
    the GitHub issue flow — it is reported and the next wake retries.
    """
    env = os.environ if env is None else env
    if not box_snapshot_enabled(env):
        return False
    files = snapshot_files(verdicts, today)
    if dry_run:
        for name, content, _ in files:
            print(f"\n--- DRY RUN Box upload {name} ---")
            print(content.decode(), end="")
        print(f"dry-run: {len(files)} Box snapshot file(s) would upload, "
              f"nothing sent.")
        return True
    try:
        base = env.get("FQK_BOX_GATEWAY_BASE_URL") or discover_gateway_base("box")
        box = BoxGateway(base)
        folder_id = env.get("FQK_BOX_FOLDER_ID", "").strip()
        if not folder_id:
            folder_id = box.ensure_folder(
                env.get("FQK_BOX_FOLDER_NAME", "").strip() or "free-quota-keeper")
        for name, content, content_type in files:
            file_id = box.upload(name, content, content_type, folder_id)
            print(f"box snapshot uploaded: {name} (file id {file_id})")
    except Exception as exc:  # optional extra — warn, don't fail the check
        print(f"warn: Box snapshot failed: {exc} (will retry next wake)",
              file=sys.stderr)
    return True


# --------------------------------------------------------------------------
# Status page
# --------------------------------------------------------------------------

STATUS_STYLE = {
    "ok":        ("🟢", "#1a7f37", "all good"),
    "due_soon":  ("🟡", "#bf8700", "expiring soon"),
    "chore_due": ("🟠", "#bc4c00", "chore due"),
    "expired":   ("🔴", "#cf222e", "expired"),
}


def render_html(verdicts: list[Verdict], today: date) -> str:
    order = {"expired": 0, "chore_due": 1, "due_soon": 2, "ok": 3}
    rows = []
    for v in sorted(verdicts, key=lambda x: (order[x.status],
                                             x.days_left if x.days_left is not None else 9999)):
        icon, color, label = STATUS_STYLE[v.status]
        left = "—" if v.days_left is None else (
            f"{v.days_left}d" if v.days_left >= 0 else f"{-v.days_left}d ago")
        rows.append(
            f"<tr><td>{icon}</td><td><strong>{html.escape(v.entry.platform)}</strong>"
            f"<br><small>{html.escape(v.entry.quota or v.entry.kind)}</small></td>"
            f"<td style='color:{color}'><strong>{label}</strong></td>"
            f"<td>{html.escape(v.entry.expires or 'recurring')}</td><td>{left}</td></tr>")
    n_alert = sum(1 for v in verdicts if v.needs_issue)
    mood = ("Everything is fine. The keeper goes back to sleep. 😴"
            if n_alert == 0 else
            f"{n_alert} thing(s) need a human. The keeper has filed the paperwork. 🗂️")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Free Quota Keeper</title>
<style>
 body{{font-family:system-ui,sans-serif;max-width:720px;margin:2rem auto;padding:0 1rem;color:#1f2328}}
 table{{border-collapse:collapse;width:100%}} td,th{{padding:.5rem;border-bottom:1px solid #d0d7de;text-align:left}}
 small{{color:#656d76}} .mood{{font-size:1.1rem}}
</style></head><body>
<h1>🧾 Free Quota Keeper</h1>
<p class="mood">{mood}</p>
<p><small>Checked {today.isoformat()} · runs on a Fly.io Sprite · wakes up, checks dates, files GitHub issues, sleeps. No LLM was billed for this page.</small></p>
<table><tr><th></th><th>Platform</th><th>Status</th><th>Expires</th><th>Left</th></tr>
{''.join(rows)}
</table></body></html>"""


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_check(args: argparse.Namespace) -> int:
    # Usage guardrail: a check run may never hang the Sprite awake.
    signal.alarm(RUN_TIMEOUT_SECONDS)
    today = date.fromisoformat(args.today) if args.today else date.today()
    entries = load_config(Path(args.config))
    verdicts = [evaluate(e, today) for e in entries]
    state_path = Path(args.state)
    state = load_state(state_path)
    actions = plan_actions(verdicts, state)

    for a in actions:
        v: Verdict = a["verdict"]
        print(f"[{v.status:9}] {v.headline}  -> {a['action']} ({a['reason']})")

    if args.html:
        Path(args.html).write_text(render_html(verdicts, today), encoding="utf-8")
        print(f"status page written to {args.html}")

    todo = [a for a in actions if a["action"] != "skip"]
    if args.dry_run:
        for a in todo:
            v = a["verdict"]
            print(f"\n--- DRY RUN {a['action']} issue"
                  f"{' #' + str(a['issue']) if a.get('issue') else ''} ---")
            print(issue_title(v))
            print(issue_body(v, today))
        print(f"\ndry-run: {len(todo)} issue action(s) would run, nothing sent.")
        maybe_box_snapshot(verdicts, today, dry_run=True)
        return 0

    if not todo:
        print("nothing to file; going back to sleep.")
        maybe_box_snapshot(verdicts, today)
        return 0

    repo = os.environ.get("FQK_REPO", "")
    if not repo:
        print("error: FQK_REPO (owner/repo) not set", file=sys.stderr)
        maybe_box_snapshot(verdicts, today)
        return 2
    base = os.environ.get("FQK_GATEWAY_BASE_URL") or discover_gateway_base()
    gh = GitHubGateway(base, repo)

    failures = 0
    for a in todo:  # one attempt each — no retry storms, next wake retries
        v = a["verdict"]
        try:
            if a["action"] == "create":
                num = gh.create_issue(issue_title(v), issue_body(v, today))
                state[v.entry.id] = {"fingerprint": v.fingerprint, "issue": num}
                print(f"created issue #{num} for {v.entry.id}")
            elif a["action"] == "update":
                gh.update_issue(a["issue"], issue_title(v), issue_body(v, today))
                state[v.entry.id] = {"fingerprint": v.fingerprint, "issue": a["issue"]}
                print(f"updated issue #{a['issue']} for {v.entry.id}")
            elif a["action"] == "close":
                gh.close_issue(a["issue"],
                               f"✅ {v.headline}. Closing — keeper back to sleep.")
                state[v.entry.id] = {"fingerprint": v.fingerprint, "issue": None}
                print(f"closed issue #{a['issue']} for {v.entry.id}")
        except (urllib.error.URLError, RuntimeError, KeyError) as exc:
            failures += 1
            print(f"error filing {v.entry.id}: {exc} (will retry next wake)",
                  file=sys.stderr)
    save_state(state_path, state)
    maybe_box_snapshot(verdicts, today)
    return 1 if failures else 0


def cmd_serve(args: argparse.Namespace) -> int:
    config = Path(args.config)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib name
            today = date.today()
            verdicts = [evaluate(e, today) for e in load_config(config)]
            body = render_html(verdicts, today).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # keep logs tiny
            pass

    print(f"serving status page on :{args.port} (Sprite wakes on request)")
    HTTPServer(("0.0.0.0", args.port), Handler).serve_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="evaluate entries and file/update issues")
    c.add_argument("--config", default="config.json")
    c.add_argument("--state", default="state.json")
    c.add_argument("--dry-run", action="store_true")
    c.add_argument("--today", help="override today (YYYY-MM-DD), for demos/tests")
    c.add_argument("--html", help="also write the status page to this file")
    c.set_defaults(fn=cmd_check)
    s = sub.add_parser("serve", help="serve the status page (Sprite service URL)")
    s.add_argument("--config", default="config.json")
    s.add_argument("--port", type=int, default=8080)
    s.set_defaults(fn=cmd_serve)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
