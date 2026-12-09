# Contributing

## Layout

| Path | What it holds |
| --- | --- |
| `src/hevo_mcp_server/` | The server: `tools.py` (tools and dispatch), `auth.py` (key file, regions), `client.py` (calls to Hevo), `settings.py` (every setting), `approval.py`, `guards.py`, `validation.py`, `secrets.py`. |
| `src/hevo_mcp_server/manifest/` | The endpoint catalog, generated from `openapi/` and `endpoint_overrides.json` by `build_manifest.py`. Never edited by hand. |
| `skills/hevo-pipelines/` | The skill the plugins read and the package ships. |
| `.claude-plugin/`, `.codex-plugin/`, `.agents/` | Plugin manifests for Claude Code and Codex. |
| `config/hevo_mcp.toml` | Every setting with its default. |
| `tests/` | Tests against a mocked Hevo API; no key needed. |

## Working on it

```sh
uv sync                                   # environment
uv run pytest -q                          # tests
uvx ruff check .                          # lint
uv run python build_manifest.py --check   # the manifest matches the specs
claude --plugin-dir .                     # try the plugin from this folder in Claude Code
```

The plugin marketplaces install a release tag (`ref` in `.claude-plugin/marketplace.json` and
`.agents/plugins/marketplace.json`, set by `scripts/set_version.py`), not the branch you're on, so use
`--plugin-dir` to try local changes.

- To change an endpoint, edit `openapi/` or `endpoint_overrides.json` and run `build_manifest.py`; CI fails if
  the committed manifest is stale.
- Every endpoint needs a `records` entry in `endpoint_overrides.json`. Endpoints that return pipeline records
  are not served: the server returns configuration and metadata only.
- Read-only is the default, approval prompts can't be bypassed, and the server never prints or logs a key.
- A new setting goes in `settings.py` and `config/hevo_mcp.toml`; a test keeps the two equal.
- The skill names only tools and endpoints that exist; a test checks it.

## Pull requests

- Name branches `feature/<description>` or `fix/<description>`.
- Write PR titles as `type(scope): description`, for example `fix(secrets): improve file handling`. PRs are
  squash-merged, so the title becomes the commit message.
- **Keep branch names, commit messages, PR titles and PR descriptions neutral.** This repository is public,
  and a change can be read before users have upgraded. Say only what kind of change it is (a fix, a feature,
  docs, maintenance) with at most one short, general line. Never describe what was wrong, how it could be
  triggered, which field, endpoint or value was affected, who reported it, or how it was found. Don't label
  a change as a security fix either: the label alone tells a reader where to look. Write
  `fix(core): improve result handling` or `chore: maintenance update`. A `CHANGELOG.md` entry for such a
  change is one general line under **Fixes**, without the word "security".
- Run `uv run pytest -q`, `uvx ruff check .` and `uv run python build_manifest.py --check` before opening
  a PR. CI runs the same, plus a secret scan, a dependency audit and an install of the built package.
- Don't put keys, hostnames other than Hevo's public regions, or personal details in code, tests, commit
  messages or PR descriptions.

## Dependencies

`constraints.txt` pins every dependency at its `uv.lock` version. The plugins and the documented `uvx`
commands install with it, and a copy ships inside the package so `hevo_whoami` can report whether an
install matches it. After changing dependencies (`uv lock`), run
`uv run python scripts/set_version.py --constraints`; a test fails while it's stale. The launch commands
pass `--python` with the version in `.python-version`, the one CI tests; a test fails if one doesn't.

## Releasing

`uv run python scripts/set_version.py <version>` sets the version in `pyproject.toml`, every plugin
manifest and every install-from-tag reference in the README, and updates `uv.lock` and `constraints.txt`
(`--check` only reports). Every release needs a new version: uv caches the server by version, and a
version on PyPI can never be replaced.

Merge, tag the merged commit `v<version>` and push the tag. `.github/workflows/release.yml` builds the
wheel and the source package, attests them, publishes them with `SHA256SUMS` as a GitHub release and,
after an approval in the `pypi` environment, uploads them to PyPI with trusted publishing. The plugins
install from the tag, and `hevo_whoami` tells older installs that a newer version is available.

`scripts/package_check.py` installs a built wheel and runs it over stdio as a customer would;
`claude plugin validate .` checks the Claude Code manifest.
