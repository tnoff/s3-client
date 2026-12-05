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
`.github/workflows/release.yml`, which assembles the changelog, tags and creates the GitHub release with the
shared workflows in `tnoff/github-workflows`. Renovate PRs from `renovate/dev-*` branches get their bump and
changelog entry automatically. The package is not published to PyPI: consumers install it from the release tag.
