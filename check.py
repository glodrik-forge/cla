# SPDX-FileCopyrightText: 2026 René Koch
# SPDX-License-Identifier: MIT
"""The CLA check of the Glodrik projects, run by a project's cla.yml on its pull requests and their comments.

    python3 check.py      reads the GitHub event (GITHUB_EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_REPOSITORY)

Every author of a pull request's commits, and every co-author its commit messages name (Co-authored-by), must have
signed CLA.md, once, by posting config.json's sentence in a pull request of any project, in a comment of its own that
wasn't edited. Each run reads all of the pull request's comments, so a signature counts even if GitHub dropped the
run its comment started. Signatures go into the private signatures repository (CLA_TOKEN: may write that repository's
contents, nothing else), with the version and SHA-256 of the CLA, and count only for that exact text; the check stops
if CLA.md hasn't config.json's SHA-256, since a changed text is a new version. The pull request gets
the status "CLA" and, while someone hasn't signed, one comment saying who and how (GITHUB_TOKEN, the project's own).

Accounts are matched by their number, which stays when an account is renamed. Bots, config.json's allowlist and its
ignored_coauthors (AI assistants: no person to sign) don't sign. Co-authors are found by the number in their GitHub
no-reply address (ID+login@users.noreply.github.com). Commits whose e-mail address belongs to no GitHub account,
co-authors with another address, and pull requests with more commits than GitHub lists (250) can't be checked: the
status stays failed. A pull request that changed during the run gets no status from it; the run of the change sets it.
Nothing from the pull request is run or interpolated; its texts are only compared and quoted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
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


COAUTHOR = re.compile(r"(.*?)\s*<([^<>\s]+)>")
NOREPLY = re.compile(r"([0-9]+)\+([A-Za-z0-9-]+(?:\[bot\])?)@users\.noreply\.github\.com", re.IGNORECASE)


def digest() -> str:
    """The SHA-256 of CLA.md, which must be config.json's: the terms of a version never change."""
    found = hashlib.sha256((HERE / "CLA.md").read_bytes()).hexdigest()
    if found != CONFIG["document_sha256"]:
        raise SystemExit("cla: CLA.md isn't the text of version " + CONFIG["version"] + ": a new text is a new version")
    return found


def document() -> str:
    """The CLA's URL at the commit this check runs from."""
    git = ["git", "-C", str(HERE), "rev-parse", "HEAD"]  # fixed arguments, git from PATH
    r = subprocess.run(git, capture_output=True, text=True, check=False)  # noqa: S603
    commit = r.stdout.strip() if r.returncode == 0 else "main"
    return f"{CONFIG['source']}/blob/{commit}/CLA.md"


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
    """Who wrote a pull request: the GitHub accounts (number: login) of its commits' authors and co-authors, the
    commits without one, the co-authors that can't be found, whether the pull request has no more commits than GitHub
    lists, and whether the commits listed are those of the pull request as read (it may have changed since)."""

    accounts: dict[int, str] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    unknown_coauthors: list[str] = field(default_factory=list)
    complete: bool = True
    current: bool = True


def is_bot(user: dict) -> bool:
    return user.get("type") == "Bot" or user["login"].endswith("[bot]")


def coauthor(gh: GitHub, name: str, email: str) -> dict | str | None:
    """A co-author's account, None if they don't sign, or their name if they can't be found."""
    if email.lower() in {e.lower() for e in CONFIG["ignored_coauthors"]}:
        return None
    m = NOREPLY.fullmatch(email)
    if not m:
        return name or "(no name)"
    code, user = gh.request("GET", f"/user/{m[1]}")  # by number: the login in the address may be an old one
    if code != 200:
        return name or m[2]
    return user


def coauthor_trailers(message: str) -> list[tuple[str, str]]:
    """Read Git's trailer block, including folded values, without treating prose as metadata."""
    git = ["git", "interpret-trailers", "--parse", "--no-divider"]
    result = subprocess.run(git, input=message, capture_output=True, text=True, check=True)  # noqa: S603
    authors = []
    for line in result.stdout.splitlines():
        name, _, value = line.partition(":")
        if name.lower() == "co-authored-by":
            match = COAUTHOR.fullmatch(value.strip())
            authors.append((match[1].strip(), match[2]) if match else ("(malformed co-author trailer)", ""))
    return authors


def authors(gh: GitHub, repo: str, pr: dict) -> Authors:
    commits = gh.pages(f"/repos/{repo}/pulls/{pr['number']}/commits")
    complete = pr["commits"] <= MAX_COMMITS
    current = not complete or (len(commits) == pr["commits"] and pr["head"]["sha"] in {c["sha"] for c in commits})
    found = Authors(complete=complete, current=current)
    allowed = {a.lower() for a in CONFIG["allowlist"]}

    def add(user: dict) -> None:
        if not is_bot(user) and user["login"].lower() not in allowed:
            found.accounts[user["id"]] = user["login"]

    for c in commits:
        if c.get("author"):
            add(c["author"])
        else:
            found.unknown.append(c["sha"][:7])
        message = c["commit"]["message"]
        if "co-authored-by" not in message.lower():
            continue
        for name, email in coauthor_trailers(message):
            who = coauthor(gh, name, email)
            if isinstance(who, dict):
                add(who)
            elif who and who not in found.unknown_coauthors:
                found.unknown_coauthors.append(who)
    return found


def key(signature: dict) -> tuple:
    """A signature's account and the exact text it signed."""
    return signature["id"], signature["version"], signature.get("document_sha256")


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
            known = {key(s) for s in signatures}
            new = [e for e in entries if key(e) not in known]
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
        "Thank you for your pull request! Before it can be merged, every author and co-author of its commits signs the "
        f"[Glodrik Contributor License Agreement]({url}) once, for all Glodrik projects.",
    ]
    if missing:
        lines += [
            "",
            "To sign, read the agreement and post this comment, as a new comment of its own:",
            "",
            "```text",
            CONFIG["sentence"],
            "```",
            "",
            "Still to sign: " + ", ".join(f"@{login}" for login in sorted(missing.values(), key=str.lower)),
        ]
    if found.unknown_coauthors:
        lines += [
            "",
            "These co-authors named in commit messages can't be checked: "
            + ", ".join(found.unknown_coauthors)
            + ". A co-author is named with their GitHub no-reply address, which their GitHub settings show under "
            "**Emails**. Change the commit messages, then comment `recheck`.",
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


def revision(pr: dict) -> tuple:
    """What decides a pull request's commits and whether it's open. Not the base branch's commit: it moves without an
    event for the pull request, and a run that sets no status must be followed by one that does."""
    return pr["state"], pr["head"]["sha"], pr["base"]["ref"], pr["commits"]


def run(gh: GitHub, cla: GitHub, event_name: str, event: dict, repo: str) -> str:
    """Handles one event; returns the status it set, or "" if the event wasn't for it."""
    number = pull_request_number(event_name, event)
    if number is None:
        return ""
    pr = gh.call("GET", f"/repos/{repo}/pulls/{number}")
    if pr["state"] != "open":
        return ""
    sha256, url = digest(), document()

    found = authors(gh, repo, pr)
    if not found.current:
        return ""  # pushed to while read: the run of the push sets the status
    comments = gh.pages(f"/repos/{repo}/issues/{number}/comments")
    signing = [
        {
            "login": c["user"]["login"],
            "id": c["user"]["id"],
            "signed_at": c["created_at"],
            "version": CONFIG["version"],
            "document_sha256": sha256,
            "repository": repo,
            "pull_request": number,
            "comment_id": c["id"],
        }
        for c in comments
        if c["body"].strip() == CONFIG["sentence"]
        and c["user"]["id"] in found.accounts
        and c["updated_at"] == c["created_at"]  # an edited comment could predate its sentence
    ]
    signatures = Signatures(cla)
    stored = signatures.add(signing) if signing else signatures.load()[0]
    signed = {s["id"] for s in stored if s["version"] == CONFIG["version"] and s.get("document_sha256") == sha256}
    missing = {i: login for i, login in found.accounts.items() if i not in signed}
    ok = not missing and not found.unknown and not found.unknown_coauthors and found.complete

    if revision(gh.call("GET", f"/repos/{repo}/pulls/{number}")) != revision(pr):
        return ""  # the PR changed while we read it

    state = "success" if ok else "failure"
    description = "Every author signed the CLA" if ok else "Not every author has signed the CLA yet"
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
