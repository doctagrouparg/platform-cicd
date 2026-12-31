"""Builds, deploys and goes back for real: a server with Dokploy, a registry and Compose, all in containers.

Runs scripts/build.py and scripts/dokploy.py exactly as they are, against the same Dokploy that a server has. It
needs Docker. Its containers start with "pcicd-test", and they are deleted at the end with their images, unless it is
run with --keep.
"""
import base64
import contextlib
import hashlib
import http.cookiejar
import itertools
import json
import os
import pathlib
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from helpers import OWNER, ROOT, Report, rejected, script

NAME, REGISTRY_NAME = "pcicd-test-server", "pcicd-test-registry"
# docker:29-dind
SERVER_IMAGE = "docker@sha256:2e5afaf0dca61bfd7da2939d4d446772b9fdcd2f9da0d18a4613d4a454dfb30c"
# registry:3.1.5
REGISTRY_IMAGE = "registry@sha256:4462e9291b968e7103f505f94c7613450e6939a5e74809470b3984353f116e8e"
# dokploy/dokploy:v0.32.1
DOKPLOY_IMAGE = "dokploy/dokploy@sha256:3e16e49fa2abc8419c4cf1892df2ee730c642b2e02cff6a85cc42b60fbfd5a44"
# postgres:16-alpine, the base of Dokploy.
POSTGRES_IMAGE = "postgres@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
BRANCH = {"develop": "develop", "staging": "staging", "production": "master"}
# What a person writes once in the service. README, "Prepare a server".
COMMAND = ("compose -f compose/compose.yaml --profile migrate run --rm migrate && docker compose -f compose/compose.yaml "
           "up -d --wait --wait-timeout 60 --remove-orphans")
SHARED = ("SHOP_API_IMAGE", "SHOP_API_MIGRATE_IMAGE", "SHOP_WEB_IMAGE", "COMPOSE_PROFILES")
EMPTY = "# A person wrote this.\nSHOP_API_IMAGE=\nSHOP_API_MIGRATE_IMAGE=\nSHOP_WEB_IMAGE=\nCOMPOSE_PROFILES=none\nOTHER=1"
# It is in the variables of every service, and they all print it. It cannot get to GitHub.
PASSWORD = "do-not-show-me"
report = Report()
execution = itertools.count(1)


def run(*command, check=True, **options):
    done = subprocess.run(command, capture_output=True, text=True, **options)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(map(str, command))}\n{done.stdout}{done.stderr}")
    return done


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait(condition, seconds=60):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        found = condition()
        if found:
            return found
        time.sleep(0.3)
    return None


class Server:
    """A server with Dokploy, seen by whoever prepares it."""

    def __init__(self, folder):
        self.folder, self.registry = folder, f"localhost:{free_port()}"
        self.url = f"http://127.0.0.1:{free_port()}"
        self.clean()
        port = self.registry.split(":")[1]
        # The registry uses the network of the server, so both reach it by the same address as this computer.
        run("docker", "run", "--detach", "--name", NAME, "--privileged", "--env=DOCKER_TLS_CERTDIR=",
            f"--publish=127.0.0.1:{self.url.split(':')[-1]}:3000", f"--publish=127.0.0.1:{port}:{port}", SERVER_IMAGE)
        (folder / "users").write_text("server:$2y$05$" + self.bcrypt())
        run("docker", "create", "--name", REGISTRY_NAME, f"--network=container:{NAME}",
            f"--env=REGISTRY_HTTP_ADDR=:{port}", "--env=REGISTRY_AUTH=htpasswd", "--env=REGISTRY_AUTH_HTPASSWD_REALM=x",
            "--env=REGISTRY_AUTH_HTPASSWD_PATH=/users", REGISTRY_IMAGE)
        run("docker", "cp", folder / "users", f"{REGISTRY_NAME}:/users")
        self.start_registry()
        if not wait(lambda: self.shell("docker info", check=False).returncode == 0):
            raise RuntimeError("Docker did not start in the test server.")

        # The credentials to publish go in a folder of the test, and not in the ones of whoever runs it.
        (folder / "docker").mkdir()
        (folder / "docker" / "config.json").write_text(json.dumps({
            "auths": {self.registry: {"auth": base64.b64encode(b"server:right").decode()}},
            "cliPluginsExtraDirs": [str(pathlib.Path.home() / ".docker" / "cli-plugins")]}))
        host = run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}").stdout.strip()
        self.docker = {"DOCKER_CONFIG": str(folder / "docker"), "DOCKER_HOST": os.environ.get("DOCKER_HOST", host),
                       "HOME": str(folder)}
        self.install()

    @staticmethod
    def bcrypt():
        """The rest of the bcrypt hash of "right". It opens nothing but this registry."""
        return "68wmJRMlrsRE4ZvQAIpnbeDPzf.XQ3XuFPbnUkpUm/q5J80qBPI.C"

    def install(self):
        """What the installer of Dokploy does, without Traefik: nobody visits these services."""
        self.shell("docker swarm init --advertise-addr 127.0.0.1 && mkdir -p /etc/dokploy /secrets"
                   " && docker network create --driver overlay --attachable dokploy-network"
                   f" && printf %s {secrets.token_hex(16)} > /secrets/postgres && printf %s {secrets.token_hex(32)} > /secrets/auth")
        # They are big. This computer keeps them, so only the first time they are downloaded.
        copies = [threading.Thread(target=self.copy, args=copy) for copy in (
            (DOKPLOY_IMAGE, "pcicd-test-dokploy"), (POSTGRES_IMAGE, "pcicd-test-postgres"))]
        for copy in copies:
            copy.start()
        for copy in copies:
            copy.join()
        self.shell("docker run --detach --name dokploy-postgres --restart always --network dokploy-network"
                   " --env POSTGRES_USER=dokploy --env POSTGRES_DB=dokploy --env POSTGRES_PASSWORD_FILE=/secrets/postgres"
                   " --volume /secrets:/secrets --volume dokploy-postgres:/var/lib/postgresql/data pcicd-test-postgres")
        self.shell("docker run --detach --name dokploy --restart always --network dokploy-network --publish 3000:3000"
                   " --volume /var/run/docker.sock:/var/run/docker.sock --volume /etc/dokploy:/etc/dokploy"
                   " --volume dokploy:/root/.docker --volume /secrets:/secrets"
                   " --env POSTGRES_PASSWORD_FILE=/secrets/postgres --env BETTER_AUTH_SECRET_FILE=/secrets/auth"
                   " pcicd-test-dokploy")
        self.wait_until_on()
        # The compose file comes from Git, as in a real one. Git reads this address from a folder.
        compose = (ROOT / "tests" / "dokploy" / "compose.yaml").read_text()
        self.shell("docker exec -i dokploy sh -c " + shlex.quote(
            "git config --system url.file:///etc/dokploy/test/.insteadOf http://git.test/"
            " && git config --system --add safe.directory '*' && git config --system user.name test"
            " && git config --system user.email test@example.com && mkdir -p /etc/dokploy/test/infra/compose"
            " && cd /etc/dokploy/test/infra && git init --quiet --initial-branch=master"
            " && cat > compose/compose.yaml && git add . && git commit --quiet -m 'a commit of the infrastructure'"),
            input=compose)

        self.jar = http.cookiejar.CookieJar()
        person = {"email": "test@example.com", "password": f"Aa1!{secrets.token_hex(12)}"}
        self.ask("auth/sign-up/email", {**person, "name": "Test", "lastName": "Test"})
        self.organization = self.ask("organization.all")[0]["id"]
        self.ask("registry.create", {"registryName": "test", "username": "server", "password": "right",
                                     "registryUrl": self.registry, "registryType": "cloud", "imagePrefix": None})
        self.project = self.ask("project.create", {"name": "shop", "description": ""})["project"]["projectId"]

    @staticmethod
    def copy(image, name):
        if run("docker", "image", "inspect", image, check=False).returncode:
            run("docker", "pull", "--quiet", image)
        run("docker", "tag", image, name)
        subprocess.run(f"docker save {name} | docker exec -i {NAME} docker load --quiet", shell=True, check=True,
                       capture_output=True)

    def prepare(self, name):
        """An environment: its service, its variables and its key. It is what the README says."""
        environment = self.ask("environment.create", {"name": name, "projectId": self.project, "description": ""}
                               )["environmentId"]
        service = self.ask("compose.create", {"name": "shop", "environmentId": environment, "appName": f"shop-{name}",
                                              "composeType": "docker-compose"})
        compose = service["composeId"]
        self.ask("compose.update", {"composeId": compose, "sourceType": "git", "customGitBranch": "master",
                                    "customGitUrl": "http://git.test/infra", "composePath": "compose/compose.yaml",
                                    "command": COMMAND, "autoDeploy": False})
        self.ask("environment.update", {"environmentId": environment, "env": EMPTY})
        self.ask("compose.saveEnvironment", {"composeId": compose, "createEnvFile": True, "env": "\n".join(
            [f"PASSWORD={PASSWORD}", *(f"{shared}=${{{{environment.{shared}}}}}" for shared in SHARED)])})
        return {"environment": environment, "compose": compose, "app": service["appName"],
                **self.new_key(environment, compose)}

    def new_key(self, environment, compose):
        made = self.ask("user.createApiKey", {
            "name": "github", "expiresIn": 7776000, "rateLimitEnabled": False,
            "metadata": {"organizationId": self.organization}, "access": {"type": "custom", "capabilities": {}, "resources": {
                "accessedProjects": [self.project], "accessedEnvironments": [environment],
                "accessedServices": [compose]}}})
        return {"key": made["key"], "key_id": made["id"]}

    def ask(self, name, body=None, key=None, **query):
        """A call to the API: with the session of whoever prepares the server, or with a key."""
        request = urllib.request.Request(
            f"{self.url}/api/{name}" + (f"?{urllib.parse.urlencode(query)}" if query else ""),
            data=None if body is None else json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "Origin": self.url, **({"x-api-key": key} if key else {})})
        handlers = [] if key else [urllib.request.HTTPCookieProcessor(self.jar)]
        try:
            with urllib.request.build_opener(*handlers).open(request, timeout=30) as answer:
                return json.loads(answer.read() or b"null")
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{name}: {error.code} {error.read().decode()}") from None

    def clean(self):
        run("docker", "rm", "--force", "--volumes", REGISTRY_NAME, NAME, check=False)
        # Docker also keeps here a copy of each image that was built.
        built = run("docker", "images", f"--filter=reference={self.registry}/{OWNER}/*",
                    "--filter=reference=pcicd-test-*", "--format={{.Repository}}:{{.Tag}}").stdout.split()
        if built:
            run("docker", "image", "rm", "--force", *built, check=False)

    def shell(self, command, check=True, **options):
        return run("docker", "exec", "-i", NAME, "sh", "-c", command, check=check, **options)

    def start_registry(self):
        run("docker", "restart", REGISTRY_NAME)
        wait(lambda: run("curl", "-sS", f"http://{self.registry}/v2/", check=False).returncode == 0)

    def is_on(self):
        return run("curl", "-fsS", "--max-time", "5", f"{self.url}/api/health", check=False).returncode == 0

    def wait_until_on(self):
        if not wait(self.is_on, 120):
            raise RuntimeError("Dokploy did not start.\n" + self.shell("docker logs --tail 30 dokploy 2>&1").stdout)

    def restart(self):
        run("docker", "restart", NAME)
        self.start_registry()
        self.wait_until_on()


class Launcher:
    """Runs the scripts of an environment with the variables that the workflows give them, and looks at its server."""

    def __init__(self, server, folder, environment):
        self.server, self.folder, self.environment = server, folder, environment
        self.ids = server.prepare(environment)

    # What there is on the server.

    def containers(self):
        """The identity of each running container: if it changes, someone touched it."""
        lines = self.server.shell(f"docker ps --filter label=com.docker.compose.project={self.ids['app']} --format "
                                  "'{{.Label \"com.docker.compose.service\"}} {{.ID}} {{.Status}}'").stdout.splitlines()
        return {line.split()[0]: (line.split()[1], "(healthy)" in line) for line in lines}

    def version(self, service="api", file="version"):
        """What the service itself answers, or None if it is not healthy."""
        if not self.containers().get(service, (None, False))[1]:
            return None
        # It may be replaced between both questions.
        return self.server.shell(f"docker exec {self.ids['app']}-{service}-1 cat /www/{file}",
                                 check=False).stdout.strip()

    def migrations(self):
        return self.server.shell(f"docker exec {self.ids['app']}-database-1 cat /data/migrations",
                                 check=False).stdout.split()

    def variables(self):
        return self.server.ask("environment.one", environmentId=self.ids["environment"])["env"]

    def value(self, name):
        return re.search(rf"^{name}=(.*)$", self.variables(), re.MULTILINE)[1]

    def write(self, text):
        self.server.ask("environment.update", {"environmentId": self.ids["environment"], "env": text})

    def deployments(self):
        return self.server.ask("deployment.allByCompose", composeId=self.ids["compose"])

    def is_deploying(self, step):
        return any(item["status"] == "running" and step in item["description"] for item in self.deployments())

    # What GitHub does.

    def env(self, repository, outputs, **changes):
        return {
            "ENVIRONMENT": self.environment, "REPO": f"{OWNER}/{repository}", "ACTOR": OWNER, "OWNER": OWNER,
            "REF": f"refs/heads/{BRANCH[self.environment]}", "EVENT": "workflow_dispatch", "MINUTE": "6",
            "REGISTRY": self.server.registry, "GITHUB_OUTPUT": str(outputs), "RUN_ID": str(next(execution)),
            "GITHUB_STEP_SUMMARY": str(self.folder / "summary.md"), "DOKPLOY_URL": self.server.url,
            "DOKPLOY_API_KEY": self.ids["key"], "DOKPLOY_ENVIRONMENT_ID": self.ids["environment"],
            "DOKPLOY_COMPOSE_ID": self.ids["compose"], **changes}

    def launch(self, name, repository, *arguments, **changes):
        outputs = self.folder / f"outputs{next(execution)}"
        outputs.touch()
        result = script(name, self.env(repository, outputs, **changes), *arguments)
        return result, dict(line.split("=", 1) for line in outputs.read_text().splitlines())

    def build(self, name, behavior="healthy", repository="shop-api", version="", **changes):
        """Publishes a version that behaves as the test needs."""
        commit, number = hashlib.sha1(name.encode()).hexdigest(), str(next(execution))
        return self.launch("build.py", repository, **{
            **self.server.docker, "VERSION": version, "COMMIT": commit, "TREE": commit[::-1], "RUN_ID": number,
            "VARIABLES": json.dumps({"NEXT_PUBLIC_VERSION": name, "NEXT_PUBLIC_BEHAVIOR": behavior, "OTHER": "x"}),
            "RUN_NUMBER": number, "CODE": str(ROOT), "WORKING_DIRECTORY": "tests/app", **changes})

    def image(self, name, *arguments, version="", **options):
        """What the previous jobs leave for the one that deploys."""
        result, outputs = self.build(name, *arguments, version=version, **options)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        commit = hashlib.sha1(name.encode()).hexdigest()
        return {"VERSION": version, "COMMIT": commit, "TREE": commit[::-1], "EXECUTION": outputs["execution"],
                "IMAGE_DIGEST": outputs["digest"]}

    def deploy(self, image, repository="shop-api", **changes):
        return self.launch("dokploy.py", repository, "deploy", **{**image, **changes})

    def rollback(self, version, reason="The orders fail", repository="shop-api", **changes):
        return self.launch("dokploy.py", repository, "rollback", VERSION=version, REASON=reason, **changes)


def text(outcome):
    return outcome[0].stdout + outcome[0].stderr


def private(launcher, outcome):
    """Nothing of the server gets to GitHub."""
    return not any(secret in text(outcome) for secret in (
        PASSWORD, launcher.ids["key"], launcher.server.url.split("//")[1], launcher.server.registry))


def good(launcher, outcome):
    return outcome[0].returncode == 0 and not outcome[0].stderr and private(launcher, outcome)


def bad(launcher, outcome, *expected):
    """In red, with a reason, and without anything that the containers said."""
    return (rejected(outcome[0], expected[0]) and all(part in outcome[0].stdout for part in expected)
            and private(launcher, outcome) and not outcome[1])


@contextlib.contextmanager
def untouched(name, launcher, *services):
    """What was running has to be exactly the same afterwards."""
    def look():
        found = launcher.containers()
        return {service: found.get(service) for service in services or found}
    before = look()
    yield
    after = look()
    report.check(name, before == after and all(before.values()), before, after)


def build_an_image(server, develop, *_):
    result, outputs = develop.build("built", version="1.5.0", RUN_NUMBER="900")
    if result.returncode:
        raise RuntimeError(text((result, outputs)))
    commit = hashlib.sha1(b"built").hexdigest()
    tag = f"{server.registry}/{OWNER}/shop-api:develop-1.5.0-{commit[:7]}-900"
    shown = run("docker", "buildx", "imagetools", "inspect", tag, "--format", "{{json .}}",
                env={**os.environ, **server.docker}).stdout
    data = json.loads(shown)
    labels = data["image"]["config"]["Labels"]
    report.check("publishes one image with its tag, and says its digest", result.returncode == 0
                 and outputs == {"digest": data["manifest"]["digest"], "execution": "900"}, *outputs.items(), shown)
    report.check("the image says where it came from", labels["org.opencontainers.image.revision"] == commit
                 and labels["org.opencontainers.image.source"] == f"https://github.com/{OWNER}/shop-api"
                 and labels["org.opencontainers.image.version"] == "1.5.0"
                 and labels["io.github.doctagrouparg.platform-cicd.environment"] == "develop"
                 and labels["io.github.doctagrouparg.platform-cicd.tree"] == commit[::-1], labels)
    report.check("the program can say which image it is", f"APP_VERSION={tag.split(':')[-1]}" in
                 data["image"]["config"]["Env"], data["image"]["config"])
    report.check("of the environment, only the NEXT_PUBLIC_ variables go in",
                 "OTHER" not in result.stdout + result.stderr + shown)

    result, outputs = develop.build("built", version="1.5.0", RUN_NUMBER="900")
    report.check("never writes a tag twice", rejected(result, "already exists") and not outputs, result.stdout)
    _, outputs = develop.build("built", version="1.5.0", RUN_NUMBER="900", RUN_ATTEMPT="2")
    report.check("a second attempt has its own tag", outputs.get("execution") == "900.2", outputs)
    result, outputs = develop.build("built", RUN_NUMBER="901", PUBLISH_ONLY="true")
    report.check("says that it was only published", "It was NOT deployed" in result.stdout, result.stdout)

    result, outputs = develop.build("broken", "does-not-compile", RUN_NUMBER="902")
    broken = f"{server.registry}/{OWNER}/shop-api:develop-{hashlib.sha1(b'broken').hexdigest()[:7]}-902"
    there = run("docker", "buildx", "imagetools", "inspect", broken, check=False, env={**os.environ, **server.docker})
    report.check("publishes nothing if it does not compile", result.returncode == 1 and not outputs
                 and "::error::" in result.stdout and there.returncode != 0, result.stdout, result.stderr[-900:])

    result, _ = develop.build("x", VARIABLES="{}")
    report.check("rejects a build without its variables", rejected(result, "needs NEXT_PUBLIC_VERSION"), result.stdout)
    result, _ = develop.build("x", VARIABLES=json.dumps({"NEXT_PUBLIC_VERSION": "x", "NEXT_PUBLIC_API": "x"}))
    report.check("warns about a variable that the Dockerfile does not use", result.returncode == 0
                 and "::warning::The Dockerfile has no ARG NEXT_PUBLIC_API" in result.stdout
                 and "::warning::NEXT_PUBLIC_BEHAVIOR is not in" in result.stdout, result.stdout)
    loose = develop.folder / "loose"
    loose.mkdir()
    (loose / "Dockerfile").write_text("FROM busybox:1.37\n")
    result, _ = develop.build("x", CODE=str(loose), WORKING_DIRECTORY=".")
    report.check("rejects a base image without its digest", rejected(result, "busybox:1.37 (line 1)"), result.stdout)
    result, _ = develop.build("x", DOCKERFILE="docker/Dockerfile")
    report.check("rejects a Dockerfile that is not there", rejected(result, "There is no docker/Dockerfile"),
                 result.stdout)


def sha(name):
    return hashlib.sha1(name.encode()).hexdigest()


def the_first_versions(server, develop, staging):
    outcome = develop.deploy(develop.image("w1", repository="shop-web"), "shop-web")
    report.check("a first version, although the other repository does not have one yet", good(develop, outcome)
                 and develop.version("web") == "w1" and "api" not in develop.containers() and not outcome[1],
                 text(outcome), develop.containers(), outcome[1])
    report.check("without migrations of its own, it does not run the ones of the other", not develop.migrations()
                 and "Migrations" not in text(outcome), develop.migrations())
    with untouched("another repository does not touch it, nor the database", develop, "web", "database"):
        image = develop.image("v1")
        outcome = develop.deploy(image)
    report.check("a first version with migrations", good(develop, outcome) and develop.version() == "v1"
                 and develop.version("worker") == "v1" and develop.migrations() == ["v1"], text(outcome),
                 develop.containers(), develop.migrations())
    outcome = develop.deploy(develop.image("v2"))
    report.check("the next one: the migrations go first, and it says what was there before", good(develop, outcome)
                 and develop.version() == "v2" and develop.version(file="migrated") == "v2"
                 and outcome[1] == {"previous": f"{sha('v1')[:7]}-{image['EXECUTION']}",
                                    "previous-digest": image["IMAGE_DIGEST"]}, text(outcome), outcome[1])
    variables = develop.variables()
    report.check("the variables stay as they have to: with the versions, without migrations, and with what a person "
                 "wrote", variables.startswith("# A person wrote this.\n") and variables.endswith("\nOTHER=1")
                 and develop.value("COMPOSE_PROFILES") == "SHOP_API,SHOP_WEB"
                 and develop.value("SHOP_API_MIGRATE_IMAGE") == "" and "is changing" not in variables
                 and variables.count("# Ran well: SHOP_API_IMAGE=") == 2, variables)
    outcome = staging.deploy(staging.image("s1", version="1.4.0"))
    report.check("another environment has its own", good(staging, outcome) and staging.version() == "s1"
                 and staging.migrations() == ["s1"] and develop.version() == "v2", text(outcome))


def versions_that_fail(server, develop, staging):
    image = develop.value("SHOP_API_IMAGE")
    for name, behavior in [("is never healthy", "unhealthy"), ("ends as soon as it starts", "crash")]:
        with untouched(f"a version that {name} does not touch the other repository", develop, "web", "database"):
            outcome = develop.deploy(develop.image(behavior, behavior))
        report.check("in red, and the previous one is running again", develop.version() == "v2"
                     and bad(develop, outcome, "did not work. The previous version is running again.")
                     and develop.value("SHOP_API_IMAGE") == image and "is changing" not in develop.variables(),
                     text(outcome), develop.version(), develop.variables())
    with untouched("if the migrations fail, nothing is started or stopped", develop):
        outcome = develop.deploy(develop.image("bad migration", "migration-fails"))
    report.check("and it says so", bad(develop, outcome, "The migrations of develop-", "What was running never stopped"),
                 text(outcome))

    later = develop.image("later")
    with untouched("none of these touches what is running", develop):
        outcome = develop.deploy({**later, "IMAGE_DIGEST": "sha256:" + "0" * 64})
        report.check("an image that is not in the registry", bad(develop, outcome, "The migrations of develop-"),
                     text(outcome))
        outcome = develop.deploy({**later, "IMAGE_DIGEST": ""})
        report.check("no image", bad(develop, outcome, "The image to deploy did not get here"), text(outcome))
        outcome = develop.deploy(develop.image("no variable", repository="shop-app"), "shop-app")
        report.check("a repository that nobody prepared", bad(
            develop, outcome, "do not have SHOP_APP_IMAGE", "Nothing was changed."), text(outcome))
        run("docker", "stop", REGISTRY_NAME)
        outcome = develop.deploy(later)
        report.check("a registry that does not answer", bad(develop, outcome, "The migrations of develop-"),
                     text(outcome))
        server.start_registry()
        file = "/etc/dokploy/test/infra/compose/compose.yaml"
        commit = "docker exec dokploy git -C /etc/dokploy/test/infra commit --quiet --all --message x"
        server.shell(f"cp {file} /secrets/compose && echo 'services: [' > {file} && {commit}")
        outcome = develop.deploy(later)
        report.check("a compose file with an error", bad(develop, outcome, "The migrations of develop-"),
                     text(outcome))
        server.shell(f"cp /secrets/compose {file} && {commit}")
        service = {"composeId": develop.ids["compose"], "createEnvFile": True}
        before = server.ask("compose.one", composeId=develop.ids["compose"])["env"]
        server.ask("compose.saveEnvironment", {**service, "env": re.sub("SHOP_API_IMAGE=.*\n", "", before)})
        outcome = develop.deploy(later)
        report.check("a service that does not use the variable of the image", bad(
            develop, outcome, "The migrations of develop-"), text(outcome))
        server.ask("compose.saveEnvironment", {**service, "env": before})
    outcome = staging.deploy(staging.image("bad web", "crash", "shop-web"), "shop-web")
    report.check("a first version that fails: there is nothing to go back to, and it says so", bad(
        staging, outcome, "There is no previous version") and staging.value("SHOP_WEB_IMAGE") == ""
        and staging.value("COMPOSE_PROFILES") == "SHOP_API", text(outcome), staging.variables())
    outcome = staging.deploy(staging.image("s2", version="1.5.0"))
    report.check("what the other one left broken does not stop this one", good(staging, outcome)
                 and staging.version() == "s2", text(outcome))
    outcome = develop.deploy(later)
    report.check("after all of this, a good version is deployed", good(develop, outcome)
                 and develop.version() == "later", text(outcome))


def when_the_current_one_does_not_work(server, develop, *_):
    database = f"docker exec {develop.ids['app']}-database-1"
    outcome = develop.deploy(develop.image("fragile", "breakable"))
    assert good(develop, outcome), text(outcome)
    server.shell(f"{database} touch /data/broken && docker restart {develop.ids['app']}-api-1")
    outcome = develop.deploy(develop.image("unhealthy", "unhealthy"))
    report.check("if neither works, it says it loud", bad(
        develop, outcome, "GOING BACK TO THE PREVIOUS VERSION DID NOT WORK, so develop may be down"), text(outcome))
    outcome = develop.deploy(develop.image("fixed"))
    report.check("the correction is deployed over a version that does not work", good(develop, outcome)
                 and develop.version() == "fixed", text(outcome))
    server.shell(f"{database} rm /data/broken")


def going_back(server, develop, staging):
    images = [develop.image(f"k{number}") for number in range(4)]
    outcomes = [develop.deploy(image) for image in images]
    report.check("four versions, one after the other", all(good(develop, outcome) for outcome in outcomes)
                 and develop.version() == "k3", *map(text, outcomes))
    outcome = develop.rollback(sha("k0")[:7])
    report.check("only the last three stay: with another one, says which ones there are", bad(
        develop, outcome, "Nothing was changed.", *(sha(f"k{number}")[:7] for number in (1, 2, 3)), "(running)")
        and sha("k0")[:7] not in text(outcome).split("there is:")[1] and develop.version() == "k3", text(outcome))
    migrations = develop.migrations()
    with untouched("going back does not touch the other repository", develop, "web", "database"):
        outcome = develop.rollback(sha("k2")[:7])
    report.check("goes back to the version that was asked for, with the same digest", good(develop, outcome)
                 and develop.version() == "k2" and outcome[1]["digest"] == images[2]["IMAGE_DIGEST"]
                 and outcome[1]["commit"] == sha("k2") and outcome[1]["tree"] == sha("k2")[::-1]
                 and outcome[1]["execution"] == images[2]["EXECUTION"] and outcome[1]["version"] == ""
                 and outcome[1]["previous-digest"] == images[3]["IMAGE_DIGEST"], text(outcome), outcome[1])
    report.check("does not run the migrations", develop.migrations() == migrations, develop.migrations())
    for name, version, reason, expected in [
        ("without a reason", sha("k3")[:7], "  ", "why: the reason stays in the record"),
        ("without a version", "", "x", "Write which version to go back to"),
        ("to the one that is running", sha("k2"), "x", "is already running"),
        ("to something that is not a version", "x'; touch /tmp/INJECTED; '", "x", "There is no version"),
    ]:
        report.check(f"does not go back {name}", bad(develop, develop.rollback(version, reason), expected)
                     and develop.version() == "k2")
    outcome = develop.rollback(sha("k3"), ACTOR="other", REF="refs/heads/staging")
    report.check("does not go back from another branch", bad(
        develop, outcome, "is only launched from the develop branch"), text(outcome))

    # Several builds of the same version, as when a release is corrected while it is being validated.
    outcome = staging.deploy(staging.image("s3", version="1.5.0"))
    assert good(staging, outcome), text(outcome)
    outcome = staging.rollback("1.5.0")
    report.check("if two have that version, asks for the tag", bad(staging, outcome, 'More than one is "1.5.0"')
                 and staging.version() == "s3", text(outcome))
    tag = re.search(r"staging-1\.5\.0-\S+(?= \(running\))", text(outcome))[0]
    outcome = staging.rollback("v1.4.0")
    report.check("goes back by the number of the version", good(staging, outcome) and staging.version() == "s1"
                 and outcome[1]["version"] == "1.4.0" and f"staging-{outcome[1]['previous']}" == tag, text(outcome),
                 outcome[1])
    outcome = staging.rollback(tag)
    report.check("and forward again, by the whole tag", good(staging, outcome) and staging.version() == "s3",
                 text(outcome))
    server.restart()
    report.check("after a restart of the server, everything comes back with the same version",
                 wait(lambda: develop.version() == "k2" and develop.version("web") == "w1"
                      and staging.version() == "s3") is True, develop.containers(), staging.containers())


def runs_that_do_not_end(server, develop, *_):
    """A person cancels, GitHub loses the machine, or Dokploy is restarted."""
    def start(image, repository="shop-api", **changes):
        outputs = develop.folder / f"outputs{next(execution)}"
        outputs.touch()
        return subprocess.Popen(
            [sys.executable, ROOT / "scripts" / "dokploy.py", "deploy"], stdout=subprocess.PIPE, text=True,
            stderr=subprocess.PIPE, env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
                                         **develop.env(repository, outputs, **{**image, **changes})})

    def end(process):
        said = process.communicate(timeout=120)
        return subprocess.CompletedProcess([], process.returncode, *said), {}

    with untouched("cancelled during the migrations: nothing is started or stopped", develop):
        process = start(develop.image("cancelled", "slow-migration"))
        assert wait(lambda: develop.is_deploying("migrations")), end(process)
        process.send_signal(signal.SIGINT)
        outcome = end(process)
        wait(lambda: not develop.is_deploying("migrations"))
    report.check("and it says so", bad(develop, outcome, "It was cancelled before the new version")
                 and "is changing" not in develop.variables(), text(outcome), develop.variables())

    process = start(develop.image("cancelled later", "slow"))
    assert wait(lambda: develop.is_deploying("version")), end(process)
    time.sleep(2)
    begun = time.monotonic()
    process.send_signal(signal.SIGINT)
    outcome = end(process)
    report.check("cancelled during the version: leaves the order to go back, in the seconds that GitHub gives",
                 bad(develop, outcome, "It was cancelled. Dokploy has the order") and time.monotonic() - begun < 5
                 and develop.value("COMPOSE_PROFILES") == "SHOP_API,SHOP_WEB", text(outcome), develop.variables())
    report.check("and Dokploy goes back", wait(lambda: develop.version() == "k2") is True, develop.containers(),
                 develop.deployments())
    wait(lambda: not develop.is_deploying(""))

    # Its note says that the others have to wait, and until when.
    process = start(develop.image("lost", "unhealthy"), MINUTE="0.4")
    assert wait(lambda: develop.is_deploying("version")), end(process)
    process.kill()
    process.communicate()
    works = re.search(r"works is (\S+)", develop.variables())[1]
    outcome = develop.deploy(develop.image("w2", repository="shop-web"), "shop-web")
    report.check("if the machine of GitHub is lost, another repository waits, and then goes on",
                 good(develop, outcome) and "Waiting for the turn: GitHub is changing SHOP_API_IMAGE" in text(outcome)
                 and "SHOP_API_IMAGE never ended" in text(outcome) and develop.version("web") == "w2"
                 and develop.value("SHOP_API_IMAGE") == works, text(outcome), develop.variables())
    outcome = develop.deploy(develop.image("found"))
    report.check("and the next version of the first one is deployed", good(develop, outcome)
                 and develop.version() == "found", text(outcome))

    process = start(develop.image("lost again", "unhealthy"))
    assert wait(lambda: develop.is_deploying("version")), end(process)
    process.kill()
    process.communicate()
    outcome = develop.deploy(develop.image("bad too", "crash"))
    report.check("if it is launched again and fails, it knows which one worked", bad(
        develop, outcome, "The previous version is running again.") and develop.version() == "found", text(outcome),
        develop.containers())

    process = start(develop.image("restarted", "slow"))
    assert wait(lambda: develop.is_deploying("version")), end(process)
    server.shell("docker restart dokploy")
    outcome = end(process)
    server.wait_until_on()
    report.check("if Dokploy is restarted in the middle, it goes back when it answers again", bad(
        develop, outcome, "was cancelled in Dokploy. The previous version is running again.")
        and develop.version() == "found", text(outcome), develop.version(), develop.deployments()[:3])


def two_at_once(server, develop, staging):
    images = {"shop-api": develop.image("together", "slow-migration"),
              "shop-web": develop.image("w3", "slow", "shop-web")}
    outcomes = {}

    def launch(name, launcher, image, repository):
        outcomes[name] = launcher.deploy(image, repository)

    threads = [threading.Thread(target=launch, args=(repository, develop, image, repository))
               for repository, image in images.items()]
    threads.append(threading.Thread(target=launch, args=(
        "staging", staging, staging.image("s4", version="1.6.0"), "shop-api")))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    waited = [name for name, outcome in outcomes.items() if "Waiting for the turn" in text(outcome)]
    report.check("two repositories at the same time: one waits for the other, and both end well",
                 good(develop, outcomes["shop-api"]) and good(develop, outcomes["shop-web"])
                 and develop.version() == "together" and develop.version("web") == "w3"
                 and len(waited) == 1 and "staging" not in waited, waited, *map(text, outcomes.values()))
    report.check("another environment does not wait for their turn", good(staging, outcomes["staging"])
                 and staging.version() == "s4", text(outcomes["staging"]))


def the_keys(server, develop, staging):
    image = develop.image("keys")
    with untouched("none of these touches what is running", develop), untouched("nor in staging", staging):
        before = develop.variables(), staging.variables()
        for name, changes, expected in [
            ("a key that does not exist", {"DOKPLOY_API_KEY": "x" * 40}, "Dokploy rejects DOKPLOY_API_KEY"),
            ("the key of another environment", {"DOKPLOY_API_KEY": staging.ids["key"]},
             "Dokploy rejects DOKPLOY_API_KEY"),
            ("everything of another environment", {
                "DOKPLOY_API_KEY": staging.ids["key"], "DOKPLOY_COMPOSE_ID": staging.ids["compose"],
                "DOKPLOY_ENVIRONMENT_ID": staging.ids["environment"]}, "DOKPLOY_ENVIRONMENT_ID is not develop"),
            ("the service of another environment", {"DOKPLOY_COMPOSE_ID": staging.ids["compose"]},
             "DOKPLOY_COMPOSE_ID is not a service of develop"),
            ("an environment that does not exist", {"DOKPLOY_ENVIRONMENT_ID": "nothing"},
             "Dokploy does not have the environment"),
        ]:
            outcome = develop.deploy(image, **changes)
            report.check(f"says that it has {name}", bad(develop, outcome, expected, "Nothing was changed."),
                         text(outcome))
        report.check("and nothing was written", before == (develop.variables(), staging.variables()))
    for name, call in {
        "read the variables of the service": ("compose.one", None, {"composeId": staging.ids["compose"]}),
        "deploy it": ("compose.deploy", {"composeId": staging.ids["compose"]}, {}),
        "change its variables": ("environment.update", {"environmentId": staging.ids["environment"], "env": "x"}, {}),
    }.items():
        try:
            answer = server.ask(call[0], call[1], key=develop.ids["key"], **call[2])
        except RuntimeError as error:
            answer = error
        report.check(f"with the key of develop, nobody can {name} in staging", isinstance(answer, RuntimeError), answer)
    old = dict(develop.ids)
    develop.ids.update(server.new_key(develop.ids["environment"], develop.ids["compose"]))
    outcome = develop.deploy(image)
    report.check("a new key deploys", good(develop, outcome) and develop.version() == "keys", text(outcome))
    server.ask("user.deleteApiKey", {"apiKeyId": old["key_id"]})
    outcome = develop.deploy(image, DOKPLOY_API_KEY=old["key"])
    report.check("the old one, once it is deleted, does not", bad(develop, outcome, "Dokploy rejects DOKPLOY_API_KEY"),
                 text(outcome))


CASES = [build_an_image, the_first_versions, versions_that_fail, when_the_current_one_does_not_work, going_back,
         runs_that_do_not_end, two_at_once, the_keys]


def main():
    with tempfile.TemporaryDirectory(prefix="pcicd-test-") as temporary:
        folder = pathlib.Path(temporary).resolve()
        server = None
        try:
            server = Server(folder)
            launchers = [Launcher(server, folder, name) for name in ("develop", "staging")]
            for case in CASES:
                print(f"-- {case.__name__.replace('_', ' ')}", flush=True)
                case(server, *launchers)
        finally:
            if server and "--keep" not in sys.argv:
                server.clean()
    report.finish()


if __name__ == "__main__":
    main()
