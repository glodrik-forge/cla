# SPDX-FileCopyrightText: 2026 René Koch
# SPDX-License-Identifier: MIT
"""check.py against a fake GitHub: python3 -m unittest discover -s tests"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check  # noqa: E402

REPO = "glodrik-forge/glodrik"
SIGNATURES = f"/repos/{check.CONFIG['signatures_repository']}/contents/{check.CONFIG['signatures']}"
SENTENCE = check.CONFIG["sentence"]
DIGEST = hashlib.sha256((check.HERE / "CLA.md").read_bytes()).hexdigest()


def user(login: str, number: int, kind: str = "User") -> dict:
    return {"login": login, "id": number, "type": kind}


ANNA, BEN = user("anna", 1), user("ben", 2)


class FakeGitHub(check.GitHub):
    """One pull request (#5) with its commits and comments, the statuses set, and the signatures file."""

    def __init__(self, commits: list[dict | None], signatures: list[dict] | None = None, state: str = "open"):
        super().__init__("token")
        self.commits = [{"sha": f"{i:07d}abcdef", "author": a} for i, a in enumerate(commits, 1)]
        self.total = len(self.commits)  # what the pull request says it has
        self.state = state
        self.comments: list[dict] = []
        self.statuses: list[dict] = []
        self.file = None if signatures is None else {"signatures": signatures}
        self.version = 0
        self.conflicts = 0  # PUTs that answer 409 first, as if someone else wrote
        self.writes = 0

    def comment(self, by: dict, text: str) -> None:
        self.comments.append(
            {"id": 100 + len(self.comments), "user": by, "body": text, "created_at": "2026-12-05T10:00:00Z"}
        )

    def request(self, method, path, body=None):
        base = path.split("?")[0]
        first = "page=1" in path
        if base == f"/repos/{REPO}/pulls/5":
            return 200, {"number": 5, "state": self.state, "commits": self.total, "head": {"sha": "head123"}}
        if base == f"/repos/{REPO}/pulls/5/commits":
            return 200, self.commits if first else []
        if base == f"/repos/{REPO}/statuses/head123":
            self.statuses.append(body)
            return 201, {}
        if base == f"/repos/{REPO}/issues/5/comments":
            if method == "POST":
                self.comment(user("github-actions[bot]", 41898282, "Bot"), body["body"])
                return 201, {}
            return 200, self.comments if first else []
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
            self.writes += 1
            return 200, {}
        raise AssertionError(f"unexpected {method} {path}")

    def ours(self) -> list[dict]:
        return [c for c in self.comments if c["body"].startswith(check.MARKER)]


def opened() -> tuple[str, dict]:
    return "pull_request_target", {"action": "opened", "pull_request": {"number": 5}}


def commented(gh: FakeGitHub, text: str, by: dict = ANNA) -> tuple[str, dict]:
    gh.comment(by, text)
    return "issue_comment", {
        "action": "created",
        "issue": {"number": 5, "pull_request": {}},
        "comment": gh.comments[-1],
    }


def signed(*users: dict, version: str = check.CONFIG["version"]) -> list[dict]:
    return [{"login": u["login"], "id": u["id"], "version": version} for u in users]


class Check(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(check.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_event(self, gh: FakeGitHub, event: tuple[str, dict]) -> str:
        return check.run(gh, gh, event[0], event[1], REPO)

    def test_unsigned_author_gets_a_comment_and_a_failure(self):
        gh = FakeGitHub([ANNA, ANNA])
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertEqual(gh.statuses[-1]["context"], "CLA")
        (comment,) = gh.ours()
        self.assertIn(SENTENCE, comment["body"])
        self.assertIn("Still to sign: @anna", comment["body"])
        self.run_event(gh, opened())  # a new push: the same comment, not a second one
        self.assertEqual(len(gh.ours()), 1)

    def test_the_link_names_the_exact_text(self):
        gh = FakeGitHub([ANNA])
        self.run_event(gh, opened())
        url = gh.statuses[-1]["target_url"]
        self.assertTrue(url.startswith(check.CONFIG["source"] + "/blob/") and url.endswith("/CLA.md"))
        self.assertIn(url, gh.ours()[0]["body"])

    def test_signing_in_the_pull_request(self):
        gh = FakeGitHub([ANNA], signatures=[])
        self.run_event(gh, opened())
        self.assertEqual(self.run_event(gh, commented(gh, f"  {SENTENCE}\n")), "success")
        (entry,) = gh.file["signatures"]
        self.assertEqual((entry["login"], entry["id"], entry["pull_request"]), ("anna", 1, 5))
        self.assertEqual((entry["repository"], entry["document_sha256"]), (REPO, DIGEST))
        self.assertEqual(entry["signed_at"], "2026-12-05T10:00:00Z")
        self.assertIn("Every author has signed", gh.ours()[0]["body"])
        self.run_event(gh, commented(gh, SENTENCE))  # signing again changes nothing
        self.assertEqual((len(gh.file["signatures"]), gh.writes), (1, 1))

    def test_the_first_signature_creates_the_file(self):
        gh = FakeGitHub([ANNA])
        self.assertEqual(self.run_event(gh, commented(gh, SENTENCE)), "success")
        self.assertEqual(len(gh.file["signatures"]), 1)

    def test_a_signature_whose_run_was_dropped_counts_at_the_next_run(self):
        gh = FakeGitHub([ANNA, BEN], signatures=[])
        gh.comment(ANNA, SENTENCE)  # its run never happened
        self.assertEqual(self.run_event(gh, commented(gh, SENTENCE, by=BEN)), "success")
        self.assertEqual({s["login"] for s in gh.file["signatures"]}, {"anna", "ben"})
        self.assertEqual(gh.writes, 1)

    def test_a_signature_counts_everywhere_and_after_a_rename(self):
        gh = FakeGitHub([user("anna-renamed", 1)], signatures=signed(ANNA))
        self.assertEqual(self.run_event(gh, opened()), "success")
        self.assertEqual(gh.ours(), [])  # no comment when nothing's missing

    def test_every_author_signs(self):
        gh = FakeGitHub([ANNA, BEN], signatures=signed(ANNA))
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertIn("Still to sign: @ben", gh.ours()[0]["body"])
        self.assertNotIn("@anna", gh.ours()[0]["body"])

    def test_only_authors_sign_and_only_with_the_exact_sentence(self):
        gh = FakeGitHub([ANNA], signatures=[])
        self.assertEqual(self.run_event(gh, commented(gh, SENTENCE, by=BEN)), "failure")
        self.assertEqual(self.run_event(gh, commented(gh, SENTENCE.lower())), "failure")
        self.assertEqual(self.run_event(gh, commented(gh, f"{SENTENCE} Thanks!")), "failure")
        self.assertEqual((gh.file["signatures"], gh.writes), ([], 0))

    def test_recheck(self):
        gh = FakeGitHub([ANNA], signatures=signed(ANNA))
        self.assertEqual(self.run_event(gh, commented(gh, "recheck", by=BEN)), "success")

    def test_an_older_version_does_not_count(self):
        gh = FakeGitHub([ANNA], signatures=signed(ANNA, version="0.9"))
        self.assertEqual(self.run_event(gh, opened()), "failure")

    def test_bots_and_the_allowlist_do_not_sign(self):
        gh = FakeGitHub([user("renovate[bot]", 3, "Bot"), user("helper", 4, "Bot")])
        self.assertEqual(self.run_event(gh, opened()), "success")
        with mock.patch.dict(check.CONFIG, {"allowlist": ["Maintainer"]}):
            self.assertEqual(self.run_event(FakeGitHub([user("maintainer", 5)]), opened()), "success")

    def test_commits_without_an_account(self):
        gh = FakeGitHub([None], signatures=[])
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertIn("0000001", gh.ours()[0]["body"])
        self.assertNotIn("Still to sign", gh.ours()[0]["body"])

    def test_more_commits_than_github_lists(self):
        gh = FakeGitHub([ANNA], signatures=signed(ANNA))
        gh.total = 300
        self.assertEqual(self.run_event(gh, opened()), "failure")
        self.assertIn("more than 250 commits", gh.ours()[0]["body"])

    def test_a_concurrent_signature_is_kept(self):
        gh = FakeGitHub([ANNA], signatures=[])
        gh.conflicts = 2
        self.assertEqual(self.run_event(gh, commented(gh, SENTENCE)), "success")
        self.assertEqual(len(gh.file["signatures"]), 1)

    def test_closed_pull_requests_and_other_events_are_left_alone(self):
        gh = FakeGitHub([ANNA], state="closed")
        self.assertEqual(self.run_event(gh, opened()), "")
        name, issue = commented(FakeGitHub([ANNA]), SENTENCE)
        issue["issue"].pop("pull_request")
        self.assertEqual(check.run(gh, gh, name, issue, REPO), "")
        self.assertEqual(gh.statuses, [])


if __name__ == "__main__":
    unittest.main()
