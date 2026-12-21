# Contributing

How to develop, test and release the plugin. User documentation is in the [README](README.md).

## Setup

```bash
git clone https://github.com/Juzekkk/netbox-plugin-config-officer-2.git
cd netbox-plugin-config-officer-2
poetry install                    # plugin + dev tools in .venv
poetry run pre-commit install     # checks on every commit (see below)
```

On every commit, pre-commit formats and lints the code (ruff), runs basic file checks and the unit tests, and checks the commit message. Run all checks by hand with `poetry run pre-commit run --all-files`.

## Tests

| Tests | Needs | Command |
|---|---|---|
| Unit | nothing | `poetry run pytest tests/unit` |
| All (unit + integration) | NetBox checkout, PostgreSQL, Redis | `NETBOX_PATH=.netbox poetry run pytest --reuse-db` |

One-time preparation for the integration tests:

```bash
docker compose -f tests/services.yml up -d    # PostgreSQL + Redis
poetry run scripts/setup-netbox.sh            # NetBox (version from .netbox-version) into .netbox/
```

The BGP sync tests also need the netbox-bgp plugin (`poetry run pip install "netbox-bgp>=0.20,<0.21"` for NetBox 4.7); without it they are skipped.

The first run builds NetBox's test database (about 5 minutes); `--reuse-db` keeps it, so later runs take under a minute. Leave `--reuse-db` out once after adding a migration.

| Directory | Contents |
|---|---|
| `tests/unit/` | Pure Python: settings, parsers, redaction, Git storage, config diff, webhook |
| `tests/integration/` | Real NetBox: collection runs against a fake network, NetBox sync, compliance, schedules, views and permissions, REST API |
| `tests/fixtures/<platform>/` | Captured CLI output. Add a file here when a parser has to understand new output |

GitHub Actions runs the same checks on every push and pull request (`.github/workflows/ci.yml`): pre-commit, commit messages, and all tests against the pinned NetBox version and the latest NetBox release. The run against the latest release does not block merging; it is also repeated every Monday, so a NetBox release that breaks the plugin shows up before you upgrade.

## Commit messages

[Conventional Commits](https://www.conventionalcommits.org/), checked by pre-commit and CI:

```
feat: collect VLANs from switches
fix(parsers): read NX-OS speeds given in Gb/s
docs: describe the webhook payload
```

Other types: `test`, `ci`, `build`, `refactor`, `chore`. A breaking change gets a `!` (`feat!: ...`) or a `BREAKING CHANGE:` line in the body. The commit types decide the next version number and become the changelog.

## Making a change

`main` is protected: every change goes through a pull request.

```bash
git checkout main && git pull
git checkout -b feat/short-description       # or fix/..., docs/...
# ... edit, add tests, update README.md if settings or behaviour change ...
poetry run pytest tests/unit                  # also run by pre-commit
git add -A
git commit -m "feat(collection): what the change does"   # Conventional Commits, see above
git push -u origin feat/short-description
gh pr create --fill                           # or open the pull request on GitHub
```

Wait for CI (pre-commit and all tests) to pass, then merge. Only the release pull request below must be merged with a merge commit. If you squash a feature pull request, its title becomes the commit message on `main`, so the title must be a Conventional Commit too: the changelog and the next version are made from it.

## Releasing

A release takes two steps: a pull request with the version bump, then the tag, pushed only after that pull request is merged. The tag starts the release workflow (`.github/workflows/release.yml`).

**1. Check what will be released.** Start from an up-to-date `main` whose last CI run passed:

```bash
git checkout main && git pull
gh run list --branch main --limit 3           # the last CI run must be green
poetry run cz bump --dry-run                  # the new version and changelog entry
```

**2. Bump the version on a release branch:**

```bash
git checkout -b release
poetry run cz bump              # updates pyproject.toml + CHANGELOG.md, commits, tags vX.Y.Z locally
git show --stat HEAD            # check the new CHANGELOG.md entry
git push -u origin release      # the branch only, not the tag yet
gh pr create --fill --title "bump: version X.Y.Z"
```

To reword the changelog entry: edit CHANGELOG.md, then `git commit --amend --no-edit`, `git tag -f vX.Y.Z` and `git push -f origin release`.

**3. Merge with a merge commit.** Use **Create a merge commit** (or `gh pr merge --merge`). Squash or rebase would replace the tagged commit, and the release workflow refuses a tag that is not on `main`.

**4. Push the tag:**

```bash
git checkout main && git pull
git merge-base --is-ancestor vX.Y.Z main && echo "tag is on main"   # must print
git push origin vX.Y.Z          # builds, publishes to PyPI, creates the GitHub release
gh run watch                    # follow the release workflow
git branch -d release && git push origin --delete release
```

If the pull request was squashed or rebased anyway, move the tag onto the merged commit first: `git tag -f vX.Y.Z main`, then push it.

**5. Check the result:** the new version is on [PyPI](https://pypi.org/project/netbox-plugin-config-officer-2/) and in the GitHub releases, and `pip install netbox-plugin-config-officer-2==X.Y.Z` works.

The version is derived from the commits since the last release (while the plugin is 0.x):

| Commits since the last release | Example |
|---|---|
| only `fix:` | 0.2.0 → 0.2.1 |
| at least one `feat:` or a breaking change | 0.2.0 → 0.3.0 |

Override it with `poetry run cz bump --increment PATCH` (or `MINOR`, `MAJOR`). Check the new CHANGELOG.md entry before pushing; to reword it, edit the file, `git commit --amend --no-edit` and move the tag with `git tag -f vX.Y.Z`.

The version exists only in `pyproject.toml`; the plugin reads it from the installed package.

**One-time PyPI setup.** Publishing uses PyPI trusted publishing, so no token is stored in GitHub. In the PyPI project's *Publishing* settings, add a GitHub publisher with owner `Juzekkk`, repository `netbox-plugin-config-officer-2`, workflow `release.yml` and environment `pypi`.

**Manual fallback**, if GitHub Actions cannot publish: `poetry build && poetry publish` (after `poetry config pypi-token.pypi <token>` once).

## Supporting a new NetBox version

1. Put the version in `.netbox-version` (used by CI and `scripts/setup-netbox.sh`).
2. `poetry run scripts/setup-netbox.sh` and run all tests.
3. Update `min_version` in `config_officer/__init__.py` and the compatibility table in the README if needed.
4. Update the netbox-bgp version in `.github/workflows/ci.yml` to the release for that NetBox version.
