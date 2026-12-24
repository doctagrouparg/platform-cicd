#!/usr/bin/python3 -I
"""What a server does with each order of GitHub: deploy a version, go back to one, or say what there is.

    receiver.py shop staging deploy ghcr.io/owner/shop-api@sha256:...
    receiver.py shop staging rollback ghcr.io/owner/shop-api@sha256:...
    receiver.py shop staging status shop-api

An order with any other format is rejected, and nothing is changed.

    /opt/<project>/<environment>/   compose file and .env    written by whoever prepares the server
                                    deployment.env           the image of each service, written here
                                    deployments.json         the versions that ran well, written here
                                    logs/                    what failed, written here
"""
import datetime
import fcntl
import json
import os
import pathlib
import pwd
import re
import signal
import subprocess
import sys
import time
import traceback

ROOT = pathlib.Path("/opt")
SERVICE = r"[a-z0-9][a-z0-9._-]{0,99}"
# The service is the last part of the image, which is the name of its repository.
IMAGE = rf"[a-z0-9][a-z0-9.:/_-]*/(?P<service>{SERVICE})@sha256:[0-9a-f]{{64}}"
ORDER = re.compile(r"(?P<project>[a-z0-9][a-z0-9-]*) (?P<environment>develop|staging|production) "
                   rf"(?:(?P<action>deploy|rollback) (?P<image>{IMAGE})|status (?P<of>{SERVICE}))")
LABEL = "io.github.doctagrouparg.platform-cicd"
# How many versions of each service stay on the server, counting the one that is running.
KEEP = 3
# Seconds to wait for another deployment, for a download, for the migrations and for the health check.
TURN, PULL, MIGRATE, HEALTHY = 1800, 600, 1200, 300


class Failed(Exception):
    """Why an order was not done. GitHub shows it, and it may be public: no output of any command goes in it."""


class Listener:
    """GitHub, on the other side of the connection. If it leaves, a deployment that already started goes on."""

    present = True

    def tell(self, **data):
        try:
            print(json.dumps(data), flush=True)
        except OSError:
            self.present = False
            # Without this, Python tries to send what was left when it ends, and fails.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


github = Listener()


def say(text):
    github.tell(say=text)


def write(file, text):
    """Leaves the whole file or the previous one, even if the server goes down in the middle."""
    draft = file.with_name(f"{file.name}.new")
    with open(draft, "w", encoding="utf-8") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())
    os.replace(draft, file)
    folder = os.open(file.parent, os.O_RDONLY)
    os.fsync(folder)
    os.close(folder)


def variable(service):
    """The compose file reads the image of shop-api from SHOP_API_IMAGE."""
    return re.sub(r"[^A-Z0-9]", "_", service.upper()) + "_IMAGE"


def has_check(health):
    """Compose and the image write it with different capital letters."""
    health = {name.lower(): value for name, value in (health or {}).items()}
    return health.get("test") not in (None, [], ["NONE"]) and not health.get("disable")


class Environment:
    """A project in an environment: its folder, its containers and the versions of its services."""

    def __init__(self, project, name):
        self.project, self.name = f"{project}-{name}", name
        self.folder = ROOT / project / name
        self.variables, self.history = self.folder / "deployment.env", self.folder / "deployments.json"
        self.turn = None

    def take_turn(self):
        """One change at a time. Several repositories deploy here, and GitHub only orders the ones of each."""
        self.turn = open(self.folder / ".turn", "w", encoding="utf-8")
        limit = time.monotonic() + TURN
        while True:
            try:
                fcntl.flock(self.turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                say("Waiting for another deployment to finish.")
            # Nothing was started. If GitHub is no longer there, there is nobody to do it for.
            if not github.present:
                sys.exit(1)
            if time.monotonic() > limit:
                raise Failed("Another deployment has been running for too long. Nothing was changed.")
            time.sleep(5)
        self.recover()

    # Commands. Their output stays on the server, because it may have data that cannot be seen on GitHub.

    def run(self, *command, limit=120, image=None):
        clean = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C.UTF-8",
                 "HOME": pwd.getpwuid(os.getuid()).pw_dir}
        if image:
            # It goes before what deployment.env says, which only changes when the version works.
            clean[variable(image.split("/")[-1].split("@")[0])] = image
        # The command has the turn too: if this program dies, nobody else starts until the command ends.
        process = subprocess.Popen(command, cwd=self.folder, env=clean, stdin=subprocess.DEVNULL, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, errors="replace",
                                   start_new_session=True, pass_fds=[self.turn.fileno()] if self.turn else [])
        try:
            output, errors = process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            output, errors = process.communicate()
            errors += f"\nStopped after {limit} seconds.\n"
        return subprocess.CompletedProcess(command, process.returncode, output, errors)

    def compose(self, *arguments, **options):
        files = [part for file in (self.folder / ".env", self.variables) if file.exists()
                 for part in ("--env-file", str(file))]
        return self.run("docker", "compose", "--project-name", self.project, *files, *arguments, **options)

    def keep(self, *commands):
        """Saves what the commands said, and returns where, to tell it on GitHub."""
        folder = self.folder / "logs"
        folder.mkdir(exist_ok=True)
        for old in sorted(folder.glob("*.log"))[:-19]:
            old.unlink()
        file = folder / f"{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%S.%f}.log"
        write(file, "\n".join(f"$ {' '.join(done.args)}\n{done.stdout}{done.stderr}" for done in commands))
        return f"The details are on the server, in {file}."

    # What is written: which image runs, and which ones ran well.

    def load(self):
        if self.history.exists():
            return json.loads(self.history.read_text(encoding="utf-8"))
        return {"changing": None, "versions": {}}

    def save(self, state):
        write(self.history, json.dumps(state, indent=2) + "\n")

    def lines(self):
        return self.variables.read_text(encoding="utf-8").splitlines() if self.variables.exists() else [
            "# Written by each deployment. A restart of the server comes back with these images."]

    def running(self, service):
        """The image that comes back when the server restarts, or None if there was never one."""
        start = f"{variable(service)}="
        return next((line[len(start):] for line in self.lines() if line.startswith(start)), None)

    def set_running(self, service, image):
        start = f"{variable(service)}="
        write(self.variables, "\n".join([*(line for line in self.lines() if not line.startswith(start)),
                                         f"{start}{image}"]) + "\n")

    # Orders.

    def status(self, service):
        running = self.running(service)
        return [{**version, "running": version["image"] == running}
                for version in self.load()["versions"].get(service, [])]

    def deploy(self, service, image):
        versions = self.load()["versions"].get(service, [])
        if versions and image == versions[0]["image"] == self.running(service):
            return self.again(versions)
        if any(version["image"] == image for version in versions):
            raise Failed("That version already ran here: to go back to it, launch the rollback. Nothing was changed.")
        parts = self.parts(image)
        self.pull(image)
        try:
            version = self.describe(image)
            self.check_health(image, parts)
            self.start_needed(parts)
            return self.change(service, version, parts)
        except Failed:
            self.discard(service, image)
            raise

    def rollback(self, service, image):
        versions = self.load()["versions"].get(service, [])
        version = next((version for version in versions if version["image"] == image), None)
        if not version:
            raise Failed("That version is not on this server. Nothing was changed.")
        if image == versions[0]["image"] == self.running(service):
            return self.again(versions)
        # The database does not go back, so the migrations are not run.
        parts = {**self.parts(image), "migrations": []}
        if self.run("docker", "image", "inspect", image).returncode:
            self.pull(image)
        self.start_needed(parts)
        return self.change(service, version, parts)

    def again(self, versions):
        """The same order twice, because the first time the connection was lost. The answer is the same."""
        done = self.start(self.parts(versions[0]["image"])["containers"])
        if done.returncode:
            raise Failed(f"That version was already running, but it is not healthy. {self.keep(done)}")
        return {"version": versions[0], "previous": versions[1] if len(versions) > 1 else None}

    # Steps.

    def parts(self, image):
        """What the compose file has for this image: its containers, its migrations and what they need."""
        shown = self.compose("--profile", "migrate", "config", "--format", "json", image=image)
        if shown.returncode:
            raise Failed(f"The compose file of {self.project} has an error. {self.keep(shown)} Nothing was changed.")
        services = json.loads(shown.stdout)["services"]
        own = [name for name, data in services.items() if data.get("image") == image]
        migrations = [name for name in own if name == "migrate" or "migrate" in services[name].get("profiles", [])]
        # What has another profile is only started by hand.
        containers = [name for name in own if name not in migrations and not services[name].get("profiles")]
        if not containers:
            name = variable(image.split("/")[-1].split("@")[0])
            raise Failed(f"Nothing in the compose file of {self.project} uses ${{{name}}}. Nothing was changed.")

        needed, look = [], [*own]
        while look:
            for name in services[look.pop()].get("depends_on", {}):
                if name not in (*own, *needed):
                    needed.append(name)
                    look.append(name)
        unchecked = [name for name in containers if not has_check(services[name].get("healthcheck"))]
        return {"containers": containers, "migrations": migrations, "needed": needed, "unchecked": unchecked}

    def pull(self, image):
        say("Downloading the image.")
        done = self.run("docker", "pull", "--quiet", image, limit=PULL)
        if done.returncode:
            reason = "The image could not be downloaded: the registry did not answer."
            if re.search(r"denied|unauthorized|authentication|forbidden|credentials", done.stderr, re.IGNORECASE):
                reason = ("The registry rejected the credential of the server. If it expired, log in again there, "
                          "with docker login.")
            elif re.search(r"not found|manifest unknown", done.stderr, re.IGNORECASE):
                reason = "That image is not in the registry."
            raise Failed(f"{reason} {self.keep(done)} Nothing was changed.")

    def describe(self, image):
        """What the build wrote in the image. One of another environment carries the variables of that one."""
        shown = self.run("docker", "image", "inspect", "--format", "{{json .Config.Labels}}", image)
        labels = (json.loads(shown.stdout) if shown.returncode == 0 else None) or {}
        if labels.get(f"{LABEL}.environment") != self.name:
            raise Failed(f"That image was not built for {self.name}. Nothing was changed.")
        return {"image": image, "tag": labels.get("org.opencontainers.image.ref.name", ""),
                "version": labels.get("org.opencontainers.image.version", ""),
                "commit": labels.get("org.opencontainers.image.revision", ""), "tree": labels.get(f"{LABEL}.tree", "")}

    def check_health(self, image, parts):
        shown = self.run("docker", "image", "inspect", "--format", "{{json .Config.Healthcheck}}", image)
        if parts["unchecked"] and not (shown.returncode == 0 and has_check(json.loads(shown.stdout))):
            raise Failed(f"{', '.join(parts['unchecked'])}: there is no health check, so nobody would know whether it "
                         "works. Nothing was changed.")

    def start_needed(self, parts):
        """Starts what this service needs and is stopped, like its database. What is running is not touched."""
        if parts["needed"]:
            done = self.compose("up", "--detach", "--no-recreate", "--no-build", "--wait", "--wait-timeout",
                                str(HEALTHY), *parts["needed"], limit=PULL + HEALTHY)
            if done.returncode:
                raise Failed(f"It needs {', '.join(parts['needed'])}, and something there is not working. "
                             f"{self.keep(done)} The version was not changed.")

    def change(self, service, version, parts):
        """Until the new version is healthy, deployment.env has the previous one: that is how to go back."""
        image, containers, state = version["image"], parts["containers"], self.load()
        state["changing"] = {"service": service, "version": version, "started": False, **parts}
        self.save(state)
        try:
            for name in parts["migrations"]:
                self.migrate(name, image)
            state["changing"]["started"] = True
            self.save(state)
            say(f"Starting {', '.join(containers)}, and waiting for the health check.")
            done = self.start(containers, image)
            if done.returncode:
                logs = self.compose("logs", "--no-color", "--tail", "500", *containers, image=image)
                raise Failed(f"The new version is not healthy{self.states(containers)}. {self.keep(done, logs)}")
            return self.accept(service, version)
        except Exception as error:
            say("It failed. Leaving the version that was running.")
            reason = error if isinstance(error, Failed) else self.unexpected()
            raise Failed(f"{reason} {self.go_back()}") from None

    def migrate(self, name, image):
        say(f"Running {name}.")
        container = f"{self.project}-{name}"
        self.run("docker", "rm", "--force", container)
        done = self.compose("run", "--rm", "--no-deps", "--name", container, name, limit=MIGRATE, image=image)
        if done.returncode:
            raise Failed(f"{name} failed, so the new version was not started. {self.keep(done)}")

    def start(self, containers, image=None):
        """Only touches these containers, and waits until all of them are healthy."""
        return self.compose("up", "--detach", "--no-deps", "--no-build", "--pull", "never", "--wait",
                            "--wait-timeout", str(HEALTHY), *containers, limit=HEALTHY + 120, image=image)

    def states(self, containers):
        """Which containers are not well. It is the only thing that GitHub sees of them."""
        shown = self.compose("ps", "--all", "--format", "json", *containers)
        found = []
        for line in shown.stdout.splitlines():
            data = json.loads(line)
            if data.get("Health") != "healthy":
                state = data.get("Health") or data.get("State")
                found.append(f"{data.get('Service')} is {state}"
                             + (f" with code {data['ExitCode']}" if data.get("State") == "exited" else ""))
        return f" ({', '.join(found)})" if found else ""

    def accept(self, service, version):
        """The version works: it is the one that comes back when the server restarts."""
        state, previous = self.load(), self.running(service)
        self.set_running(service, version["image"])
        now = f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
        others = [other for other in state["versions"].get(service, []) if other["image"] != version["image"]]
        versions = [{**version, "since": now}, *others]
        state["versions"][service], state["changing"] = versions[:KEEP], None
        self.save(state)
        for old in versions[KEEP:]:
            self.run("docker", "image", "rm", old["image"])
        return {"version": versions[0], "previous": next((old for old in others if old["image"] == previous), None)}

    def discard(self, service, image):
        """Nobody can go back to a version that never ran well, so its image only takes up space."""
        if image not in [version["image"] for version in self.load()["versions"].get(service, [])]:
            self.run("docker", "image", "rm", image)

    def go_back(self):
        """Leaves what deployment.env says, and tells how it ended."""
        state = self.load()
        changing, text = state["changing"], "The previous version is running."
        service, image, containers = changing["service"], changing["version"]["image"], changing["containers"]
        current = self.running(service)
        if current == image:
            self.accept(service, changing["version"])
            return "It had already finished: the new version is running."
        for name in changing["migrations"]:
            self.run("docker", "rm", "--force", f"{self.project}-{name}")
        if not current:
            self.compose("rm", "--stop", "--force", *containers, image=image)
            text = "There was no previous version, so nothing is running."
        elif changing["started"]:
            done = self.start(containers)
            if done.returncode:
                text = ("THE PREVIOUS VERSION IS NOT HEALTHY EITHER: someone has to look at the server now. "
                        f"{self.keep(done)}")
        state["changing"] = None
        self.save(state)
        return text

    def recover(self):
        """The server went down in the middle of a change, or this program did."""
        changing = self.load()["changing"]
        if changing:
            say(f"The last deployment was interrupted. {self.go_back()}")
            self.discard(changing["service"], changing["version"]["image"])

    def unexpected(self):
        class Crash:
            args, stdout, stderr = ["receiver.py"], traceback.format_exc(), ""
        try:
            return f"The program of the server failed. {self.keep(Crash)}"
        except OSError:
            return "The program of the server failed, and it could not write why."


def recover_all():
    """When the server starts. The containers come back on their own: this only finishes what was interrupted."""
    for history in sorted(ROOT.glob("*/*/deployments.json")):
        environment = Environment(history.parent.parent.name, history.parent.name)
        try:
            if environment.load()["changing"]:
                environment.take_turn()
        except Exception:
            # The other environments are not left waiting because of this one.
            traceback.print_exc()


def main():
    # Losing the connection does not stop a deployment that already started.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    os.umask(0o077)
    if sys.argv[1:] == ["--recover-all"]:
        return recover_all()

    order = ORDER.fullmatch(" ".join(sys.argv[1:]))
    if not order:
        github.tell(failed="The order was not understood. Nothing was changed.")
        sys.exit(1)
    environment = Environment(order["project"], order["environment"])
    try:
        if not environment.folder.is_dir():
            raise Failed(f"This server has nothing prepared for {environment.project}. Check the project that the "
                         "workflow says, or prepare it with install.py. Nothing was changed.")
        if order["of"]:
            return github.tell(done=environment.status(order["of"]))
        say(f"Order received: {order['action']} {order['service']} in {environment.project}.")
        environment.take_turn()
        action = environment.deploy if order["action"] == "deploy" else environment.rollback
        github.tell(done=action(order["service"], order["image"]))
    except Failed as reason:
        github.tell(failed=str(reason))
        sys.exit(1)
    except Exception:
        github.tell(failed=f"{environment.unexpected()} Nothing else was changed.")
        sys.exit(1)


if __name__ == "__main__":
    main()
