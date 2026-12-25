# platform-cicd

GitHub Actions workflows shared by every project. They are fixed here once, and each repository uses them by version.

> This repository is public. It holds no keys, IP addresses, domains or client names: each project passes them as secrets or inputs.

| Workflow | What it does | Who starts it |
| --- | --- | --- |
| [`ci.yml`](#check-each-pull-request) | Checks each pull request | GitHub, on its own |
| [`deploy.yml`](#deploy) | Checks, builds, publishes and deploys an environment | A person |
| [`rollback.yml`](#go-back) | Goes back to a version that already ran there | A person |

A `deployable` repository has the three files. A `library` or a `prototype` only has `ci.yml`. Coming from [2.0.0](#coming-from-200) or from [1.0.0](#coming-from-100)? See what changes.

## Check each pull request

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
    uses: doctagrouparg/platform-cicd/.github/workflows/ci.yml@v3.1.0
    with:
      repo-type: deployable
```

`edited` is required: without it, someone could open the pull request against `develop`, change its base to `master` and keep the green checks.

| Input | Values | Default |
| --- | --- | --- |
| `repo-type` | `deployable`, `library` or `prototype` | `deployable` |
| `working-directory` | Folder that contains `package.json` | `.` |
| `build` | Also run `pnpm run build` | `true` |

| Check | What it does |
| --- | --- |
| PR rules | Each long-lived branch only accepts the right source, the title starts with `feat`, `fix`, `refactor`, `test`, `docs` or `chore`, and a hotfix brings nothing else |
| Quality | Installs without running dependency scripts, then runs `lint`, `typecheck`, `test` and `build` |
| Secrets | Scans the code and its full history for keys |
| Dependencies | Fails on high or critical vulnerabilities |

The project needs:

- `pnpm-lock.yaml` committed.
- In `package.json`: `packageManager` with the exact pnpm version, `engines.node`, and the `lint`, `typecheck`, `test` and `build` scripts. If one is missing, the check fails.

### Which branches each one accepts

| Into | `deployable` | `library` | `prototype` |
| --- | --- | --- | --- |
| `develop` | `feature/*`, `bugfix/*`, `hotfix/*`, `renovate/*`, `dependabot/*`, `master` | The same | `feature/*`, `bugfix/*`, `renovate/*`, `dependabot/*` |
| `release/X.Y.0` | `bugfix/*`, `hotfix/*` | — | — |
| `staging` | `release/X.Y.0`, `hotfix/*` | — | — |
| `master` | `release/X.Y.0`, `hotfix/*` | `develop`, `hotfix/*` | — |

- The title is checked in `develop` and in `release/*`, the ones that can squash: it becomes the commit message.
- A release is always `X.Y.0`. A PATCH version only comes from a hotfix.
- **A hotfix leaves from `master` and only carries its own commits.** It is rejected if it brings work from `develop`, or a merge of any other branch, which is what *Update branch* does. A `bugfix/…` branch into a release is rejected if it brings work from `develop`.
- If a hotfix conflicts with `develop` or with the release, solve it in a `bugfix/…` branch that leaves from that one and merges the hotfix. It goes in with a merge commit.

### Make it mandatory

In the ruleset of each branch, enable **Require status checks to pass** and add, after the first run:

- `ci / PR rules`
- `ci / Quality`
- `ci / Secrets`
- `ci / Dependencies`

In the one of `release/*`, also enable **Do not require status checks on creation**: a branch that was just created has none.

Do not enable **Require branches to be up to date before merging** in any branch: with a hotfix, it would bring `develop` into it.

## Deploy

Create `.github/workflows/deploy.yml`:

```yaml
name: Deploy
run-name: Deploy to ${{ inputs.environment }} ${{ inputs.version }}

on:
  workflow_dispatch:
    inputs:
      environment:
        description: Launch it from its branch (develop, staging or master)
        type: choice
        options: [develop, staging, production]
        required: true
      version:
        description: Only for production, the tag to deploy. For example, v1.5.0
        type: string

permissions:
  contents: read
  # To publish the image, to leave the record, and to know what was deployed before.
  packages: write
  deployments: write
  actions: read

# One at a time, in order. Without "queue: max", a new one would cancel the one that is waiting.
concurrency:
  group: deploy-${{ inputs.environment }}
  queue: max

jobs:
  deploy:
    uses: doctagrouparg/platform-cicd/.github/workflows/deploy.yml@v3.1.0
    with:
      # The name of its folder in /opt, on the server.
      project: shop
      environment: ${{ inputs.environment }}
      version: ${{ inputs.version }}
    # One by one, although they are in the environment: a secret that is not here arrives empty.
    secrets:
      VPS_HOST: ${{ secrets.VPS_HOST }}
      VPS_USER: ${{ secrets.VPS_USER }}
      VPS_SSH_KEY: ${{ secrets.VPS_SSH_KEY }}
      VPS_KNOWN_HOSTS: ${{ secrets.VPS_KNOWN_HOSTS }}
```

To launch it: **Actions → Deploy → Run workflow**, and choose the branch and the environment. GitHub only shows the button once the file is in the default branch, and each run uses the file of the branch that you choose: `staging` and `master` get theirs with the first release.

| Environment | Branch | What it deploys | Tag of its image |
| --- | --- | --- | --- |
| `develop` | `develop` | The latest | `develop-aabb001-152` |
| `staging` | `staging` | The latest. The version is the one of its release, or of the last hotfix | `staging-1.5.0-bbcc002-153` |
| `production` | `master` | The tag in `version` | `production-1.5.0-ccdd003-154` |

What it does, in order. If something fails, the next steps do not run:

1. Checks who launched it, from which branch, and the version.
2. In `production`, checks that the content of the tag is one that was deployed well in `staging`. For a hotfix, checks that its correction was deployed well in `develop`, over a version that was validated. It compares the content (the Git tree) and not the commit, which changes with each merge.
3. Runs the same checks as a pull request, on that exact code.
4. Checks that the images in the Dockerfile are pinned by digest, builds the image and publishes it in `ghcr.io/doctagrouparg/<repository>`. A tag is never written twice.
5. Connects to the server, after checking its identity, and tells it which image to run.
6. The server downloads the image, runs the migrations, replaces the containers and waits for their health check. If the new version is not healthy, it starts the previous one again and the run ends in red.
7. Leaves the [record](#the-record), also if it failed.

| Input | Values | Default |
| --- | --- | --- |
| `project` | The name of its folder in `/opt`, on the server. All the repositories of a project use the same one | Required |
| `environment` | `develop`, `staging` or `production` | Required |
| `version` | Only in `production`, and required there: `vX.Y.Z` | — |
| `working-directory` | Folder that contains `package.json`. It is also the build context | `.` |
| `build` | Also run `pnpm run build` in the checks | `true` |
| `dockerfile` | The Dockerfile, inside `working-directory` | `Dockerfile` |
| `publish-only` | Publish the image without deploying it, for a project that has no server yet. It leaves no record, so it does not count as tested | `false` |

### Configure each environment

In **Settings → Environments**, create `develop`, `staging` and `production`. In **Deployment branches and tags**, limit each one to its branch: `develop`, `staging` and `master`. In a private repository, this needs GitHub Pro.

Do it before the first launch, also with `publish-only`. If one is missing, GitHub does not create it: the run fails and says *Unable to fetch the information for the environment*.

| Name | Type | What it is |
| --- | --- | --- |
| `VPS_HOST` | Secret | Address of the server |
| `VPS_USER` | Secret | `gh-deploy` |
| `VPS_SSH_KEY` | Secret | The private key of this environment |
| `VPS_KNOWN_HOSTS` | Secret | The identity of the server, to know that it is the right one. `install.py` prints it |
| `VPS_PORT` | Variable | Only if SSH is not on port 22 |
| `NEXT_PUBLIC_…` | Variable | The ones of a frontend. They stay in the image, so they are never a secret |
| `PRODUCTION_DEPLOYERS` | Variable | Only in `production`: the GitHub users who can deploy, separated by commas. If it is empty, only the owner of the account |

The secrets go in the environment and never in the repository, where any workflow could read them.

### What the Dockerfile needs

- Every image that it downloads, pinned by digest: `FROM node:24-alpine@sha256:…`. Also in `COPY --from`, `RUN --mount` and `# syntax`.
- An `ARG` for each `NEXT_PUBLIC_…` variable, before the build. If the environment does not have it and there is no default, the image is not built.
- Dependencies from the lockfile, a `USER` that is not root, and a `.dockerignore` with `.git`, `node_modules` and `.env*`.
- If the program has to say which version it is, for example in its logs, `ARG APP_VERSION` and `ENV APP_VERSION=$APP_VERSION`. It gets the tag of its image, like `develop-aabb001-152`. It changes in every build, so both go at the end.

### Who can download the image

The first image creates its package, which is as visible as its repository. If the repository is public, anyone can download the image. Make it private as soon as the first launch ends: in the page of the package, **Package settings → Danger Zone → Change visibility**. It is done once, for all the images of that repository.

The documentation of GitHub says that a public package cannot be made private again. It worked on 2026-12-25, with one that had just been created.

## Go back

Create `.github/workflows/rollback.yml`:

```yaml
name: Rollback
run-name: Go back to ${{ inputs.version }} in ${{ inputs.environment }}

on:
  workflow_dispatch:
    inputs:
      environment:
        description: Launch it from its branch (develop, staging or master)
        type: choice
        options: [develop, staging, production]
        required: true
      version:
        description: Which one to go back to. Its version, its commit or its whole tag
        type: string
        required: true
      reason:
        description: Why. It stays in the record
        type: string
        required: true

permissions:
  contents: read
  # To leave the record.
  deployments: write

# The same group as in deploy.yml: they wait for each other.
concurrency:
  group: deploy-${{ inputs.environment }}
  queue: max

jobs:
  rollback:
    uses: doctagrouparg/platform-cicd/.github/workflows/rollback.yml@v3.1.0
    with:
      project: shop
      environment: ${{ inputs.environment }}
      version: ${{ inputs.version }}
      reason: ${{ inputs.reason }}
    secrets:
      VPS_HOST: ${{ secrets.VPS_HOST }}
      VPS_USER: ${{ secrets.VPS_USER }}
      VPS_SSH_KEY: ${{ secrets.VPS_SSH_KEY }}
      VPS_KNOWN_HOSTS: ${{ secrets.VPS_KNOWN_HOSTS }}
```

It only accepts one of the last three versions that ran well in that environment. With any other, it changes nothing and says which ones there are. To see them without going back, ask for one that does not exist, like `list`.

It does not build anything and does not run the migrations: the database never goes back. Each migration has to work with the previous version of the code too.

**Never revert the merge in `master`.** Git takes those changes as already merged, and the next version would lose them without warning. The correction comes later, as a hotfix, and a normal deployment replaces the version.

## The record

Each attempt leaves one, also if it failed. It is in **Deployments**, on the main page of the repository, and the whole data is in its `payload`:

```sh
gh api "repos/<owner>/<repository>/deployments?environment=production" --jq '.[].payload'
```

It has the environment, version, commit, content, image, tag, digest, run, result, where it failed, who launched it, what was there before and, in a rollback, the reason. `production` uses it to know what was tested: do not delete the deployments, nor the runs that made them.

## Prepare a server

Once per server, install Docker Engine and its Compose plugin, 2.24 or later. Its SSH has to accept only keys, and from any address, because the ones of GitHub change. If it has a list of users, like `AllowUsers`, add `gh-deploy`. Then, for each project and environment:

1. On your computer, create its key. Each environment has its own:

   ```sh
   ssh-keygen -t ed25519 -N "" -C "" -f shop-staging
   ```

2. On the server, authorize it. `shop` is the name of the folder in `/opt`, and the key is the content of `shop-staging.pub`:

   ```sh
   git clone --depth 1 --branch v3.1.0 https://github.com/doctagrouparg/platform-cicd.git
   sudo python3 platform-cicd/server/install.py shop staging --key "ssh-ed25519 AAAA…"
   ```

3. Leave the compose file and its `.env` in `/opt/shop/staging/`.
4. Once per server, give it a token of its own that expires and can only read the images (`read:packages`):

   ```sh
   sudo -u gh-deploy -H docker login ghcr.io --username <user>
   ```

5. Save the secrets in the GitHub environment, and delete the key from your computer.

To change a key, or to update the program, do step 2 again: the previous key stops working, and the other environments do not notice.

**What a key can do.** It is an ordinary SSH key: whoever has it opens a session as `gh-deploy`. That user operates Docker, which is the same as being the administrator of the server, so **the key of one environment reaches everything on its server**, also the other environments, the other projects and their data. Because of that:

- Production goes on a server of its own.
- The key is only in its GitHub environment, limited to its branch. Whoever can merge into that branch can get to it, so review what goes in.
- If a key may have leaked, change it, and check the server as well: whoever used it may have left another way in.

GitHub only uses it to run [`receiver.py`](server/receiver.py), which does three things: deploy an image, go back to a version that is already there, and say which ones there are.

**What it leaves on the server**, in `/opt/<project>/<environment>/`:

| File | What it has |
| --- | --- |
| `deployment.env` | The image of each service. After a restart, the server comes back with the same ones |
| `deployments.json` | The last three versions of each service that ran well |
| `logs/` | What Docker, the migrations and the services said when something failed. GitHub only gets the reason |

One deployment at a time in each environment, even if they come from different repositories. If the connection is lost, the server finishes or goes back on its own. Do not run `docker system prune --all` on it: it deletes the versions to go back to, and they have to be downloaded again.

### What the compose file needs

```yaml
services:
  api:
    # shop-api is SHOP_API_IMAGE. Without a version yet, nothing starts.
    image: ${SHOP_API_IMAGE:-not-deployed}
    restart: unless-stopped
    env_file: .env
    depends_on: [database]
    healthcheck:
      test: [CMD, wget, -q, -O, /dev/null, "http://127.0.0.1:3000/ready"]
      interval: 5s
      retries: 12

  migrate:
    image: ${SHOP_API_IMAGE:-not-deployed}
    command: node dist/migrate.js
    env_file: .env
    profiles: [migrate]

  database:
    image: postgres:18-alpine@sha256:…
    # And its volume, its health check…
```

- **Image.** The variable is the name of the repository, in capital letters and with `_`, plus `_IMAGE`. Every service that uses it changes at the same time, like an API and its workers.
- **Migrations.** The service is called `migrate`, or has that profile. It runs before the new version starts, while the previous one is still answering. If it fails, nothing changes.
- **Health check.** Required in every service, here or in the image. A version has five minutes to be healthy.
- **Interruption.** There is one container per service, so it does not answer from when the previous one stops until the new one is ready. If the new version does not get healthy, that lasts until its health check gives up, five minutes at most, plus what the previous one takes to start again.
- **What it needs.** What is in `depends_on`, like a database, is started if it was stopped, and it is never recreated. It has to keep running: something that runs once and ends does not go there.
- **Restart.** `unless-stopped`, so everything comes back with the server.

## Coming from 3.0.0

Only the version changes. To know in the logs which version wrote each line, add [`APP_VERSION`](#what-the-dockerfile-needs) to the Dockerfile.

## Coming from 2.0.0

- In `ci.yml`, only the version changes.
- In `deploy.yml` and `rollback.yml`, also add `project`. GitHub now says in each order which project and environment it is for, because the key no longer does.
- On each server, do step 2 of [how to prepare it](#prepare-a-server) again: the key becomes an ordinary one.

## Coming from 1.0.0

In `ci.yml`, change `v1.0.0` for `v3.1.0`. The inputs and the names of the checks are the same, so the rules in GitHub still work. What changes is what each branch accepts:

| Before | Now |
| --- | --- |
| `fix/…` | `bugfix/…`. The old name is rejected: rename the branch and open its pull request again |
| `develop` into `staging` | `develop` → `release/X.Y.0` → `staging` |
| `staging` into `master` | The same `release/X.Y.0`, once it was approved |
| A hotfix only goes into `master` | Also into `develop`, where it is tested, `staging` and the open release |
| The title is only checked in `develop` | Also in `release/*` |

And in a `deployable` repository:

- Add a [ruleset](#make-it-mandatory) for `release/*`, with the same checks.
- Allow merge commits in `develop` and `release/*`, besides squash: a hotfix cannot lose its history.
- Add `deploy.yml` and `rollback.yml`. Nothing is deployed when something is merged.

## Change a workflow

1. Create a `feature/…` or `bugfix/…` branch from `develop` and open a pull request.
2. `Test` lints the workflows, runs the cases in `tests/` and runs the CI on `tests/example`.
3. If the version changes, also change it in the examples of this file.
4. Open a pull request from `develop` to `master`.
5. Tag the version on `master`: `v3.1.1` for a fix, `v3.2.0` for an addition and `v4.0.0` when projects have to change something. A tag is never moved.

The logic is in `scripts/`, which runs on GitHub, and in `server/`, which runs on each server. Both are plain Python, without dependencies. A change in `server/` only arrives when `install.py` is run again.

To run the cases locally, with Docker: `for test in pr_rules plan base_images workflows secret_scan deployments; do python3 tests/$test.py || break; done`. The last one takes some minutes: it starts a whole server in containers.
