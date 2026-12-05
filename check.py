# SPDX-FileCopyrightText: 2026 René Koch
# SPDX-License-Identifier: MIT
"""The CLA check of the Glodrik projects, run by a project's cla.yml on its pull requests and their comments.

    python3 check.py      reads the GitHub event (GITHUB_EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_REPOSITORY)

Every author of a pull request's commits must have signed CLA.md, once, by posting config.json's sentence in a pull
request of any project. Each run reads all of the pull request's comments, so a signature counts even if GitHub
dropped the run its comment started. Signatures go into the private signatures repository (CLA_TOKEN: may write
that repository's contents, nothing else), with the CLA's SHA-256, so they name the exact text. The pull request gets
the status "CLA" and, while someone hasn't signed, one comment saying who and how (GITHUB_TOKEN, the project's own).

Accounts are matched by their number, which stays when an account is renamed. Bots and config.json's allowlist don't
sign. Commits whose e-mail address belongs to no GitHub account can't be checked, nor pull requests with more commits
than GitHub lists (250): both keep the status failed. Co-authors named in commit messages aren't checked.
Nothing from the pull request is run or interpolated; its texts are only compared and quoted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text())
API = "https://api.github.com"
MARKER = "<!-- glodrik-cla -->"
STATUS = "CLA"
MAX_COMMITS = 250  # what GitHub lists of a pull request's commits


def document() -> tuple[str, str]:
    """The CLA's URL at the commit this check runs from, and the SHA-256 of its text."""
    git = ["git", "-C", str(HERE), "rev-parse", "HEAD"]  # fixed arguments, git from PATH
    r = subprocess.run(git, capture_output=True, text=True, check=False)  # noqa: S603
    commit = r.stdout.strip() if r.returncode == 0 else "main"
    return f"{CONFIG['source']}/blob/{commit}/CLA.md", hashlib.sha256((HERE / "CLA.md").read_bytes()).hexdigest()


class GitHub:
    """GitHub's REST API with one token."""

    def __init__(self, token: str) -> None:
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        req = urllib.request.Request(  # noqa: S310 - always https://api.github.com
            API + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "glodrik-cla",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
                raw = r.read()
                return r.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw) if raw else None
            except ValueError:
                return e.code, None

    def call(self, method: str, path: str, body: dict | None = None):
        code, data = self.request(method, path, body)
        if code >= 300:
            raise SystemExit(f"cla: {method} {path}: {code} {data}")
        return data

    def pages(self, path: str) -> list:
        out, page = [], 1
        while True:
            sep = "&" if "?" in path else "?"
            batch = self.call("GET", f"{path}{sep}per_page=100&page={page}")
            out += batch
            if len(batch) < 100:
                return out
            page += 1


@dataclass
class Authors:
    """A pull request's commit authors: the GitHub accounts (number: login), the commits without one, and whether
    GitHub listed all commits."""

    accounts: dict[int, str] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    complete: bool = True


def is_bot(user: dict) -> bool:
    return user.get("type") == "Bot" or user["login"].endswith("[bot]")


def authors(gh: GitHub, repo: str, pr: dict) -> Authors:
    commits = gh.pages(f"/repos/{repo}/pulls/{pr['number']}/commits")
    found = Authors(complete=len(commits) >= pr["commits"])
    allowed = {a.lower() for a in CONFIG["allowlist"]}
    for c in commits:
        user = c.get("author")
        if not user:
            found.unknown.append(c["sha"][:7])
        elif not is_bot(user) and user["login"].lower() not in allowed:
            found.accounts[user["id"]] = user["login"]
    return found


class Signatures:
    """The signatures file in the signatures repository, read and written through the contents API."""

    def __init__(self, gh: GitHub) -> None:
        self.gh = gh
        self.path = f"/repos/{CONFIG['signatures_repository']}/contents/{CONFIG['signatures']}"

    def load(self) -> tuple[list[dict], str | None]:
        code, data = self.gh.request("GET", f"{self.path}?ref={CONFIG['branch']}")
        if code == 404:
            return [], None
        if code >= 300:
            raise SystemExit(f"cla: reading the signatures: {code} {data}")
        return json.loads(base64.b64decode(data["content"]))["signatures"], data["sha"]

    def add(self, entries: list[dict]) -> list[dict]:
        """Appends the entries whose accounts haven't signed yet, in one commit, retried when someone else wrote in
        between; returns all signatures."""
        for _ in range(5):
            signatures, sha = self.load()
            known = {s["id"] for s in signatures}
            new = [e for e in entries if e["id"] not in known]
            if not new:
                return signatures
            text = json.dumps({"signatures": [*signatures, *new]}, indent=2, ensure_ascii=False) + "\n"
            names = ", ".join(e["login"] for e in new)
            body = {
                "message": f"{names} signed the CLA in {new[0]['repository']}#{new[0]['pull_request']}",
                "content": base64.b64encode(text.encode()).decode(),
                "branch": CONFIG["branch"],
                **({"sha": sha} if sha else {}),
            }
            code, data = self.gh.request("PUT", self.path, body)
            if code < 300:
                return [*signatures, *new]
            if code not in (409, 422):
                raise SystemExit(f"cla: writing the signatures: {code} {data}")
            time.sleep(1)
        raise SystemExit("cla: the signatures file kept changing; comment recheck")


def comment_text(url: str, missing: dict[int, str], found: Authors) -> str:
    lines = [
        MARKER,
        "Thank you for your pull request! Before it can be merged, every author of its commits signs the "
        f"[Glodrik Contributor License Agreement]({url}) once, for all Glodrik projects.",
    ]
    if missing:
        lines += [
            "",
            "To sign, read the agreement and post this comment:",
            "",
            "```text",
            CONFIG["sentence"],
            "```",
            "",
            "Still to sign: " + ", ".join(f"@{login}" for login in sorted(missing.values(), key=str.lower)),
        ]
    if found.unknown:
        lines += [
            "",
            "These commits have an author e-mail address that belongs to no GitHub account, so they can't be checked: "
            + ", ".join(found.unknown)
            + ". Add the address to your GitHub account, or change the commits' author, then comment `recheck`.",
        ]
    if not found.complete:
        lines += [
            "",
            f"This pull request has more than {MAX_COMMITS} commits, more than GitHub lets the check see. "
            "Please combine its commits or split it.",
        ]
    return "\n".join(lines)


def pull_request_number(event_name: str, event: dict) -> int | None:
    """The pull request the event is about, if the check should run for it."""
    if event_name == "pull_request_target":
        return event["pull_request"]["number"]
    if event_name == "issue_comment" and event.get("action") == "created":
        if event["issue"].get("pull_request") is not None:
            return event["issue"]["number"]
    return None


def run(gh: GitHub, cla: GitHub, event_name: str, event: dict, repo: str) -> str:
    """Handles one event; returns the status it set, or "" if the event wasn't for it."""
    number = pull_request_number(event_name, event)
    if number is None:
        return ""
    pr = gh.call("GET", f"/repos/{repo}/pulls/{number}")
    if pr["state"] != "open":
        return ""
    url, digest = document()

    found = authors(gh, repo, pr)
    comments = gh.pages(f"/repos/{repo}/issues/{number}/comments")
    signing = [
        {
            "login": c["user"]["login"],
            "id": c["user"]["id"],
            "signed_at": c["created_at"],
            "version": CONFIG["version"],
            "document_sha256": digest,
            "repository": repo,
            "pull_request": number,
            "comment_id": c["id"],
        }
        for c in comments
        if c["body"].strip() == CONFIG["sentence"] and c["user"]["id"] in found.accounts
    ]
    signatures = Signatures(cla)
    stored = signatures.add(signing) if signing else signatures.load()[0]
    signed = {s["id"] for s in stored if s["version"] == CONFIG["version"]}
    missing = {i: login for i, login in found.accounts.items() if i not in signed}
    ok = not missing and not found.unknown and found.complete

    state = "success" if ok else "failure"
    description = "Every author signed the CLA" if ok else "Not every author signed the CLA yet"
    gh.call(
        "POST",
        f"/repos/{repo}/statuses/{pr['head']['sha']}",
        {"state": state, "context": STATUS, "description": description, "target_url": url},
    )
    ours = [c for c in comments if c["body"].startswith(MARKER)]
    text = (
        f"{MARKER}\nEvery author has signed the [CLA]({url}). Thank you!" if ok else comment_text(url, missing, found)
    )
    if ours:
        if ours[0]["body"] != text:
            gh.call("PATCH", f"/repos/{repo}/issues/comments/{ours[0]['id']}", {"body": text})
    elif not ok:
        gh.call("POST", f"/repos/{repo}/issues/{number}/comments", {"body": text})
    return state


def main() -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    state = run(
        GitHub(os.environ["GITHUB_TOKEN"]),
        GitHub(os.environ["CLA_TOKEN"]),
        os.environ["GITHUB_EVENT_NAME"],
        event,
        os.environ["GITHUB_REPOSITORY"],
    )
    print(f"cla: {state or 'nothing to do'}")


if __name__ == "__main__":
    sys.exit(main())
