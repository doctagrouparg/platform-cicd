# platform-cicd

GitHub Actions workflows shared by every project. They are fixed here once, and each repository uses them by version.

> This repository is public. It holds no keys, IP addresses, domains or client names: each project passes them as secrets or inputs.

## Use it in a project

Create `.github/workflows/ci.yml`:

```yaml
name: CI

on:
  pull_request:
    types: [opened, synchronize, reopened, edited]

permissions:
  contents: read

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

jobs:
  ci:
    uses: doctagrouparg/platform-cicd/.github/workflows/ci.yml@v1.0.0
    with:
      repo-type: deployable
```

`edited` is required: without it, someone could open the pull request against `develop`, change its base to `master` and keep the green checks.

| Input | Values | Default |
| --- | --- | --- |
| `repo-type` | `deployable`, `library` or `prototype` | `deployable` |
| `working-directory` | Folder that contains `package.json` | `.` |
| `build` | Also run `pnpm run build` | `true` |

## What it checks

| Check | What it does |
| --- | --- |
| PR rules | Each long-lived branch only accepts the right source, and the title starts with `feat`, `fix`, `refactor`, `test`, `docs` or `chore` |
| Quality | Installs without running dependency scripts, then runs `lint`, `typecheck`, `test` and `build` |
| Secrets | Scans the code and its full history for keys |
| Dependencies | Fails on high or critical vulnerabilities |

## What the project needs

- `pnpm-lock.yaml` committed.
- In `package.json`: `packageManager` with the exact pnpm version, `engines.node`, and the `lint`, `typecheck`, `test` and `build` scripts. If one is missing, the check fails.

## Which branches each one accepts

| Type | Into `develop` | Into `staging` | Into `master` |
| --- | --- | --- | --- |
| `deployable` | `feature/*`, `fix/*`, `renovate/*`, `dependabot/*`, `master` | `develop`, `master` | `staging`, `hotfix/*` |
| `library` | `feature/*`, `fix/*`, `renovate/*`, `dependabot/*`, `master` | — | `develop`, `hotfix/*` |
| `prototype` | `feature/*`, `fix/*`, `renovate/*`, `dependabot/*` | — | — |

## Make it mandatory

In the ruleset of each branch, enable **Require status checks to pass** and add, after the first run:

- `ci / PR rules`
- `ci / Quality`
- `ci / Secrets`
- `ci / Dependencies`

Do not enable **Require branches to be up to date before merging** on `staging` or `master`.

## Change a workflow

1. Create a `feature/…` or `fix/…` branch from `develop` and open a pull request.
2. `Test` lints the files, runs the cases in `tests/pr_rules.py` and `tests/secret_scan.py`, and runs the workflow on `tests/example`.
3. Open a pull request from `develop` to `master`.
4. Tag the version on `master`: `v1.0.1` for a fix, `v1.1.0` for an addition and `v2.0.0` when projects have to change something.

To run the cases locally: `python3 tests/pr_rules.py` and `python3 tests/secret_scan.py`. The second one needs Docker.
