# Development

Setup, tests and linting. Usage is in [README.md](README.md); agent-facing internals in [AGENTS.md](AGENTS.md).

## Setup

```bash
python3.13 -m venv venv
source venv/bin/activate
pip install -e ".[test]"
```

## Running tests

The full suite with linting, the security scan and the coverage gate (100%) across py313-py315:

```bash
tox
```

Tests only:

```bash
pytest tests/
```

## Linting and security

```bash
pylint s3_client/
pylint --rcfile .pylintrc.test tests/
bandit -r s3_client/
```

All three run inside `tox` (the py315 leg) and must pass.

## Releasing

The version lives in the `VERSION` file (one line, semver, no `v` prefix). Merging a bump to `main` runs
`.github/workflows/cd.yml`, and only a push that changes `VERSION` is a release: one job folds the changelog fragments into `CHANGELOG.md`, pushes that commit with
`[skip ci]` so it starts no second run, tags it, creates the GitHub release and asks fleet-mirror to mirror the
repo. Every push to `main` is mirrored; a push that does not change `VERSION` does nothing else, so a fragment merged
without a bump waits in `changelog.d/` for the next one. The docs are published in a second job when `docs/`,
`mkdocs.yml`, `catalog-info.yaml` or one of the root pages `docs/` symlinks to (README, DEVELOPMENT, AGENTS, CONTRIBUTING) changed. The steps
are composite actions from `tnoff/github-workflows`. Renovate PRs from `renovate/dev-*` branches get their bump
and changelog entry automatically. The package is not published to PyPI: consumers install it from the release tag.

## Workflows

Three files in `.github/workflows/`, plus the fleet failure notifier:

- `ci.yml` runs on pull requests. The `CI result` job is the one the branch ruleset requires. Which jobs run
  depends on the files changed: the tests when `s3_client/`, `tests/`, `pyproject.toml`, `tox.ini`, `.pylintrc*` or
  `.github/` change; spellcheck when `README.md`, `.spellcheck/` or `.github/` change; the workflow contracts check
  when `.github/` changes. The secret scan always runs. The lists are in the `changes` job, so a new top-level
  source directory has to be added there.
- `cd.yml` runs on pushes to `main`: release, mirror and docs.
- `scheduled.yml` runs weekly, and by hand from the Actions tab. The weekly run does Renovate, branch cleanup and
  a full tox run on every interpreter (the coverage report is kept as an artifact for 30 days, and a failure
  alerts like any other). A manual run does Renovate only, unless you tick branch cleanup or set `tox` to `cache`
  (build the environments and save the cache for pull requests) or `full`.
