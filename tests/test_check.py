# SPDX-FileCopyrightText: 2026 René Koch
# SPDX-License-Identifier: MIT
"""check.py against a fake GitHub: python3 -m unittest discover tests"""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check  # noqa: E402

REPO = "glodrik-forge/glodrik"
SIGNATURES = f"/repos/{check.CONFIG['repository']}/contents/{check.CONFIG['signatures']}"
SENTENCE = check.CONFIG["sentence"]


def user(login: str, number: int, kind: str = "User") -> dict:
    return {"login": login, "id": number, "type": kind}


ANNA, BEN = user("anna", 1), user("ben", 2)


class FakeGitHub(check.GitHub):
    """One pull request (#5), its commits and comments, the statuses set and the signatures file."""

    def __init__(self, commits: list[dict | None], signatures: list[dict] | None = None, state: str = "open"):
        super().__init__("token")
        self.commits = [{"sha": f"{i:07d}abcdef", "author": a} for i, a in enumerate(commits, 1)]
        self.state = state
        self.comments: list[dict] = []
        self.statuses: list[dict] = []
        self.file = None if signatures is None else {"signatures": signatures}
        self.version = 0
        self.conflicts = 0  # PUTs that answer 409 first, as if someone else wrote

    def request(self, method, path, body=None):
        base = path.split("?")[0]
        if base == f"/repos/{REPO}/pulls/5":
            return 200, {"state": self.state, "head": {"sha": "head123"}}
        if base == f"/repos/{REPO}/pulls/5/commits":
            return 200, self.commits if "page=1" in path else []
        if base == f"/repos/{REPO}/statuses/head123":
            self.statuses.append(body)
            return 201, {}
        if base == f"/repos/{REPO}/issues/5/comments":
            if method == "POST":
                self.comments.append({"id": len(self.comments) + 1, "body": body["body"]})
                return 201, {}
            return 200, self.comments if "page=1" in path else []
        if base.startswith(f"/repos/{REPO}/issues/comments/"):
            number = int(base.rsplit("/", 1)[1])
            next(c for c in self.comments if c["id"] == number)["body"] = body["body"]
            return 200, {}
        if base == SIGNATURES:
            if method == "GET":
                if self.file is None:
                    return 404, {}
                content = base64.b64encode(json.dumps(self.file).encode()).decode()
                return 200, {"content": content, "sha": f"v{self.version}"}
            if self.conflicts:
                self.conflicts -= 1
                self.version += 1
                return 409, {}
            if body.get("sha") != (None if self.file is None else f"v{self.version}"):
                return 409, {}
            self.file = json.loads(base64.b64decode(body["content"]))
            self.version += 1
            return 200, {}
        raise AssertionError(f"unexpected {method} {path}")


def opened() -> tuple[str, dict]:
    return "pull_request_target", {"action": "opened", "pull_request": {"number": 5}}


def commented(text: str, by: dict = ANNA) -> tuple[str, dict]:
    return "issue_comment", {
        "action": "created",
        "issue": {"number": 5, "pull_request": {}},
        "comment": {"id": 99, "body": text, "user": by},
    }


def signed(*users: dict, version: str = check.CONFIG["version"]) -> list[dict]:
    return [{"login": u["login"], "id": u["id"], "version": version} for u in users]


class Check(unittest.TestCase):
    def run_event(self, gh: FakeGitHub, event: tuple[str, dict]) -> str:
        return check.run(gh, gh, event[0], event[1], REPO)

    def test_unsigned_author_gets_a_comment_and_a_failure(self):
        gh = FakeGitHub([ANNA, ANNA])
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertEqual(gh.statuses[-1]["context"], "CLA")
        (comment,) = gh.comments
        self.assertIn(SENTENCE, comment["body"])
        self.assertIn("Still to sign: @anna", comment["body"])
        self.run_event(gh, opened())  # a new push: the same comment, not a second one
        self.assertEqual(len(gh.comments), 1)

    def test_signing_in_the_pull_request(self):
        gh = FakeGitHub([ANNA], signatures=[])
        self.run_event(gh, opened())
        self.assertEqual(self.run_event(gh, commented(f"  {SENTENCE}\n")), "success")
        (entry,) = gh.file["signatures"]
        self.assertEqual((entry["login"], entry["id"], entry["pull_request"]), ("anna", 1, 5))
        self.assertEqual((entry["repository"], entry["comment_id"]), (REPO, 99))
        self.assertIn("Every author has signed", gh.comments[0]["body"])
        self.run_event(gh, commented(SENTENCE))  # signing again changes nothing
        self.assertEqual(len(gh.file["signatures"]), 1)

    def test_the_first_signature_creates_the_file(self):
        gh = FakeGitHub([ANNA])
        self.assertEqual(self.run_event(gh, commented(SENTENCE)), "success")
        self.assertEqual(len(gh.file["signatures"]), 1)

    def test_a_signature_counts_everywhere_and_after_a_rename(self):
        gh = FakeGitHub([user("anna-renamed", 1)], signatures=signed(ANNA))
        self.assertEqual(self.run_event(gh, opened()), "success")
        self.assertEqual(gh.comments, [])  # no comment when nothing's missing

    def test_every_author_signs(self):
        gh = FakeGitHub([ANNA, BEN], signatures=signed(ANNA))
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertIn("Still to sign: @ben", gh.comments[0]["body"])
        self.assertNotIn("@anna", gh.comments[0]["body"])

    def test_only_authors_sign_and_only_with_the_exact_sentence(self):
        gh = FakeGitHub([ANNA], signatures=[])
        self.assertEqual(self.run_event(gh, commented(SENTENCE, by=BEN)), "failure")
        self.assertEqual(gh.file["signatures"], [])
        self.assertEqual(self.run_event(gh, commented(SENTENCE.lower())), "")
        self.assertEqual(self.run_event(gh, commented(f"{SENTENCE} Thanks!")), "")
        self.assertEqual(gh.file["signatures"], [])

    def test_recheck(self):
        gh = FakeGitHub([ANNA], signatures=signed(ANNA))
        self.assertEqual(self.run_event(gh, commented("recheck", by=BEN)), "success")

    def test_an_older_version_does_not_count(self):
        gh = FakeGitHub([ANNA], signatures=signed(ANNA, version="0.9"))
        self.assertEqual(self.run_event(gh, opened()), "failure")

    def test_bots_and_the_allowlist_do_not_sign(self):
        gh = FakeGitHub([user("renovate[bot]", 3, "Bot"), user("helper", 4, "Bot")])
        self.assertEqual(self.run_event(gh, opened()), "success")
        check.CONFIG["allowlist"].append("Maintainer")
        try:
            gh = FakeGitHub([user("maintainer", 5)])
            self.assertEqual(self.run_event(gh, opened()), "success")
        finally:
            check.CONFIG["allowlist"].remove("Maintainer")

    def test_commits_without_an_account(self):
        gh = FakeGitHub([None], signatures=[])
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertIn("0000001", gh.comments[0]["body"])
        self.assertNotIn("Still to sign", gh.comments[0]["body"])

    def test_a_concurrent_signature_is_kept(self):
        gh = FakeGitHub([ANNA], signatures=[])
        gh.conflicts = 2
        self.assertEqual(self.run_event(gh, commented(SENTENCE)), "success")
        self.assertEqual(len(gh.file["signatures"]), 1)

    def test_closed_pull_requests_and_other_events_are_left_alone(self):
        gh = FakeGitHub([ANNA], state="closed")
        self.assertEqual(self.run_event(gh, opened()), "")
        issue = commented(SENTENCE)
        issue[1]["issue"].pop("pull_request")
        self.assertEqual(self.run_event(FakeGitHub([ANNA]), issue), "")
        self.assertEqual(gh.statuses, [])


if __name__ == "__main__":
    unittest.main()
