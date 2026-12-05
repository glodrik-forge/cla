# AGENTS.md: the CLA

Rules for anyone, human or agent, changing this repository: the Glodrik Contributor License Agreement (`CLA.md`)
and the check the projects run on their pull requests (`check.py`). [`README.md`](README.md) is for contributors.

## Rules

- **`CLA.md` is a legal text.** Change it only when asked to. Any change to it, even a typo, is a new version: the
  check stops when `CLA.md` doesn't have `config.json`'s `document_sha256`. A new version changes `CLA.md`'s version,
  date and sentence (section 10), the sentence in `README.md`, and `version`, `sentence`, `signatures` and
  `document_sha256` in `config.json`, all in one change.
- `check.py` runs with secrets on pull requests from forks (`pull_request_target`). Nothing from a pull request is
  run, evaluated or put into a command; its texts are only compared and quoted. Keep it that way.
- Python 3.12 or newer, standard library only, so the projects' workflows need no install step.
- Projects run a pinned commit of this repository; a change here takes effect only when their `cla.yml` is pointed
  at the new commit.
- The test fakes GitHub's API (`tests/test_check.py`): every behaviour of the check has a test there.

## Checks

```sh
python3 -m unittest discover -s tests
python3 -m venv /tmp/cla-lint && /tmp/cla-lint/bin/pip install --require-hashes -r requirements-lint.txt
PATH=/tmp/cla-lint/bin:$PATH
ruff check . && ruff format --check . && yamllint . && reuse lint
actionlint && zizmor --offline .github                    # after changing .github/
```
