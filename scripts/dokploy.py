"""Deploys a version through Dokploy, or goes back to one, and waits until it is known how it ended.

Dokploy runs the compose file of an environment. Which image each service uses is in the variables of that
environment, and this is the only one that changes them. It also leaves there, as comments, what it has to remember:

    # Ran well: SHOP_API_IMAGE=ghcr.io/owner/shop-api@sha256:… develop-aabb001-152 <commit> <content> <when>
    SHOP_API_IMAGE=ghcr.io/owner/shop-api@sha256:…
    SHOP_API_MIGRATE_IMAGE=
    COMPOSE_PROFILES=SHOP_API,SHOP_WEB

Dokploy does not go back on its own, and it does not know that several repositories share an environment. Both
things are done here.
"""
import datetime
import http.client
import json
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from common import Rejected, check_launch, image_name, image_tag, output, run, service_name, setting, summary

# Only the tests change it, so that they do not take hours.
MINUTE = float(setting("MINUTE", "60"))
PAUSE = MINUTE / 12
# In minutes. Dokploy deploys one service at a time, of all the ones on its server, so each order waits for its turn.
TURN, STEP, MARGIN = 30, 40, 10
KEPT = 3
PROFILES, NO_PROFILE = "COMPOSE_PROFILES", "none"
LOG = "What the services said is in Dokploy, in the deployments of the service."

RAN = re.compile(r"# Ran well: (?P<name>\w+)=(?P<image>\S+@sha256:[0-9a-f]{64}) (?P<tag>[\w.-]+) "
                 r"(?P<commit>[0-9a-f]{40,64}) (?P<tree>[0-9a-f]{40,64}) (?P<since>\S+)")
CHANGING = re.compile(r"# GitHub is changing (?P<name>\w+) until (?P<until>\S+)\. The one that works is (?P<works>\S+)")


class NoAnswer(Rejected):
    """Dokploy is off, or it cannot be reached. Trying later may work."""


def now(minutes=0):
    moment = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=minutes * MINUTE)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """The key would travel to the other address."""

    def redirect_request(self, *_):
        return None


class Dokploy:
    """The API. Nothing of what it answers is shown, because it has the address of the server and its variables."""

    def __init__(self):
        self.key = setting("DOKPLOY_API_KEY")
        self.environment, self.compose = setting("DOKPLOY_ENVIRONMENT_ID"), setting("DOKPLOY_COMPOSE_ID")
        if not (setting("DOKPLOY_URL") and self.key and self.environment and self.compose):
            raise Rejected("DOKPLOY_URL, DOKPLOY_API_KEY, DOKPLOY_ENVIRONMENT_ID or DOKPLOY_COMPOSE_ID did not get "
                           "here.")
        try:
            address = urllib.parse.urlsplit(setting("DOKPLOY_URL"))
            safe = address.scheme == "https" or address.scheme == "http" and address.hostname == "127.0.0.1"
            valid = safe and address.hostname and not address.username and (address.port or True)
        except ValueError:
            valid = False
        if not valid or not self.key.isascii() or not self.key.isprintable():
            raise Rejected("DOKPLOY_URL is not an address like https://dokploy.example.com, or DOKPLOY_API_KEY is not "
                           "a key.")
        self.url = f"{address.scheme}://{address.netloc}/api"
        self.opener = urllib.request.build_opener(NoRedirects)

    def call(self, name, body=None, attempts=8, **query):
        request = urllib.request.Request(
            f"{self.url}/{name}" + (f"?{urllib.parse.urlencode(query)}" if query else ""),
            method="GET" if body is None else "POST", data=None if body is None else json.dumps(body).encode(),
            headers={"x-api-key": self.key, "Content-Type": "application/json", "Accept": "application/json",
                     "User-Agent": "platform-cicd"},
        )
        problem = ""
        for attempt in range(1, attempts + 1):
            wait = attempt * PAUSE
            try:
                with self.opener.open(request, timeout=30) as answer:
                    return json.load(answer)
            except urllib.error.HTTPError as error:
                self.explain(error.code, "json" in error.headers.get("Content-Type", ""))
                problem = f"it answered {error.code}"
                if re.fullmatch(r"[0-9]{1,3}", error.headers.get("Retry-After") or ""):
                    wait = max(wait, min(int(error.headers["Retry-After"]), 120) * MINUTE / 60)
            except (OSError, http.client.HTTPException) as error:
                if isinstance(getattr(error, "reason", error), ssl.SSLCertVerificationError):
                    raise Rejected("The certificate of DOKPLOY_URL is not valid, so nothing was sent.") from None
                problem = "there is no connection"
            except ValueError:
                raise Rejected("What answers in DOKPLOY_URL is not Dokploy.") from None
            if attempt < attempts:
                time.sleep(wait)
        raise NoAnswer(f"Dokploy does not answer: {problem}. Check that it is on, and DOKPLOY_URL.")

    @staticmethod
    def explain(code, from_dokploy):
        """What an answer means, if trying again would not change it."""
        if 300 <= code < 400:
            raise Rejected("DOKPLOY_URL sends to another address. The key was not sent there: write the final one.")
        if code in (401, 403) and from_dokploy:
            raise Rejected("Dokploy rejects DOKPLOY_API_KEY: it expired, it is not complete, or it does not reach this "
                           "environment and its service.")
        if code in (401, 403):
            raise Rejected("Something in front of Dokploy does not let GitHub in. The addresses of GitHub change: what "
                           "it uses of the API has to be open to all of them.")
        if code == 404 and from_dokploy:
            raise Rejected("Dokploy does not have the environment in DOKPLOY_ENVIRONMENT_ID, or the service in "
                           "DOKPLOY_COMPOSE_ID.")
        # Without Dokploy behind, Traefik answers 404 too.
        if code not in (404, 408, 429) and code < 500:
            raise Rejected(f"Dokploy does not accept the order ({code}). Check what DOKPLOY_API_KEY can do.")


class Variables:
    """The text with the variables of an environment. What is not ours stays as a person left it."""

    def __init__(self, text):
        self.lines = text.splitlines()

    def __str__(self):
        return "\n".join(self.lines)

    @staticmethod
    def line(name):
        return re.compile(rf"\s*(?:export\s+)?{name}\s*=(.*)")

    def __contains__(self, name):
        return any(self.line(name).fullmatch(line) for line in self.lines)

    def __getitem__(self, name):
        found = [match[1] for match in map(self.line(name).fullmatch, self.lines) if match]
        return found[-1].split("#")[0].strip().strip("\"'") if found else ""

    def __setitem__(self, name, value):
        self.lines = [f"{name}={value}" if self.line(name).fullmatch(line) else line for line in self.lines]

    def notes(self, kind, name=None):
        found = (kind.match(line) for line in self.lines)
        return [match.groupdict() for match in found if match and name in (None, match["name"])]

    def note(self, kind, name, *texts):
        """Replaces the notes of a repository, right above its image."""
        self.lines = [line for line in self.lines if not ((found := kind.match(line)) and found["name"] == name)]
        place = next((i for i, line in enumerate(self.lines) if self.line(name).fullmatch(line)), len(self.lines))
        self.lines[place:place] = texts

    def with_image(self):
        """The profile of each repository that has a version. It is what runs when nobody is deploying."""
        names = [match[1] for match in (re.match(r"\s*(?:export\s+)?(\w+)_IMAGE\s*=", line) for line in self.lines)
                 if match and not match[1].endswith("_MIGRATE")]
        return ",".join(dict.fromkeys(name for name in names if self[f"{name}_IMAGE"])) or NO_PROFILE


class Environment:
    """An environment of Dokploy, for one of the repositories that share it."""

    def __init__(self, api, environment, repository):
        self.api, self.environment = api, environment
        # It is also the profile of its services in the compose file.
        self.name = re.sub(r"[^A-Z0-9]", "_", service_name(repository).upper())
        self.image, self.migrate = f"{self.name}_IMAGE", f"{self.name}_MIGRATE_IMAGE"
        self.run = f"{setting('RUN_ID')}.{setting('RUN_ATTEMPT', '1')}"
        # The image to go back to, if this has the turn. And whether the containers may have changed.
        self.works = self.touched = None

    def read(self):
        found = self.api.call("environment.one", environmentId=self.api.environment)
        if found.get("name") != self.environment:
            raise Rejected(f"DOKPLOY_ENVIRONMENT_ID is not {self.environment}: the environment has the same name in "
                           "Dokploy and in GitHub.")
        if self.api.compose not in [service.get("composeId") for service in found.get("compose") or []]:
            raise Rejected(f"DOKPLOY_COMPOSE_ID is not a service of {self.environment}, or DOKPLOY_API_KEY does not "
                           "reach it.")
        variables = Variables(found.get("env") or "")
        for name in (self.image, PROFILES):
            if name not in variables:
                raise Rejected(f"In Dokploy, the variables of the {self.environment} environment do not have {name}. "
                               "The README of platform-cicd says how to prepare it.")
        return variables

    def save(self, variables, **options):
        self.api.call("environment.update", {"environmentId": self.api.environment, "env": str(variables)}, **options)

    # The turn. A deployment takes several steps, and the ones of another repository cannot get in between.

    def take_turn(self):
        """Waits until nobody else is changing the environment, and leaves a note so that the others wait."""
        end, told = time.monotonic() + TURN * MINUTE, None
        while time.monotonic() < end:
            self.works = None
            variables = self.read()
            others = [note for note in variables.notes(CHANGING) if note["name"] != self.image]
            busy = next((note["name"] for note in others if note["until"] > now()), None)
            if busy:
                if busy != told:
                    print(f"Waiting for the turn: GitHub is changing {busy}.")
                told = busy
                time.sleep(2 * PAUSE)
                continue
            for note in others:
                print(f"The deployment that was changing {note['name']} never ended. Its image is again the one that "
                      "worked: launch it again.")
                self.settle(variables, note["name"], note["works"])
            # A note of this same repository is from a run that was interrupted: GitHub does one at a time.
            mine = variables.notes(CHANGING, self.image)
            works = (mine[0]["works"] if mine else variables[self.image]) or "nothing"
            mark = self.mark(variables, works, STEP)
            self.works = "" if works == "nothing" else works
            try:
                # Only once. If this gets there late, it cannot erase what another one wrote in the meantime.
                self.save(variables, attempts=1)
            except NoAnswer:
                pass
            # Two that read at the same time both write. The last one stays, and the other waits.
            time.sleep(PAUSE)
            if mark in self.read().lines:
                return
        self.works = None
        raise Rejected("Another deployment of this environment did not end in time. Launch this again later.")

    def mark(self, variables, works, minutes):
        text = f"# GitHub is changing {self.image} until {now(minutes + MARGIN)}. The one that works is {works or 'nothing'}"
        variables.note(CHANGING, self.image, text)
        return text

    @staticmethod
    def settle(variables, name, works):
        """How the variables stay when nobody is changing them."""
        variables[name] = "" if works == "nothing" else works
        variables[f"{name.removesuffix('_IMAGE')}_MIGRATE_IMAGE"] = ""
        variables.note(CHANGING, name)
        variables[PROFILES] = variables.with_image()

    # The steps.

    def change(self, **values):
        """Writes the variables of a step, and until when the others have to wait."""
        variables = self.read()
        for name, value in values.items():
            variables[name] = value
        self.mark(variables, self.works, STEP)
        self.save(variables)

    def leave(self, image, ran=None):
        """Leaves everything as it has to stay, and gives up the turn. A version that ran well stays in the list."""
        variables = self.read()
        self.settle(variables, self.image, image)
        if ran:
            before = [note for note in variables.notes(RAN, self.image) if note["image"] != ran["image"]]
            variables.note(RAN, self.image, *(
                "# Ran well: {name}={image} {tag} {commit} {tree} {since}".format(**version)
                for version in [{**ran, "name": self.image, "since": now()}, *before][:KEPT]))
        self.save(variables)

    def order(self, step, tag):
        """Asks Dokploy to deploy what the variables say, and waits. Returns how it ended, or None if it did not."""
        # Dokploy changes the title when the compose file comes from Git. It only respects what starts with "Tag: ".
        mark = f"Tag: {tag}, {step}, GitHub run {self.run}"
        self.api.call("compose.deploy", {"composeId": self.api.compose, "title": f"{step}: {tag}", "description": mark})
        print(f"{step.capitalize()}: Dokploy has the order.")
        end, told = time.monotonic() + STEP * MINUTE, None
        while time.monotonic() < end:
            time.sleep(PAUSE)
            # The newest is first. While it is waiting in line, it is not there.
            state = next((item.get("status") for item in self.api.call(
                "deployment.allByCompose", composeId=self.api.compose)
                if (item.get("description") or "").split("\n")[0] == mark), None)
            if state and not told:
                told = state
                print(f"{step.capitalize()}: Dokploy started.")
            if state in ("done", "error", "cancelled"):
                return state
        return "slow" if told else None

    def deploy(self, version, migrate):
        """Changes the version. It only returns if the new one is running well."""
        tag = version["tag"]
        if migrate:
            # Without its profile, the version that is running is not touched.
            self.change(**{self.migrate: version["image"], PROFILES: NO_PROFILE})
            ended = self.order("migrations", tag)
            if ended != "done":
                self.leave(self.works)
                raise Rejected(f"The migrations of {tag} {self.how(ended)}. What was running never stopped, and it is "
                               f"the same. {LOG}")
        # Only the services of this repository: if the ones of another do not work, that is not a reason to stop.
        self.change(**{self.migrate: "", self.image: version["image"], PROFILES: self.name})
        self.touched = True
        ended = self.order("version", tag)
        if ended == "done":
            self.leave(version["image"], version)
            return
        if ended is None:
            self.leave(self.works)
            raise Rejected(f"{tag} {self.how(ended)}. What was running is the same.")
        self.go_back(f"{tag} {self.how(ended)}.")

    @staticmethod
    def how(ended):
        return {
            "error": "did not work", "cancelled": "was cancelled in Dokploy", "slow": "did not end in time",
            None: "did not get to start: Dokploy is busy with something else, or it was restarted",
        }[ended]

    def go_back(self, reason):
        if not self.works:
            self.leave("")
            raise Rejected(f"{reason} There is no previous version to go back to, so what started is still there, "
                           f"without working. {LOG}")
        self.change(**{self.image: self.works, PROFILES: self.name})
        print("It is going back to the previous version.")
        ended = self.order("going back", self.tag(self.works))
        self.leave(self.works)
        if ended == "done":
            raise Rejected(f"{reason} The previous version is running again. {LOG}")
        raise Rejected(f"{reason} GOING BACK TO THE PREVIOUS VERSION {self.how(ended).upper()}, so "
                       f"{self.environment} may be down: look at it now. {LOG}")

    def tag(self, image):
        """The one of an image that ran well here. Of one that a person wrote by hand, nothing is known."""
        return next((note["tag"] for note in self.read().notes(RAN, self.image) if note["image"] == image), "unknown")

    def cancel(self):
        """GitHub gives it some seconds: enough to leave the order, and not to see how it ends."""
        for number in (signal.SIGINT, signal.SIGTERM):
            signal.signal(number, signal.SIG_IGN)
        variables = self.read()
        if self.works is None or not variables.notes(CHANGING, self.image):
            raise Rejected("It was cancelled while it waited for its turn. Nothing was changed.")
        self.settle(variables, self.image, self.works)
        if not self.touched or not self.works:
            self.save(variables)
            raise Rejected("It was cancelled, and there is no previous version. What started is still there."
                           if self.touched else "It was cancelled before the new version. What was running is the same.")
        # Until Dokploy does it, another repository cannot change which services are included.
        self.mark(variables, self.works, MARGIN)
        self.save(variables)
        self.api.call("compose.deploy", {"composeId": self.api.compose, "title": "going back, after a cancellation",
                                         "description": f"Tag: cancelled, going back, GitHub run {self.run}"})
        raise Rejected("It was cancelled. Dokploy has the order to go back to the previous version: look there how it "
                       "ends.")

    def make(self, version, migrate=False):
        """The whole change. If it does not end well, it says what stayed running."""
        try:
            try:
                self.take_turn()
                self.deploy(version, migrate)
            except KeyboardInterrupt:
                self.cancel()
        except NoAnswer as reason:
            if not self.touched:
                raise Rejected(f"{reason} What was running is the same.") from None
            raise Rejected("Dokploy stopped answering in the middle, and without it nobody goes back to the previous "
                           "version. Look at the server now. When Dokploy answers again, launch this again: it knows "
                           "which one worked.") from None


def deploy(environment):
    commit = setting("COMMIT")
    version = {"image": f"{image_name(setting('REPO'))}@{setting('IMAGE_DIGEST')}", "commit": commit,
               "tree": setting("TREE"),
               "tag": image_tag(environment.environment, setting("VERSION"), commit, setting("EXECUTION"))}
    if not RAN.fullmatch("# Ran well: X_IMAGE={image} {tag} {commit} {tree} now".format(**version)):
        raise Rejected("The image to deploy did not get here. Nothing was changed.")
    variables = unchanged(environment.read)
    # Whoever prepared the environment says that a repository has migrations by adding the variable for their image.
    environment.make(version, migrate=environment.migrate in variables)
    print(f"{version['tag']} is running in {environment.environment}.")
    return variables


def rollback(environment):
    """Only goes back to a version that already ran well there. If it cannot tell which one, it changes nothing."""
    asked, name = setting("VERSION"), environment.environment
    if not asked or not setting("REASON"):
        raise Rejected("Write which version to go back to, and why: the reason stays in the record.")
    variables = unchanged(environment.read)
    versions = [{**note, "running": note["image"] == variables[environment.image],
                 # develop-aabb001-152 has no version. staging-1.5.0-bbcc002-153 does.
                 "version": note["tag"].split("-")[1] if note["tag"].count("-") == 3 else ""}
                for note in variables.notes(RAN, environment.image)]
    summary([(version["tag"], "running" if version["running"] else f"since {version['since']}")
             for version in versions], f"Versions in {name}")
    there = "; ".join(version["tag"] + (" (running)" if version["running"] else "") for version in versions)
    there = f"In {name} there is: {there or 'nothing'}. Nothing was changed."
    found = [version for version in versions if asked in (version["tag"], version["commit"], version["commit"][:7])
             or version["version"] and asked.lstrip("v") == version["version"]]
    if not found:
        raise Rejected(f'There is no version "{asked}" to go back to. {there}')
    if len(found) > 1:
        raise Rejected(f'More than one is "{asked}". Write the whole tag. {there}')
    version = found[0]
    if version["running"]:
        raise Rejected(f"{version['tag']} is already running. {there}")
    environment.make(version)
    print(f"{version['tag']} is running again in {name}.")
    for part in ("version", "commit", "tree"):
        output(part, version[part])
    output("digest", version["image"].split("@")[1])
    output("execution", version["tag"].rsplit("-", 1)[1])
    return variables


def unchanged(read):
    """What is done before touching anything."""
    try:
        return read()
    except KeyboardInterrupt:
        raise Rejected("It was cancelled. Nothing was changed.") from None
    except Rejected as reason:
        raise Rejected(f"{reason} Nothing was changed.") from None


def main():
    # A shell that starts it in the background makes it ignore a cancellation, and nothing would be put back.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    name, action = setting("ENVIRONMENT"), sys.argv[1]
    check_launch(name)
    environment = Environment(unchanged(Dokploy), name, setting("REPO"))
    before = {"deploy": deploy, "rollback": rollback}[action](environment)
    if environment.works and "@" in environment.works:
        output("previous-digest", environment.works.split("@")[1])
        output("previous", next((note["tag"].split("-", 1)[1] for note in before.notes(RAN, environment.image)
                                 if note["image"] == environment.works), ""))


if __name__ == "__main__":
    run(main)
