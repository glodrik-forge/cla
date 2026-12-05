# SPDX-FileCopyrightText: 2026 René Koch
# SPDX-License-Identifier: MIT
"""The CLA check of the Glodrik projects (README.md), run by a project's cla.yml workflow on its pull requests.

    python3 check.py      reads the GitHub event (GITHUB_EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_REPOSITORY)

Every author of a pull request's commits must have signed CLA.md: once, by posting config.json's sentence in a
pull request of any project. A signature goes into this repository's signatures file (CLA_TOKEN, a token that may
write this repository's contents); the pull request gets the status "CLA" and, while someone hasn't signed, one
comment saying who and how (GITHUB_TOKEN, the project's own). Commenting "recheck" checks again.

Accounts are matched by their number, which stays when an account is renamed. Bots and config.json's allowlist
don't sign. Commits whose e-mail address belongs to no GitHub account can't be checked: their authors must link it.
Nothing from the pull request is run or interpolated; its texts are only compared and quoted.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text())
API = "https://api.github.com"
MARKER = "<!-- glodrik-cla -->"
STATUS = "CLA"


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
    """A pull request's commit authors: the GitHub accounts (number: login) and the commits without one."""

    accounts: dict[int, str] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)


def is_bot(user: dict) -> bool:
    return user.get("type") == "Bot" or user["login"].endswith("[bot]")


def authors(gh: GitHub, repo: str, number: int) -> Authors:
    found = Authors()
    for c in gh.pages(f"/repos/{repo}/pulls/{number}/commits"):
        user = c.get("author")
        if not user:
            found.unknown.append(c["sha"][:7])
        elif not is_bot(user) and user["login"].lower() not in {a.lower() for a in CONFIG["allowlist"]}:
            found.accounts[user["id"]] = user["login"]
    return found


class Signatures:
    """The signatures file in this repository, read and written through the contents API."""

    def __init__(self, gh: GitHub) -> None:
        self.gh = gh
        self.path = f"/repos/{CONFIG['repository']}/contents/{CONFIG['signatures']}"

    def load(self) -> tuple[list[dict], str | None]:
        code, data = self.gh.request("GET", f"{self.path}?ref={CONFIG['branch']}")
        if code == 404:
            return [], None
        if code >= 300:
            raise SystemExit(f"cla: reading the signatures: {code} {data}")
        return json.loads(base64.b64decode(data["content"]))["signatures"], data["sha"]

    def add(self, entry: dict) -> None:
        """Appends entry unless its account signed already; retried when someone else wrote in between."""
        for _ in range(5):
            signatures, sha = self.load()
            if any(s["id"] == entry["id"] for s in signatures):
                return
            text = json.dumps({"signatures": [*signatures, entry]}, indent=2, ensure_ascii=False) + "\n"
            body = {
                "message": f"{entry['login']} signed the CLA in {entry['repository']}#{entry['pull_request']}",
                "content": base64.b64encode(text.encode()).decode(),
                "branch": CONFIG["branch"],
                **({"sha": sha} if sha else {}),
            }
            code, data = self.gh.request("PUT", self.path, body)
            if code < 300:
                return
            if code not in (409, 422):
                raise SystemExit(f"cla: writing the signatures: {code} {data}")
            time.sleep(1)
        raise SystemExit("cla: the signatures file kept changing; comment recheck")


def comment_text(missing: dict[int, str], unknown: list[str]) -> str:
    lines = [
        MARKER,
        "Thank you for your pull request! Before it can be merged, every author of its commits signs the "
        f"[Glodrik Contributor License Agreement]({CONFIG['document']}) once, for all Glodrik projects.",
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
    if unknown:
        lines += [
            "",
            "These commits have an author e-mail address that belongs to no GitHub account, so they can't be checked: "
            + ", ".join(unknown)
            + ". Add the address to your GitHub account, or change the commits' author, then comment `recheck`.",
        ]
    return "\n".join(lines)


def run(gh: GitHub, cla: GitHub, event_name: str, event: dict, repo: str) -> str:
    """Handles one event; returns the status it set, or "" if the event wasn't for it."""
    if event_name == "issue_comment":
        if event["issue"].get("pull_request") is None or event.get("action") != "created":
            return ""
        body = event["comment"]["body"].strip()
        if body not in (CONFIG["sentence"], "recheck"):
            return ""
        number = event["issue"]["number"]
    elif event_name == "pull_request_target":
        number = event["pull_request"]["number"]
    else:
        return ""
    pr = gh.call("GET", f"/repos/{repo}/pulls/{number}")
    if pr["state"] != "open":
        return ""

    found = authors(gh, repo, number)
    signatures = Signatures(cla)
    if event_name == "issue_comment" and body == CONFIG["sentence"]:
        user = event["comment"]["user"]
        if user["id"] in found.accounts:
            signatures.add(
                {
                    "login": user["login"],
                    "id": user["id"],
                    "signed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "version": CONFIG["version"],
                    "repository": repo,
                    "pull_request": number,
                    "comment_id": event["comment"]["id"],
                }
            )
    signed = {s["id"] for s in signatures.load()[0] if s["version"] == CONFIG["version"]}
    missing = {i: login for i, login in found.accounts.items() if i not in signed}
    ok = not missing and not found.unknown

    state = "success" if ok else "failure"
    description = "Every author signed the CLA" if ok else "Not every author signed the CLA yet"
    gh.call(
        "POST",
        f"/repos/{repo}/statuses/{pr['head']['sha']}",
        {"state": state, "context": STATUS, "description": description, "target_url": CONFIG["document"]},
    )
    ours = [c for c in gh.pages(f"/repos/{repo}/issues/{number}/comments") if c["body"].startswith(MARKER)]
    if ok:
        if ours:
            text = f"{MARKER}\nEvery author has signed the [CLA]({CONFIG['document']}). Thank you!"
            gh.call("PATCH", f"/repos/{repo}/issues/comments/{ours[0]['id']}", {"body": text})
    else:
        text = comment_text(missing, found.unknown)
        if ours:
            if ours[0]["body"] != text:
                gh.call("PATCH", f"/repos/{repo}/issues/comments/{ours[0]['id']}", {"body": text})
        else:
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
