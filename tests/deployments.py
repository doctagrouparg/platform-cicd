"""Builds, deploys and goes back for real: an Ubuntu server, its SSH, a registry and Compose, all in containers.

Runs scripts/build.py, scripts/server.py, server/install.py and server/receiver.py exactly as they are. It needs
Docker. Its containers start with "pcicd-test", and they are deleted at the end with their images, unless it is run
with --keep.
"""
import base64
import contextlib
import hashlib
import itertools
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

from helpers import OWNER, ROOT, Report, rejected, script

NAME, REGISTRY_NAME = "pcicd-test-server", "pcicd-test-registry"
# registry:3.1.5
REGISTRY_IMAGE = "registry@sha256:4462e9291b968e7103f505f94c7613450e6939a5e74809470b3984353f116e8e"
BRANCH = {"develop": "develop", "staging": "staging", "production": "master"}
# It is in the .env of every service, and they all print it. It cannot get to GitHub.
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
        probe.bind(("localhost", 0))
        return probe.getsockname()[1]


def wait(condition, seconds=60):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        found = condition()
        if found:
            return found
        time.sleep(0.5)
    return None


class Server:
    """The server of two projects, seen by whoever prepares it."""

    def __init__(self, folder):
        self.folder, self.port, self.registry = folder, free_port(), f"localhost:{free_port()}"
        self.clean()
        run("docker", "build", "--quiet", "--tag", NAME, ROOT / "tests" / "server")
        port = self.registry.split(":")[1]
        # The registry uses the network of the server, so both reach it by the same address as this computer.
        run("docker", "run", "--detach", "--name", NAME, "--privileged", "--cgroupns=private", "--tmpfs=/run",
            "--tmpfs=/run/lock", "--tmpfs=/tmp", f"--publish=127.0.0.1:{self.port}:22",
            f"--publish=127.0.0.1:{port}:{port}", NAME)
        users = run("docker", "run", "--rm", NAME, "htpasswd", "-Bbn", "server", "right").stdout
        (folder / "users").write_text(users)
        run("docker", "create", "--name", REGISTRY_NAME, f"--network=container:{NAME}",
            f"--env=REGISTRY_HTTP_ADDR=:{port}", "--env=REGISTRY_AUTH=htpasswd", "--env=REGISTRY_AUTH_HTPASSWD_REALM=x",
            "--env=REGISTRY_AUTH_HTPASSWD_PATH=/users", REGISTRY_IMAGE)
        run("docker", "cp", folder / "users", f"{REGISTRY_NAME}:/users")
        self.start_registry()
        self.wait_until_on()

        # The credentials to publish go in a folder of the test, and not in the ones of whoever runs it.
        (folder / "docker").mkdir()
        (folder / "docker" / "config.json").write_text(json.dumps({
            "auths": {self.registry: {"auth": base64.b64encode(b"server:right").decode()}},
            "cliPluginsExtraDirs": [str(pathlib.Path.home() / ".docker" / "cli-plugins")]}))
        host = run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}").stdout.strip()
        self.docker = {"DOCKER_CONFIG": str(folder / "docker"), "DOCKER_HOST": os.environ.get("DOCKER_HOST", host),
                       "HOME": str(folder)}

    def clean(self):
        run("docker", "rm", "--force", "--volumes", REGISTRY_NAME, NAME, check=False)
        # Docker also keeps here a copy of each image that was built.
        built = run("docker", "images", f"--filter=reference={self.registry}/{OWNER}/*",
                    "--format={{.Repository}}:{{.Tag}}").stdout.split()
        run("docker", "image", "rm", "--force", NAME, *built, check=False)

    def shell(self, command, check=True, **options):
        return run("docker", "exec", "-i", NAME, "sh", "-c", command, check=check, **options)

    def start_registry(self):
        run("docker", "restart", REGISTRY_NAME)
        wait(lambda: run("curl", "-sS", f"http://{self.registry}/v2/", check=False).returncode == 0)

    def wait_until_on(self):
        ready = "systemctl is-active docker ssh && systemctl is-system-running | grep -E 'running|degraded'"
        if not wait(lambda: self.shell(ready, check=False).returncode == 0, 120):
            raise RuntimeError("The test server did not start.")

    def restart(self, abruptly=False):
        run("docker", "kill" if abruptly else "stop", NAME)
        run("docker", "start", NAME)
        self.start_registry()
        self.wait_until_on()

    def prepare(self, project, environment, key):
        """What the README says: install.py, the compose file, its configuration and the credential."""
        run("docker", "cp", ROOT / "server", f"{NAME}:/srv/server")
        done = self.install(project, environment, key)
        folder = f"/opt/{project}/{environment}"
        compose = (ROOT / "tests" / "server" / "project" / "docker-compose.yml").read_text()
        self.shell(f"cat > {folder}/docker-compose.yml", input=compose)
        self.shell(f"cat > {folder}/.env && chgrp gh-deploy {folder}/.env && chmod 640 {folder}/.env",
                   input=f"APP_ENV={environment}\nPASSWORD={PASSWORD}\n")
        self.log_in("right")
        # The line for VPS_KNOWN_HOSTS, once the address is in it.
        self.identity = done.stdout.splitlines()[-1].replace("<address>", f"[localhost]:{self.port}")
        return done

    def install(self, project, environment, key, check=True):
        return self.shell("python3 /srv/server/install.py {} {} --registry {}/{} --key '{}'".format(
            project, environment, self.registry, OWNER, key), check=check)

    def log_in(self, password):
        login = {"auths": {self.registry: {"auth": base64.b64encode(f"server:{password}".encode()).decode()}}}
        self.shell("mkdir -p ~gh-deploy/.docker && cat > ~gh-deploy/.docker/config.json"
                   " && chown -R gh-deploy: ~gh-deploy/.docker", input=json.dumps(login))

    # What there is on the server.

    def containers(self, project="shop-develop"):
        """The identity of each running container: if it changes, someone touched it."""
        lines = self.shell(f"docker ps --filter label=com.docker.compose.project={project} --format "
                           "'{{.Label \"com.docker.compose.service\"}} {{.ID}} {{.Status}}'").stdout.splitlines()
        return {line.split()[0]: (line.split()[1], "(healthy)" in line) for line in lines}

    def version(self, service="api", project="shop-develop", file="version"):
        """What the service itself answers, or None if it is not healthy."""
        if not self.containers(project).get(service, (None, False))[1]:
            return None
        return self.shell(f"docker exec {project}-{service}-1 cat /www/{file}").stdout.strip()

    def read(self, file, environment="develop"):
        return self.shell(f"cat /opt/shop/{environment}/{file}", check=False).stdout

    def migrations(self, environment="develop"):
        return self.shell(f"docker exec shop-{environment}-database-1 cat /data/migrations", check=False).stdout.split()

    def images(self, repository="shop-api"):
        return set(re.findall(r"sha256:[0-9a-f]{64}", self.shell(
            f"docker images --digests --format '{{{{.Digest}}}}' {self.registry}/{OWNER}/{repository}").stdout))

    def changing(self, environment="develop"):
        return json.loads(self.read("deployments.json", environment) or '{"changing": null}')["changing"]


class Launcher:
    """Runs the scripts of an environment with the variables that the workflows give them."""

    def __init__(self, server, folder, environment):
        self.server, self.folder, self.environment = server, folder, environment
        self.new_key()

    def new_key(self):
        self.key = self.folder / f"key{next(execution)}"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", self.key)
        self.public = self.key.with_name(f"{self.key.name}.pub").read_text().strip()

    def launch(self, name, repository, *arguments, **env):
        outputs = self.folder / f"outputs{next(execution)}"
        outputs.touch()
        result = script(name, {
            "ENVIRONMENT": self.environment, "REPO": f"{OWNER}/{repository}", "EVENT": "workflow_dispatch",
            "REF": f"refs/heads/{BRANCH[self.environment]}", "ACTOR": OWNER, "OWNER": OWNER, "RETRY_SECONDS": "0.5",
            "REGISTRY": self.server.registry, "GITHUB_OUTPUT": str(outputs),
            "GITHUB_STEP_SUMMARY": str(self.folder / "summary.md"), **env,
        }, *arguments)
        return result, dict(line.split("=", 1) for line in outputs.read_text().splitlines())

    def build(self, name, behavior="healthy", repository="shop-api", version="", **changes):
        """Publishes a version that behaves as the test needs."""
        commit, number = hashlib.sha1(name.encode()).hexdigest(), str(next(execution))
        return self.launch("build.py", repository, **{
            **self.server.docker, "VERSION": version, "COMMIT": commit, "TREE": commit[::-1], "RUN_ID": number,
            "VARIABLES": json.dumps({"NEXT_PUBLIC_VERSION": name, "NEXT_PUBLIC_BEHAVIOR": behavior, "OTHER": "x"}),
            "RUN_NUMBER": number, "CODE": str(ROOT), "WORKING_DIRECTORY": "tests/server/app", **changes})

    def image(self, *arguments, **options):
        result, outputs = self.build(*arguments, **options)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        return outputs["digest"]

    def kept(self, repository="shop-api"):
        """The digests of the versions that ran well."""
        history = json.loads(self.server.read("deployments.json", self.environment))
        return {version["image"].split("@")[1] for version in history["versions"][repository]}

    def connection(self):
        return {"VPS_HOST": "localhost", "VPS_PORT": str(self.server.port), "VPS_USER": "gh-deploy",
                "VPS_SSH_KEY": self.key.read_text(), "VPS_KNOWN_HOSTS": self.server.identity}

    def deploy(self, digest, repository="shop-api", **changes):
        return self.launch("server.py", repository, "deploy",
                           **{**self.connection(), "IMAGE_DIGEST": digest, **changes})

    def rollback(self, version, reason="The orders fail", repository="shop-api", **changes):
        return self.launch("server.py", repository, "rollback",
                           **{**self.connection(), "VERSION": version, "REASON": reason, **changes})

    def raw(self, *arguments, options=()):
        """Someone who has the key, and uses it by hand."""
        return subprocess.run(
            ["ssh", "-F", "/dev/null", "-i", self.key, "-p", str(self.server.port), "-o", "BatchMode=yes",
             "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
             "-o", "LogLevel=ERROR", *options, "gh-deploy@localhost", "--", *arguments],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


def text(outcome):
    return outcome[0].stdout + outcome[0].stderr


def good(outcome):
    return outcome[0].returncode == 0 and not outcome[0].stderr and PASSWORD not in text(outcome)


def bad(outcome, *expected):
    """In red, with a reason, and without anything that the containers said."""
    return (rejected(outcome[0], expected[0]) and all(part in outcome[0].stdout for part in expected)
            and PASSWORD not in text(outcome))


@contextlib.contextmanager
def untouched(name, server, *projects):
    """What was running has to be exactly the same afterwards."""
    before = [server.containers(project) for project in projects]
    yield
    after = [server.containers(project) for project in projects]
    report.check(name, before == after and any(before), before, after)


def prepare_the_server(server, develop, staging, other):
    said = server.prepare("shop", "develop", develop.public).stdout
    report.check("prepares an environment, and says what is missing", "shop-develop is ready" in said
                 and f"docker login {server.registry}" in said, said)
    server.prepare("shop", "staging", staging.public)
    server.prepare("other", "develop", other.public)
    lines = server.shell("cat ~gh-deploy/.ssh/authorized_keys").stdout.splitlines()
    report.check("each key only runs the program, with its project and its environment", len(lines) == 3 and all(
        re.fullmatch(r'restrict,command="/usr/bin/python3 -I /usr/local/lib/platform-cicd/receiver.py '
                     r'\S+ \S+ \S+" ssh-ed25519 \S+ \S+', line) for line in lines), *lines)
    report.check("whoever deploys cannot change what their key can do", server.shell(
        "runuser -u gh-deploy -- sh -c 'echo x >> ~/.ssh/authorized_keys || echo x > ~/.ssh/x "
        "|| echo x > /usr/local/lib/platform-cicd/receiver.py'", check=False).returncode != 0)

    before = server.shell("cat ~gh-deploy/.ssh/authorized_keys").stdout
    private = develop.key.read_text()
    for name, arguments in {
        "the key of another environment": ("shop", "production", develop.public),
        "a private key": ("shop", "develop", private), "two keys": ("shop", "develop", f"{develop.public}\n{private}"),
        "a key with options": ("shop", "develop", f'command="sh" {develop.public}'),
        "an unknown environment": ("shop", "qa", develop.public),
        "a project that is a path": ("../etc", "develop", develop.public),
        "a project with a space": ("'shop x'", "develop", develop.public),
    }.items():
        done = server.install(*arguments, check=False)
        report.check(f"does not install {name}", done.returncode != 0 and not done.stdout, done.stdout, done.stderr)
    done = server.shell("runuser -u gh-deploy -- python3 /srv/server/install.py shop develop --key 'ssh-rsa AAAA'",
                        check=False)
    report.check("does not install without being root", "run it with sudo" in done.stderr, done.stderr)
    report.check("and nothing changed", server.shell("cat ~gh-deploy/.ssh/authorized_keys").stdout == before)


def build_an_image(server, develop, *_):
    result, outputs = develop.build("built", version="1.5.0", RUN_NUMBER="900")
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
    report.check("only the NEXT_PUBLIC_ variables go in", "OTHER" not in result.stdout + result.stderr + shown)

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


def what_a_key_can_do(server, develop, *_):
    digest = "sha256:" + "a" * 64
    orders = [
        "", "id", "sh", "deploy", f"deploy shop-api {digest}; touch /tmp/INJECTED", f"deploy shop-api {digest} x",
        f"deploy shop-api\n{digest}", f"deploy shop-api {digest}\ntouch /tmp/INJECTED", f" deploy shop-api {digest}",
        f"deploy $(touch /tmp/INJECTED) {digest}", f"deploy `touch${{IFS}}/tmp/INJECTED` {digest}",
        f"deploy ../../other/develop {digest}", f"deploy /etc/passwd {digest}", f"deploy -v {digest}",
        f"deploy SHOP-API {digest}", "deploy shop-api sha256:" + "A" * 64, "deploy shop-api sha256:" + "a" * 63,
        "deploy shop-api latest", f"deploy shop-api busybox@{digest}", f"deploy shop-api {digest} --privileged",
        f"deploy staging shop-api {digest}", "status shop-api; id", "status", "status shop-api shop-web",
        f"rollback shop-api {digest} && id", "--recover-all", "a" * 20000,
    ]
    answers = {order: develop.raw(order) for order in orders}
    refusal = json.dumps({"failed": "The order was not understood. Nothing was changed."})
    wrong = {order: answer.stdout + answer.stderr for order, answer in answers.items()
             if (answer.returncode, answer.stdout.strip()) != (1, refusal)}
    report.check(f"does not understand {len(orders)} orders with another format", not wrong, wrong)
    injected = server.shell("ls /tmp/INJECTED ~gh-deploy/INJECTED /opt/shop/develop/INJECTED", check=False).stdout
    report.check("and executes nothing of them", not injected, injected)

    local, remote = free_port(), free_port()
    secret = develop.folder / "copied"
    copy = subprocess.run(["scp", "-F", "/dev/null", "-i", develop.key, "-P", str(server.port), "-o", "BatchMode=yes",
                           "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                           "gh-deploy@localhost:/opt/other/develop/.env", secret], capture_output=True, text=True)
    report.check("does not copy files", copy.returncode != 0 and not secret.exists(), copy.stderr)
    sftp = develop.raw("sftp", options=["-s"])
    report.check("does not open SFTP", "not understood" in sftp.stdout, sftp.stdout, sftp.stderr)
    terminal = develop.raw(options=["-tt"])
    report.check("does not open a terminal", "PTY allocation request failed" in terminal.stderr
                 and terminal.returncode != 0, terminal.returncode, terminal.stdout, terminal.stderr)
    tunnel = subprocess.Popen(
        ["ssh", "-F", "/dev/null", "-i", develop.key, "-p", str(server.port), "-o", "BatchMode=yes", "-N",
         "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-L", f"{local}:localhost:22",
         "gh-deploy@localhost"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(2)
    with contextlib.suppress(OSError), socket.create_connection(("localhost", local), 5) as probe:
        probe.settimeout(5)
        heard = probe.recv(20)
    tunnel.kill()
    said = tunnel.communicate()[1]
    report.check("does not open a tunnel", "heard" in locals() and heard == b"" and "prohibited" in said, said)
    back = develop.raw(options=["-N", "-o", "ExitOnForwardFailure=yes", "-R", f"{remote}:localhost:22"])
    report.check("does not open a tunnel back", back.returncode == 255 and "forwarding failed" in back.stderr,
                 back.stderr)


def a_version_after_another(server, develop, staging, other):
    report.check("with nothing deployed, there is nothing to go back to",
                 bad(develop.rollback("1.0.0"), 'There is no version "1.0.0"', "there is: nothing"))
    first = develop.image("v1")
    outcome = develop.deploy(first)
    report.check("deploys the first version", good(outcome) and server.version() == "v1" and not outcome[1],
                 text(outcome), outcome[1])
    report.check("starts what uses the image and what it needs, but not what is started by hand",
                 sorted(server.containers()) == ["api", "database", "worker"], server.containers())
    report.check("the migrations go first", server.migrations() == ["v1"] and server.version(file="migrated") == "v1",
                 server.migrations())

    staging.deploy(staging.image("s1", version="1.0.0"))
    other.deploy(other.image("o1"))
    database = server.containers()["database"]
    server.shell("sed -i 's/sleep infinity/sleep 999999/' /opt/shop/develop/docker-compose.yml")
    with untouched("nothing else changes, in another environment or in another project", server, "shop-staging",
                   "other-develop"):
        outcome = develop.deploy(develop.image("v2"))
    report.check("deploys the next one, and says what was there", good(outcome) and server.version() == "v2"
                 and server.version("worker") == "v2" and outcome[1].get("previous-digest") == first
                 and re.fullmatch(r"[0-9a-f]{7}-[0-9]+", outcome[1]["previous"]), text(outcome), outcome[1])
    report.check("does not touch the database, although its part of the compose file changed",
                 server.containers()["database"] == database, server.containers())
    report.check("deployment.env has the image that is running", server.read("deployment.env").count("@sha256:") == 1
                 and first not in server.read("deployment.env"), server.read("deployment.env"))


def versions_that_fail(server, develop, staging, *_):
    running, images = server.version(), server.images()
    for name, behavior, reasons in [
        ("is never healthy", "unhealthy", ["is not healthy (api is unhealthy, worker is unhealthy)"]),
        ("ends as soon as it starts", "crash", ["The new version is not healthy (api is"]),
    ]:
        outcome = develop.deploy(develop.image(behavior, behavior))
        report.check(f"a version that {name}: in red, and the previous one stays", server.version() == running
                     and bad(outcome, *reasons, "The previous version is running.", "/opt/shop/develop/logs/"),
                     text(outcome), server.version())
        report.check("does not leave its image", server.images() == images, server.images())
    logs = server.shell("cat /opt/shop/develop/logs/*.log").stdout
    report.check("what it said is on the server, and not on GitHub", f"with the password {PASSWORD}" in logs, logs)

    with untouched("if migrate fails, nothing is started or stopped", server, "shop-develop"):
        outcome = develop.deploy(develop.image("bad migration", "migration-fails"))
    report.check("and it says so", bad(outcome, "migrate failed, so the new version was not started",
                                       "The previous version is running."), text(outcome))

    with untouched("none of these touches what is running", server, "shop-develop"):
        outcome = develop.deploy("sha256:" + "0" * 64)
        report.check("rejects an image that is not in the registry", bad(outcome, "is not in the registry"),
                     text(outcome))
        outcome = develop.deploy(staging.image("for staging"))
        report.check("rejects an image of another environment", bad(outcome, "was not built for develop"),
                     text(outcome))
        outcome = develop.deploy(develop.image("no health", repository="shop-unchecked"), "shop-unchecked")
        report.check("rejects a service without a health check", bad(outcome, "unchecked: there is no health check"),
                     text(outcome))
        outcome = develop.deploy(develop.image("no service", repository="shop-app"), "shop-app")
        report.check("rejects a service that is not in the compose file", bad(outcome, "uses ${SHOP_APP_IMAGE}"),
                     text(outcome))
        old = json.loads(server.read("deployments.json"))["versions"]["shop-api"][1]["image"].split("@")[1]
        outcome = develop.deploy(old)
        report.check("rejects going back without saying why", bad(outcome, "launch the rollback"), text(outcome))

        digest = develop.image("later")
        server.log_in("expired")
        outcome = develop.deploy(digest)
        report.check("says that the credential of the registry does not work", bad(
            outcome, "The registry rejected the credential of the server"), text(outcome))
        server.log_in("right")
        run("docker", "stop", REGISTRY_NAME)
        outcome = develop.deploy(digest)
        report.check("says that the registry does not answer", bad(outcome, "the registry did not answer"),
                     text(outcome))
        server.start_registry()

        compose = server.read("docker-compose.yml")
        server.shell("echo 'services: [' > /opt/shop/develop/docker-compose.yml")
        outcome = develop.deploy(digest)
        report.check("says that the compose file is wrong", bad(
            outcome, "The compose file of shop-develop has an error"), text(outcome))
        server.shell("cat > /opt/shop/develop/docker-compose.yml", input=compose)
    report.check("leaves no image of what failed", server.images() == images and not server.images("shop-app")
                 and not server.images("shop-unchecked"), server.images())

    outcome = staging.deploy(staging.image("bad web", "crash", "shop-web"), "shop-web")
    report.check("a first version that fails leaves nothing running", bad(
        outcome, "There was no previous version, so nothing is running.")
        and "web" not in server.containers("shop-staging")
        and "SHOP_WEB" not in server.read("deployment.env", "staging"), text(outcome))
    outcome = develop.deploy(digest)
    report.check("after all of this, a good version is deployed", good(outcome) and server.version() == "later",
                 text(outcome))


def the_last_three(server, develop, *_):
    others = server.images() - develop.kept()
    digests = [develop.image(f"k{number}") for number in range(4)]
    outcomes = [develop.deploy(digest) for digest in digests]
    report.check("four versions, one after the other", all(map(good, outcomes)) and server.version() == "k3",
                 *map(text, outcomes))
    report.check("the last three stay on the server, and the images of the others too",
                 server.images() == others | set(digests[1:]) and len(others) == 2, server.images(), others, digests)
    outcome = develop.rollback(hashlib.sha1(b"k0").hexdigest()[:7])
    report.check("one that is not there: changes nothing, and says which ones there are", bad(
        outcome, "Nothing was changed.", *(hashlib.sha1(f"k{number}".encode()).hexdigest()[:7] for number in (1, 2, 3)))
        and server.version() == "k3", text(outcome))
    return digests


def going_back(server, develop, staging, *_):
    digests = the_last_three(server, develop)
    commits = [hashlib.sha1(f"k{number}".encode()).hexdigest() for number in range(4)]
    migrations = server.migrations()
    with untouched("going back in develop does not touch staging", server, "shop-staging"):
        outcome = develop.rollback(commits[2][:7])
    report.check("goes back to the version that was asked for, with the same digest", good(outcome)
                 and server.version() == "k2" and digests[2] in server.read("deployment.env")
                 and outcome[1]["digest"] == digests[2] and outcome[1]["commit"] == commits[2]
                 and outcome[1]["tree"] == commits[2][::-1] and outcome[1].get("previous-digest") == digests[3],
                 text(outcome), outcome[1])
    report.check("does not run the migrations", server.migrations() == migrations, server.migrations())
    server.restart()
    report.check("after a restart, it is still that one", wait(lambda: server.version() == "k2")
                 and wait(lambda: server.version(project="shop-staging") == "s1"), server.version())
    outcome = develop.deploy(develop.image("k4"))
    report.check("the correction that comes later replaces it", good(outcome) and server.version() == "k4",
                 text(outcome))

    for name, version, reason, expected in [
        ("without a reason", commits[2][:7], "  ", "why: the reason stays in the record"),
        ("without a version", "", "x", "Write which version to go back to"),
        ("to the one that is running", hashlib.sha1(b"k4").hexdigest(), "x", "is already running"),
        ("to something that is not a version", "x'; touch /tmp/INJECTED; '", "x", "There is no version"),
    ]:
        report.check(f"does not go back {name}", bad(develop.rollback(version, reason), expected)
                     and server.version() == "k4")
    outcome = develop.rollback(commits[2], ACTOR="other", REF="refs/heads/staging")
    report.check("does not go back from another branch", bad(outcome, "is only launched from the develop branch"),
                 text(outcome))

    server.shell(f"docker image rm {server.registry}/{OWNER}/shop-api@{digests[2]}")
    outcome = develop.rollback(commits[2])
    report.check("downloads the image again if someone deleted it", good(outcome) and server.version() == "k2",
                 text(outcome))

    # Several builds of the same version, as when a release is corrected while it is being validated.
    for name, version in [("r1", "1.4.0"), ("r2", "1.5.0"), ("r3", "1.5.0")]:
        outcome = staging.deploy(staging.image(name, version=version))
        assert good(outcome), text(outcome)
    outcome = staging.rollback("1.5.0")
    report.check("if two have that version, asks for the tag", bad(outcome, 'More than one is "1.5.0"')
                 and server.version(project="shop-staging") == "r3", text(outcome))
    tag = re.search(r"staging-1\.5\.0-\S+(?= \(running\))", text(outcome))[0]
    outcome = staging.rollback("v1.4.0")
    report.check("goes back by the number of the version", good(outcome)
                 and server.version(project="shop-staging") == "r1" and outcome[1]["version"] == "1.4.0"
                 and f"staging-{outcome[1]['previous']}" == tag, text(outcome), outcome[1])
    outcome = staging.rollback(tag)
    report.check("and forward again, by the whole tag", good(outcome)
                 and server.version(project="shop-staging") == "r3", text(outcome))

    develop.deploy(develop.image("fragile", "breakable"))
    develop.deploy(develop.image("solid"))
    server.shell("docker exec shop-develop-database-1 touch /data/broken")
    outcome = develop.rollback(hashlib.sha1(b"fragile").hexdigest())
    report.check("if the one that was asked for does not work anymore, the current one stays", bad(
        outcome, "is not healthy (api is unhealthy, worker is unhealthy)", "The previous version is running.")
        and server.version() == "solid", text(outcome))


def lost_connections(server, develop, *_):
    """The server finishes what it started, or goes back. It never stays half done."""
    def cut():
        # With the brackets, it does not find itself.
        server.shell("pkill -KILL -f 'sshd: gh-deplo[y]'")

    def launched(digest, **changes):
        outcomes = []
        thread = threading.Thread(target=lambda: outcomes.append(develop.deploy(digest, **changes)))
        thread.start()
        if not wait(server.changing, 30):
            raise RuntimeError("The deployment did not start.")
        return thread, outcomes

    before = len(server.migrations())
    thread, outcomes = launched(develop.image("cut", "slow-migration"))
    cut()
    thread.join()
    report.check("connects again, and gets how it ended", good(outcomes[0]) and server.version() == "cut"
                 and "The connection was lost. Trying again." in text(outcomes[0])
                 and outcomes[0][1].get("previous", "").startswith(hashlib.sha1(b"solid").hexdigest()[:7]),
                 text(outcomes[0]), outcomes[0][1])
    report.check("without doing it twice", server.migrations()[before:] == ["cut"], server.migrations())

    for name, behavior, version, expected in [
        ("a good version is left running", "slow", "alone", "alone"),
        ("a bad one goes back", "unhealthy", "alone and bad", "alone"),
    ]:
        digest = develop.image(version, behavior)
        order = subprocess.Popen(
            ["ssh", "-F", "/dev/null", "-i", develop.key, "-p", str(server.port), "-o", "BatchMode=yes",
             "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "gh-deploy@localhost",
             f"deploy shop-api {digest}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait(server.changing, 30)
        cut()
        order.wait()
        report.check(f"if nobody comes back, {name}", wait(lambda: not server.changing(), 60) is True
                     and server.version() == expected, server.version(), server.read("deployments.json"))

    thread, outcomes = launched(develop.image("killed", "slow"))
    server.shell("pkill -KILL -f 'receive[r].py'")
    thread.join()
    report.check("if the program of the server dies, the next order puts it in order", good(outcomes[0])
                 and "The last deployment was interrupted. The previous version is running." in text(outcomes[0])
                 and server.version() == "killed" and not server.changing(), text(outcomes[0]))

    digest = develop.image("restarted", "slow")
    thread, outcomes = launched(digest, RETRY_SECONDS="0.01")
    wait(lambda: server.changing()["started"], 30)
    time.sleep(1)
    server.restart(abruptly=True)
    thread.join()
    report.check("if the server goes down in the middle, it comes back with the previous version",
                 wait(lambda: server.version() == "killed" and not server.changing())
                 and outcomes[0][0].returncode == 1, text(outcomes[0]), server.version(),
                 server.shell("systemctl status platform-cicd-recover --no-pager", check=False).stdout)
    report.check("and does not leave the image of the other one", wait(lambda: digest not in server.images(), 10),
                 server.images())


def two_at_once(server, develop, staging, *_):
    digests = {"shop-api": develop.image("together", "slow-migration"),
               "shop-web": develop.image("web", "slow", "shop-web")}
    outcomes, times = {}, {}

    def launch(name, launcher, digest, repository):
        start = time.monotonic()
        outcomes[name] = launcher.deploy(digest, repository)
        times[name] = time.monotonic() - start

    threads = [threading.Thread(target=launch, args=(repository, develop, digest, repository))
               for repository, digest in digests.items()]
    threads.append(threading.Thread(target=launch, args=("staging", staging, staging.image("s2", version="1.6.0"),
                                                         "shop-api")))
    threads[0].start()
    wait(server.changing, 30)
    for thread in threads[1:]:
        thread.start()
    for thread in threads:
        thread.join()
    report.check("two repositories deploy one at a time, and both end well", good(outcomes["shop-api"])
                 and good(outcomes["shop-web"]) and "Waiting for another deployment" in text(outcomes["shop-web"])
                 and "Waiting" not in text(outcomes["shop-api"]) and server.version() == "together"
                 and server.version("web") == "web", *map(text, outcomes.values()))
    report.check("another environment does not wait for them", good(outcomes["staging"])
                 and "Waiting" not in text(outcomes["staging"]) and times["staging"] < times["shop-web"],
                 text(outcomes["staging"]), times)
    with untouched("the same order again changes nothing", server, "shop-develop"):
        outcome = develop.deploy(digests["shop-api"])
    report.check("and gets the same answer", good(outcome) and outcome[1] == outcomes["shop-api"][1], text(outcome),
                 outcome[1], outcomes["shop-api"][1])


def the_identity_and_the_keys(server, develop, staging, *_):
    digest = develop.image("identity")
    sessions = server.shell("journalctl --unit ssh --no-pager | grep -c 'Accepted publickey'").stdout
    with untouched("none of these touches what is running", server, "shop-develop"):
        port, stranger = server.port, develop.folder / "stranger"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", stranger)
        identity = stranger.with_name("stranger.pub").read_text().strip()
        for name, known in {"another identity": f"[localhost]:{port} {identity}", "nobody we know": f"other {identity}"
                            }.items():
            outcome = develop.deploy(digest, VPS_KNOWN_HOSTS=known)
            report.check(f"stops if the server has {name}", bad(
                outcome, "The server is not the one in VPS_KNOWN_HOSTS"), text(outcome))
        report.check("before showing it the key", server.shell(
            "journalctl --unit ssh --no-pager | grep -c 'Accepted publickey'").stdout == sessions)
        for name, changes, expected in [
            ("a key that the server does not know", {"VPS_SSH_KEY": stranger.read_text()},
             "does not accept VPS_SSH_KEY"),
            ("another user", {"VPS_USER": "root"}, "does not accept VPS_SSH_KEY for VPS_USER"),
            ("half a key", {"VPS_SSH_KEY": develop.key.read_text()[:200]}, "is not a complete private key"),
            ("a server that is off", {"VPS_PORT": str(free_port()), "RETRY_SECONDS": "0.01"}, "does not answer"),
            ("no address", {"VPS_HOST": ""}, "did not get here"),
        ]:
            outcome = develop.deploy(digest, **changes)
            report.check(f"says that there is {name}", bad(outcome, expected) and "localhost" not in text(outcome),
                         text(outcome))
        server.shell("mv /usr/local/lib/platform-cicd /usr/local/lib/platform-cicd.old")
        outcome = develop.deploy(digest)
        report.check("says that the program is not installed", bad(outcome, "the program that deploys is not there"),
                     text(outcome))
        server.shell("mv /usr/local/lib/platform-cicd.old /usr/local/lib/platform-cicd")
    outcome = develop.deploy(digest, VPS_SSH_KEY=develop.key.read_text().strip().replace("\n", "\r\n"))
    report.check("a key pasted from Windows works", good(outcome) and server.version() == "identity", text(outcome))

    old = develop.key
    develop.new_key()
    with untouched("changing the key of develop does not touch anything", server, "shop-develop", "shop-staging"):
        server.install("shop", "develop", develop.public)
    outcome = develop.deploy(develop.image("rotated"))
    report.check("the new key deploys", good(outcome) and server.version() == "rotated", text(outcome))
    outcome = develop.deploy(digest, VPS_SSH_KEY=old.read_text())
    report.check("the old one does not", bad(outcome, "does not accept VPS_SSH_KEY"), text(outcome))
    report.check("and the one of staging still works", staging.raw("status shop-api").returncode == 0)
    report.check("nothing was left in the middle, and nothing was injected", not server.changing()
                 and server.shell("ls /tmp/INJECTED", check=False).returncode != 0)


CASES = [prepare_the_server, build_an_image, what_a_key_can_do, a_version_after_another, versions_that_fail, going_back,
         lost_connections, two_at_once, the_identity_and_the_keys]


def main():
    with tempfile.TemporaryDirectory(prefix="pcicd-test-") as temporary:
        folder = pathlib.Path(temporary).resolve()
        server = Server(folder)
        try:
            launchers = [Launcher(server, folder, environment) for environment in ("develop", "staging", "develop")]
            for case in CASES:
                print(f"-- {case.__name__.replace('_', ' ')}", flush=True)
                case(server, *launchers)
        finally:
            if "--keep" not in sys.argv:
                server.clean()
    report.finish()


if __name__ == "__main__":
    main()
