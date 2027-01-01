# platform-cicd

GitHub Actions workflows shared by every project. They are fixed here once, and each repository uses them by version.

> This repository is public. It holds no keys, IP addresses, domains or client names: each project passes them as secrets or inputs.

| Workflow | What it does | Who starts it |
| --- | --- | --- |
| [`ci.yml`](#check-each-pull-request) | Checks each pull request | GitHub, on its own |
| [`deploy.yml`](#deploy) | Checks, builds, publishes and deploys an environment | A person |
| [`rollback.yml`](#go-back) | Goes back to a version that already ran there | A person |
| [`deploy-worker.yml`](#deploy-a-cloudflare-worker) | The same as `deploy.yml`, for a program of Cloudflare Workers | A person |
| [`rollback-worker.yml`](#go-back-to-a-version-of-a-worker) | Goes back to a version of that program that already ran there | A person |
| [`publish.yml`](#publish-a-library) | Checks a version of a library and leaves it on npm, waiting for a person | Its tag |

A `deployable` repository has the first three files, and the two of Workers if it has a program there. A `library` has `ci.yml` and, if it goes to npm, `publish.yml`. A `prototype` only has `ci.yml`. Coming from [3.1.0](#coming-from-310) or from [an older one](#coming-from-an-older-one)? See what changes. From 4.0.0 or later, only the version.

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
    uses: doctagrouparg/platform-cicd/.github/workflows/ci.yml@v4.3.0
    with:
      repo-type: deployable
```

`edited` is required: without it, someone could open the pull request against `develop`, change its base to `master` and keep the green checks.

| Input | Values | Default |
| --- | --- | --- |
| `repo-type` | `deployable`, `library` or `prototype` | `deployable` |
| `working-directory` | Folder that contains `package.json` | `.` |
| `build` | Also run `pnpm run build` | `true` |
| `node-versions` | Only for [a library](#test-a-library): the versions of Node.js to test it in | — |
| `package-files` | Only with `node-versions`: the files that its package can have | — |

| Check | What it does |
| --- | --- |
| PR rules | Each long-lived branch only accepts the right source, the title starts with `feat`, `fix`, `refactor`, `test`, `docs` or `chore`, and a hotfix brings nothing else |
| Quality | Installs without running dependency scripts, then runs `lint`, `typecheck`, `test` and `build` |
| Secrets | Scans the code and its full history for keys |
| Dependencies | Fails on high or critical vulnerabilities |

The project needs:

- `pnpm-lock.yaml` committed.
- In `package.json`: `packageManager` with the exact pnpm version, `engines.node`, and the `lint`, `typecheck`, `test` and `build` scripts. If one is missing, the check fails.

### Test a library

Whoever uses a library chooses the version of Node.js, and gets what is in the package, not what is in the repository. With these two inputs, `ci.yml` checks both things before anything is published:

```yaml
    with:
      repo-type: library
      node-versions: '["24", "26"]'
      package-files: |
        dist/**/*.js
        dist/**/*.d.ts
```

- **`node-versions`** is a list in JSON, always with quotes: without them, `24.10` would be `24.1`. Each version has a check of its own, like `ci / node (24)`, which runs `test` and `build`. `ci / Quality` does the rest, and is red if one of them is: **the rules of the branches do not change**.
- **`package-files`** has one line for each file, or group of files, that the package can have. `*` is any name and `**` any folder. Without it, the package is not checked.

In each version, it packs the library with `pnpm pack` and fails, saying which file or module it is, when:

- The package has a file that is not in the list, like a test or a `.env`. What starts with a dot is only allowed if it is written whole. `package.json`, the README and the license are always allowed, because npm always adds them.
- A line of the list has no file, or one that `package.json` names is missing: in `exports`, `main`, `module`, `types`, `typings` or `bin`.
- It cannot be installed in an empty project, without running scripts of any dependency, or one of its modules does not load there with `import` and with `require`. For a library that only has ES modules, write `default` in `exports`, and not `import`.

With `devEngines.runtime` in `package.json`, pnpm runs every script with that version of Node.js. Here it is ignored, so that each version is really tried. But a script that chooses its own version, like `pnpm dlx node@runtime:24`, still uses that one.

It publishes nothing: [`publish.yml`](#publish-a-library) does.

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

Do not add `ci / node (…)`, the ones of [a library](#test-a-library): their names change with the versions, and `ci / Quality` already answers for them.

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
    uses: doctagrouparg/platform-cicd/.github/workflows/deploy.yml@v4.3.0
    with:
      environment: ${{ inputs.environment }}
      version: ${{ inputs.version }}
    # One by one, although they are in the environment: a secret that is not here arrives empty.
    secrets:
      DOKPLOY_URL: ${{ secrets.DOKPLOY_URL }}
      DOKPLOY_API_KEY: ${{ secrets.DOKPLOY_API_KEY }}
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
5. Tells [Dokploy](https://docs.dokploy.com), through its API, to run the migrations with the new image. The version that is running does not stop. If they fail, nothing else is done.
6. Tells it to replace the containers of this repository, and waits until they are healthy. If they are not, it asks for the previous version again and the run ends in red. Dokploy does not do that on its own.
7. Leaves the [record](#the-record), also if it failed.

| Input | Values | Default |
| --- | --- | --- |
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
| `DOKPLOY_URL` | Secret | The address of Dokploy, like `https://dokploy.example.com` |
| `DOKPLOY_API_KEY` | Secret | The key of its API for this environment |
| `DOKPLOY_ENVIRONMENT_ID` | Variable | The environment in Dokploy. It is in the address of its page: `…/environment/<this>` |
| `DOKPLOY_COMPOSE_ID` | Variable | The service in Dokploy. It is in the address of its page: `…/compose/<this>` |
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
    uses: doctagrouparg/platform-cicd/.github/workflows/rollback.yml@v4.3.0
    with:
      environment: ${{ inputs.environment }}
      version: ${{ inputs.version }}
      reason: ${{ inputs.reason }}
    secrets:
      DOKPLOY_URL: ${{ secrets.DOKPLOY_URL }}
      DOKPLOY_API_KEY: ${{ secrets.DOKPLOY_API_KEY }}
```

It only accepts one of the last three versions that ran well in that environment. With any other, it changes nothing and says which ones there are. To see them without going back, ask for one that does not exist, like `list`.

If GitHub does not work, a person does the same in Dokploy. In the variables of the environment there is a comment for each of those versions: copy its image into the variable, save, and press *Deploy* in the service.

It does not build anything and does not run the migrations: the database never goes back. Each migration has to work with the previous version of the code too.

**Never revert the merge in `master`.** Git takes those changes as already merged, and the next version would lose them without warning. The correction comes later, as a hotfix, and a normal deployment replaces the version.

## Deploy a Cloudflare Worker

For a program that runs in [Cloudflare Workers](https://developers.cloudflare.com/workers/), and not on a server. A repository can have both things. Create `.github/workflows/deploy-worker.yml`:

```yaml
name: Deploy the Worker
run-name: Deploy the Worker to ${{ inputs.environment }} ${{ inputs.version }}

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
  # To leave the record, and to know what was deployed before.
  deployments: write
  actions: read

# The same group as in deploy.yml: they wait for each other.
concurrency:
  group: deploy-${{ inputs.environment }}
  queue: max

jobs:
  deploy:
    uses: doctagrouparg/platform-cicd/.github/workflows/deploy-worker.yml@v4.3.0
    with:
      environment: ${{ inputs.environment }}
      version: ${{ inputs.version }}
      working-directory: worker
    secrets:
      CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}
      CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}
```

To deploy it in the same launch as the image, put that job in `deploy.yml` instead, with `needs`. Use the same version of this repository in both.

It is launched like [the other one](#deploy), from the same branches, and `production` also needs a content that was deployed well in `staging`. Then:

1. It runs the checks of a pull request, and builds the program without any key. If it does not build, Cloudflare does not even know.
2. If nothing changed in its folder since the version that is running, it leaves that one. So deploying the rest of the repository does not touch it.
3. Wrangler deploys it, in the version of the lockfile of the project. All the visits go to the new version at once.
4. If Wrangler fails when the new version is already there, for example with a route, the previous one is put again, and the run ends in red.
5. It leaves [the record](#the-record).

It was tested with Wrangler 4.177.0 against an imitation of Cloudflare. Nobody tried it against the real one yet: start with `develop`.

| Input | Values | Default |
| --- | --- | --- |
| `environment`, `version`, `build` | The same as in [`deploy.yml`](#deploy) | |
| `working-directory` | Folder with `package.json` and the configuration of Wrangler. **All the program is inside**: what changes out of it does not count | `.` |

### Configure its environments

In the same [GitHub environments](#configure-each-environment), two secrets:

| Name | What it is |
| --- | --- |
| `CLOUDFLARE_ACCOUNT_ID` | The id of the account. `wrangler whoami` says it |
| `CLOUDFLARE_API_TOKEN` | A token of that environment. See below |

**The token** only has to be *Editor* of that Worker. In one of the older type it is *Workers Scripts: Edit*, which reaches every Worker of the account.

With that it cannot create the Worker. The first time, a person does it from a computer, for example by giving it its first secret: `pnpm exec wrangler secret put <NAME> --env develop`.

**Its domain: all of them in the configuration of Wrangler, or none.** With one there, each deployment leaves the Worker only with those. The ones that somebody added in the panel stop working, with their DNS record, and the log does not say so. In that case the token also needs *Workers Routes: Write* in the zone. In a public repository, or if the domains change without a deployment, a person adds them in the panel: **Settings → Domains & Routes**. Without any in the configuration, no deployment touches them.

What the program needs to know and cannot be in the code, like its own domain, is a secret of the Worker. With `"secrets": { "required": ["<NAME>"] }` in its configuration, it is not deployed if one is missing.

The project needs `wrangler` in its `devDependencies`, and in its configuration an `env` for each environment. Without it, nothing is deployed: the program would go out with what it has for each machine.

**What can use the token.** Wrangler, and the `build.command` of its configuration if it has one. Nothing else of the project runs in that job, and the dependencies are installed without running their scripts.

### Go back to a version of a Worker

Create `.github/workflows/rollback-worker.yml`:

```yaml
name: Rollback the Worker
run-name: Go back to ${{ inputs.version }} of the Worker in ${{ inputs.environment }}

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
      old-secrets:
        description: Go back also if a secret changed since then. That version has the old one
        type: boolean
        default: false

permissions:
  contents: read
  # To leave the record, and to know which Worker it is.
  deployments: write
  actions: read

# The same group as in deploy.yml: they wait for each other.
concurrency:
  group: deploy-${{ inputs.environment }}
  queue: max

jobs:
  rollback:
    uses: doctagrouparg/platform-cicd/.github/workflows/rollback-worker.yml@v4.3.0
    with:
      environment: ${{ inputs.environment }}
      version: ${{ inputs.version }}
      reason: ${{ inputs.reason }}
      working-directory: worker
      old-secrets: ${{ inputs.old-secrets }}
    secrets:
      CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}
      CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}
```

It accepts one of the last three versions that ran there, and with any other it says which ones there are, like [the other one](#go-back). It does not build nor install anything, so it also works when the code of the branch is broken. The page of the run says how long it took.

**The secrets go back too.** In Cloudflare, each version has its secrets inside. If one changed since then, it changes nothing and says which one it is:

- If going back with the old one is fine, launch it again with `old-secrets`.
- If it was changed because somebody else may have it, do not: that key would work again. Deploy the correction.

That is why this does not use `wrangler rollback`: without a person in front of it, it answers on its own that yes.

While a previous version is running, Cloudflare rejects `wrangler secret put` and `wrangler secret delete`. Deploy first, or change the secret in its panel.

If GitHub does not work, a person does the same in the panel of Cloudflare: in the Worker, **Deployments**.

## Publish a library

Create `.github/workflows/publish.yml`:

```yaml
name: Publish

on:
  push:
    tags: ["v*"]
  # By hand, it does everything but upload it.
  workflow_dispatch:

permissions:
  contents: read
  # So that npm knows which workflow this is. It replaces the token.
  id-token: write

jobs:
  publish:
    uses: doctagrouparg/platform-cicd/.github/workflows/publish.yml@v4.3.0
    with:
      node-versions: '["24", "26"]'
      package-files: |
        dist/**/*.js
        dist/**/*.d.ts
      dry-run: ${{ github.event_name != 'push' }}
```

`node-versions` and `package-files` are the same as in [`ci.yml`](#test-a-library).

To publish a version: change `version` in `package.json`, take it to `master`, and put the tag `vX.Y.Z` there. What it does, in order. If something fails, the next steps do not run, and nothing is uploaded:

1. Checks that the tag is on `master` and says the same version as `package.json`, and that npm does not have that version yet.
2. Runs the same checks as a pull request, on that exact code, in each version of Node.js.
3. Builds the package, runs `prepublishOnly` if the project has it, and [checks it](#test-a-library) again: this one is the one that is published.
4. Leaves it on npm, **waiting**. Nobody can install it yet.

Then a person approves it, with their second factor: in npm, in **Staged Packages**, or with the command that the page of the run says. They can also reject it.

**To try it without publishing**, launch it by hand: **Actions → Publish → Run workflow**. It works from any branch, and the page of the run lists the files that the package would have. What would stop the real one, like a version that is already on npm, is only a warning.

| Input | Values | Default |
| --- | --- | --- |
| `node-versions` | The versions of Node.js to test it in | Required |
| `package-files` | The files that its package can have | Required |
| `working-directory` | Folder that contains `package.json` | `.` |
| `build` | Also run `pnpm run build` | `true` |
| `dry-run` | Do everything but upload it | `false` |

### Before the first time

There is no token of npm, in GitHub or anywhere else: npm trusts one workflow of one repository. It only does it for a package that already exists, so:

1. A person publishes the first version from a computer. Never an empty one, to keep the name.
2. In npm, in the settings of the package, **Trusted publisher → GitHub Actions**: the owner, the repository, and `publish.yml`. It is the file of **the project**, not the one of this repository. Do not allow `npm publish` nor `npm dist-tag`: leaving a version waiting is always allowed.
3. In the same page, in **Publishing access**, require the second factor and do not allow tokens.
4. Launch it by hand. If npm does not trust it yet, the step *Leave it waiting on npm* says `requires you to be logged in`.

The package has to be public. If the repository is too, `package.json` needs its `repository`, and npm shows from which commit each version came. A private repository does not get that certificate.

**If a version has a mistake**, publish the next one. Neither the tag nor the version are used again, not even if the person rejected it.

**What can publish.** Only the last job, which runs nothing of the project: it gets the package already made. So a dependency that somebody changed cannot use that permission.

## The record

Each attempt leaves one, also if it failed. It is in **Deployments**, on the main page of the repository, and the whole data is in its `payload`:

```sh
gh api "repos/<owner>/<repository>/deployments?environment=production" --jq '.[].payload'
```

It has the environment, version, commit, content, image, tag, digest, run, result, where it failed, who launched it, what was there before and, in a rollback, the reason. The one of a Worker also has its `folder`, its name, and the `id` of its version in Cloudflare. `production` uses it to know what was tested: do not delete the deployments, nor the runs that made them.

## Prepare a server

Each server has a [Dokploy](https://docs.dokploy.com/docs/core/installation) of its own, for all its projects. Nobody enters by SSH to deploy, so port 22 can be closed to the Internet. It was tested with the version 0.32.1.

Once per server:

1. Install Dokploy, in a fixed version. Its panel has a domain with HTTPS, a second factor for everyone, and only opens from the addresses of the team: whoever gets in administers the server.
2. The addresses of GitHub change, so leave open to any of them these four paths, and nothing else: `/api/environment.one`, `/api/environment.update`, `/api/compose.deploy` and `/api/deployment.allByCompose`.
3. In **Registry**, add `ghcr.io` with a token of that server, that expires and can only read the images (`read:packages`).

Then, for each environment of a project:

1. In the project, create an environment that is called like the one of GitHub: `develop`, `staging` or `production`.
2. In the variables of the **environment**, write the ones below. `SHOP_API` is the name of the repository, in capital letters and with `_`. Only a repository with migrations has the second one. GitHub is the one that changes them from here on:

   ```sh
   SHOP_API_IMAGE=
   SHOP_API_MIGRATE_IMAGE=
   SHOP_WEB_IMAGE=
   COMPOSE_PROFILES=none
   ```

3. Create a **Docker Compose** service that reads its file from Git, without *Autodeploy*. In its variables go the secrets, and also each one of the previous ones, like this:

   ```sh
   SHOP_API_IMAGE=${{environment.SHOP_API_IMAGE}}
   ```

4. In **Advanced → Command**, write this one, with the path of the file. Dokploy adds `docker` at the beginning. Without migrations, it starts at the second `compose`:

   ```sh
   compose -f compose/compose.yaml --profile migrate run --rm migrate && docker compose -f compose/compose.yaml up -d --wait --wait-timeout 300 --remove-orphans
   ```

5. Create an API key of type *Custom*, that only reaches that project, that environment and that service. With an expiration date, without other permissions and **without a limit of requests**: the one that it has by default is not enough for one deployment.
6. Save the two secrets and the two variables in the [GitHub environment](#configure-each-environment).

To change a key, create another one, save it in GitHub and delete the previous one in Dokploy.

**What a key can do.** It changes the variables of its environment and deploys it. It does not administer the server, and it does not reach the other environments nor the other projects. But whoever has it can run any image there, and from it read the secrets of that environment. So:

- Production goes on a server of its own.
- The key is only in its GitHub environment, limited to its branch. Whoever can merge into that branch can get to it, so review what goes in.
- If a key may have leaked, delete it in Dokploy, and change the secrets of that environment.

**What it leaves in Dokploy.** In the variables of the environment, above each image, a comment for each of the last three versions that ran well. While it deploys, there is also one that says so, and until when: do not save those variables meanwhile. What the migrations and the services said is in the deployments of the service. GitHub only gets the reason.

**One at a time.** If two repositories deploy to the same environment, the second one waits for the first, up to 30 minutes. Dokploy also does one at a time, of all the projects of its server.

**If it is interrupted.** If a person cancels the run, it leaves the order to go back. If GitHub loses its machine in the middle, nobody goes back: launch it again, and it knows which version worked.

### What the compose file needs

```yaml
# If one is missing in the service, it fails here. Otherwise the image would not change, and nobody would notice.
x-needs: "${COMPOSE_PROFILES?} ${SHOP_API_IMAGE?} ${SHOP_API_MIGRATE_IMAGE?}"

services:
  api:
    image: ${SHOP_API_IMAGE:-not-deployed}
    profiles: [SHOP_API]
    restart: unless-stopped
    environment:
      DATABASE_URL: ${DATABASE_URL:?}
    depends_on: [database]
    healthcheck:
      test: [CMD, wget, -q, -O, /dev/null, "http://127.0.0.1:3000/ready"]
      interval: 5s
      retries: 12

  migrate:
    # Without anything to migrate, it uses an image that is already there, and it does nothing.
    image: ${SHOP_API_MIGRATE_IMAGE:-postgres:18-alpine@sha256:…}
    entrypoint: [sh, -c, "${SHOP_API_MIGRATE_IMAGE:+exec timeout 600 node dist/migrate.js}"]
    profiles: [migrate]
    environment:
      DATABASE_URL: ${DATABASE_OWNER_URL:?}
    depends_on:
      database:
        condition: service_healthy

  database:
    image: postgres:18-alpine@sha256:…
    # And its volume, its health check…
```

- **Image.** Every service that uses the same one changes at the same time, like an API and its workers.
- **Profile.** Each service of a repository has the profile with its name, `SHOP_API`. So a deployment only replaces the ones of its repository, and a version of another one that does not work does not stop it. What nobody deploys, like a database, has no profile.
- **Between repositories**, a service cannot be in the `depends_on` of another: when one is deployed, the other one is not in the file.
- **Migrations.** The service is called `migrate`. It runs before the new version, while the previous one is still answering, and never when going back. With its own `timeout`: if it does not end, no project of that server can deploy.
- **Health check.** In every service, here or in the image. Without one, being started is enough to be healthy. A version has five minutes.
- **Interruption.** There is one container per service, so it does not answer from when the previous one stops until the new one is ready. If the new version does not get healthy, that lasts until its health check gives up, five minutes at most, plus what the previous one takes to start again.
- **Its changes.** Dokploy reads this file in each deployment. If the part of the database changed, its container is replaced then.
- **Restart.** `unless-stopped`, so everything comes back with the server.

## Coming from 3.1.0

The deployments no longer enter by SSH: each server needs Dokploy. `ci.yml` only changes its version.

1. [Prepare the server](#prepare-a-server) and [the compose file](#what-the-compose-file-needs).
2. In each GitHub environment, add the two secrets and the two variables of Dokploy.
3. In `deploy.yml` and `rollback.yml`, change the version, delete `project`, and pass `DOKPLOY_URL` and `DOKPLOY_API_KEY` instead of the four `VPS_…`.
4. When every repository of the server deploys like this, delete the `VPS_…` secrets, close SSH to the Internet, and delete the user `gh-deploy` and its keys.

The list of versions to go back to starts empty. The first deployment to each environment has no previous one.

## Coming from an older one

From 2.0.0 or 3.0.0, the same as from 3.1.0. To know in the logs which version wrote each line, add also [`APP_VERSION`](#what-the-dockerfile-needs) to the Dockerfile.

From 1.0.0, change also the version in `ci.yml`. The inputs and the names of the checks are the same, so the rules in GitHub still work. What changes is what each branch accepts:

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
2. `Test` lints the workflows, runs the cases in `tests/`, runs the CI on `tests/example` and on `tests/library`, deploys `tests/worker` to an imitation of Cloudflare, and tries to publish the second one, without uploading it.
3. If the version changes, also change it in the examples of this file.
4. Open a pull request from `develop` to `master`.
5. Tag the version on `master`: `v4.3.1` for a fix, `v4.4.0` for an addition and `v5.0.0` when projects have to change something. A tag is never moved.

The logic is in `scripts/`, which runs on GitHub. It is plain Python, without dependencies. Nothing of this repository is installed on a server.

To run the cases locally, with Docker and Node.js 24 or later: `pnpm install --ignore-scripts` in `tests/worker`, and then `for test in pr_rules plan base_images workflows package publish workers secret_scan dokploy_api deployments; do python3 tests/$test.py || break; done`. The last one takes some minutes: it starts a server with Dokploy in containers. When a new version of Dokploy comes out, change it there and run it before updating any server.
