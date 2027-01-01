"""Deploys a program to Cloudflare Workers, and goes back to a version that already ran there.

Wrangler deploys it, in the version of the lockfile of the project. It does not go back: with nobody in front of it,
"wrangler rollback" answers on its own that yes, it can bring back a secret that changed. The API of Cloudflare asks.
"""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from common import (Rejected, Repository, annotate, check_launch, execution, image_tag, output, run, setting, summary,
                    worker_folder)
from github import GitHub

KEPT = 3
# The names that image_tag() gives: develop-aabb001-152, staging-1.5.0-bbcc002-153.
TAG = re.compile(r"(develop|staging|production)-(?:([0-9]+\.[0-9]+\.[0-9]+)-)?([0-9a-f]{7})-([0-9]+(?:\.[0-9]+)?)")
NOTE = re.compile(r"Commit ([0-9a-f]{40,64}), content ([0-9a-f]{40,64})")
NAMES = ("tag", "version", "commit", "content")
NAMELESS = dict.fromkeys(NAMES, "")
# What Cloudflare answers when that Worker does not exist, when the token is not valid or cannot do that, and when a
# secret is not the same as in the version to go back to.
NO_WORKER, NO_PERMISSION, OLD_SECRET = (10007, 10090), (6003, 6111, 7003, 9106, 9109, 10000, 10001), 10220
KEY = ("Cloudflare rejects CLOUDFLARE_API_TOKEN: it expired, it is not complete, or it cannot edit this Worker in the "
       "account of CLOUDFLARE_ACCOUNT_ID.")


class Refused(Exception):
    """Cloudflare answered that it cannot be done."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


class Cloudflare:
    """The part of its API that says which versions ran, and that puts one of them again."""

    def __init__(self, worker):
        account, self.token = setting("CLOUDFLARE_ACCOUNT_ID"), setting("CLOUDFLARE_API_TOKEN")
        if not account or not self.token:
            raise Rejected("CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN did not get here. They are secrets of the "
                           "environment, and the workflow of the project passes each one by its name.")
        if not re.fullmatch(r"[0-9a-f]{32}", account) or not re.fullmatch(r"[\x21-\x7e]+", self.token):
            raise Rejected("CLOUDFLARE_ACCOUNT_ID is not the id of an account, which has 32 letters and numbers, or "
                           "CLOUDFLARE_API_TOKEN has spaces or something else that does not belong to it.")
        base = setting("CLOUDFLARE_API_BASE_URL", "https://api.cloudflare.com/client/v4")
        self.url, self.worker = f"{base}/accounts/{account}/workers", worker

    def call(self, path, body=None, attempts=4):
        """Returns the answer. Putting the same version twice leaves the same one, so everything can be repeated."""
        request = urllib.request.Request(
            f"{self.url}/{path}", data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "User-Agent": "platform-cicd"})
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    return json.load(answer)["result"]
            except urllib.error.HTTPError as error:
                if error.code not in (429, 500, 502, 503, 504) or attempt == attempts:
                    raise self.refusal(error) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, KeyError) as error:
                if attempt == attempts:
                    raise Rejected(f"Cloudflare did not answer: {type(error).__name__}.") from None
            time.sleep(float(setting("RETRY_SECONDS", "3")) * attempt)

    @staticmethod
    def refusal(error):
        try:
            first = json.loads(error.read(10_000))["errors"][0]
            code, text = first["code"], str(first["message"])
        except (ValueError, KeyError, IndexError, TypeError):
            code, text = 0, "without saying why"
        if error.code in (401, 403) or code in NO_PERMISSION:
            return Rejected(KEY)
        return Refused(code, text)

    def deployments(self):
        """The id of the version that got the most visits in each deployment, from the newest to the oldest."""
        try:
            found = self.call(f"scripts/{self.worker}/deployments?per_page=100")["deployments"]
        except Refused as error:
            if error.code in NO_WORKER:
                return []
            raise
        return [max(item["versions"], key=lambda version: version["percentage"])["version_id"] for item in found]

    def running(self):
        return next(iter(self.deployments()), "")

    def versions(self):
        """Every version that Cloudflare keeps, by its id, with its name and what the deployment wrote in it.

        Changing a secret makes another version of the last one, with the same code and without a name: it takes the
        name of that one. What a person uploaded by hand has none.
        """
        found = {}
        for item in self.call(f"workers/{self.worker}/versions?per_page=100"):
            notes = item.get("annotations") or {}
            tag, note = TAG.fullmatch(notes.get("workers/tag") or ""), NOTE.fullmatch(notes.get("workers/message") or "")
            found[item["number"]] = {
                "id": item["id"], "number": item["number"], "since": str(item["created_on"])[:16].replace("T", " "),
                "secret": notes.get("workers/triggered_by") == "secret",
                **(dict(zip(NAMES, (tag[0], tag[2] or "", *note.groups()))) if tag and note else NAMELESS)}
        for number, version in sorted(found.items()):
            if version["secret"] and not version["tag"]:
                version.update({name: found.get(number - 1, NAMELESS)[name] for name in NAMES})
        return {version["id"]: version for version in found.values()}

    def put(self, identifier, message, force=False):
        """All the visits go to that version. Without force, Cloudflare refuses if a secret changed since then."""
        self.call(f"scripts/{self.worker}/deployments{'?force=true' if force else ''}", {
            "strategy": "percentage", "versions": [{"version_id": identifier, "percentage": 100}],
            "annotations": {"workers/message": message}})


def wrangler(folder, *arguments, keys=()):
    """Runs the Wrangler of the project. It only gets the keys that it needs. Returns whether it worked, what it said
    and the line that it leaves for other programs."""
    with tempfile.TemporaryDirectory() as temporary:
        result = os.path.join(temporary, "result.json")
        secret = ("GITHUB_TOKEN", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")
        env = {name: value for name, value in os.environ.items() if name not in secret or name in keys}
        env.update(CI="true", WRANGLER_OUTPUT_FILE_PATH=result, WRANGLER_SEND_METRICS="false",
                   WRANGLER_HIDE_BANNER="true", NO_COLOR="1")
        # Not with pnpm, which installs again what it thinks that is missing, and here there are keys.
        program, said = os.path.abspath(os.path.join(folder, "node_modules", ".bin", "wrangler")), []
        if not os.path.exists(program):
            raise Rejected("The project does not have wrangler in its dependencies. Nothing was changed.")
        child = subprocess.Popen([program, *arguments], cwd=folder, env=env, text=True, encoding="utf-8",
                                 errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        try:
            for line in child.stdout:
                said.append(line)
                print(line, end="")
            worked = child.wait() == 0
        except KeyboardInterrupt:
            # With what it started too. GitHub only gives some seconds, and what it left has to be put back.
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            raise
        try:
            with open(result, encoding="utf-8") as file:
                lines = [json.loads(line) for line in file]
        except FileNotFoundError:
            lines = []
        return worked, "".join(said), next((line for line in lines if line.get("type") == "deploy"), {})


def deploy(environment):
    # It says nothing about domains on purpose. With one, Wrangler takes out of the Worker every other that it had.
    folder, commit = worker_folder(), setting("COMMIT")
    place, options = os.path.join(setting("CODE", "."), folder), ["--env", environment]

    # First without any key. So what does not build never gets to Cloudflare.
    built, said, result = wrangler(place, "deploy", "--dry-run", *options)
    worker = result.get("worker_name") or ""
    if not built or not worker:
        raise Rejected("Wrangler cannot build it, and it says why above. Nothing was changed.")
    if f'No environment found in configuration with name "{environment}"' in said:
        raise Rejected(f'The configuration of Wrangler does not have "env.{environment}". Without it, the program would '
                       "be deployed with what it has for each machine. Nothing was changed.")

    cloudflare = Cloudflare(worker)
    before = unchanged(cloudflare.running)
    previous = unchanged(cloudflare.versions).get(before, NAMELESS) if before else NAMELESS
    content = Repository(setting("CODE", ".")).git("rev-parse", "--verify", "--end-of-options",
                                                   f"{commit}:{'' if folder == '.' else folder}").stdout.strip()
    last = next(GitHub().records(environment, folder=folder), {})
    output("worker", worker)
    output("previous", previous["tag"].partition("-")[2])
    output("previous-id", before)
    # Only if the last deployment ended well, and nobody touched it since then.
    if before and before == last.get("id") and previous["content"] == content:
        output("id", before)
        output("tag", previous["tag"].partition("-")[2])
        print(f"Nothing changed in {folder} since {previous['tag']}: {worker} stays in that version.")
        return

    tag = image_tag(environment, setting("VERSION"), commit, execution())
    try:
        worked, said, result = wrangler(
            place, "deploy", *options, "--tag", tag, "--message", f"Commit {commit}, content {content}",
            keys=("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"))
        reason = f"Wrangler could not deploy {tag}, and it says why above."
        if any(f"[code: {code}]" in said for code in NO_PERMISSION):
            reason = f"{KEY} Or the configuration of Wrangler asks for something else, like a domain."
        if worked and not result.get("version_id"):
            worked, reason = False, "Wrangler ended well, but it did not say which version it left."
    except KeyboardInterrupt:
        worked, reason = False, "It was cancelled."
    if not worked:
        go_back(cloudflare, before, previous, reason)
    output("id", result["version_id"])
    output("tag", tag.partition("-")[2])
    print(f"{tag} is running in {worker}.")


def go_back(cloudflare, before, previous, reason):
    """Wrangler changes the version, and then what is around it, so it can fail with the new one already there."""
    try:
        now = cloudflare.running()
    except (Rejected, Refused) as error:
        raise Rejected(f"{reason} And nobody knows which version is running. {error}") from None
    if now == before:
        raise Rejected(f"{reason} What was running is the same.")
    if not before:
        raise Rejected(f"{reason} There is no previous version to go back to, so what it uploaded is still there.")
    try:
        cloudflare.put(before, "Going back: the deployment did not end well")
    except (Rejected, Refused) as error:
        raise Rejected(f"{reason} THE PREVIOUS VERSION COULD NOT BE PUT AGAIN, so the new one is running. Cloudflare "
                       f"says: {error}") from None
    raise Rejected(f"{reason} {previous['tag'] or 'The previous version'} is running again.")


def rollback(environment):
    """Only goes back to a version that already ran there. If it cannot tell which one, it changes nothing."""
    started, asked, folder, github = time.monotonic(), setting("VERSION"), worker_folder(), GitHub()
    if not asked or not setting("REASON"):
        raise Rejected("Write which version to go back to, and why: the reason stays in the record.")
    # Its name is in the code, but what has to be fixed may not even build.
    deployed = next((record for record in github.records(environment, "deploy", folder)
                     if record.get("worker") and github.is_real(record)), None)
    if not deployed or not re.fullmatch(r"[a-z0-9_][a-z0-9_-]*", deployed["worker"]):
        raise Rejected(f"Nothing in {folder} was ever deployed well to {environment}. Nothing was changed.")
    worker = deployed["worker"]
    cloudflare = Cloudflare(worker)
    ran = unchanged(cloudflare.deployments)
    if not ran:
        raise Rejected(f"Cloudflare does not have {worker}. Nothing was changed.")
    versions = unchanged(cloudflare.versions)
    running, named = versions.get(ran[0], {**NAMELESS, "id": ran[0]}), {}
    for version in [running, *(versions[identifier] for identifier in ran if identifier in versions)]:
        # Of each one, with the last secrets that it had. The one that is running is the one that is running.
        known = named.setdefault(version["tag"], version)
        if known is not running and version["number"] > known["number"]:
            named[version["tag"]] = version
    named = [version for tag, version in named.items() if tag]
    named = named[:KEPT + (running in named)]
    summary([(version["tag"], "running" if version is running else f"since {version['since']}") for version in named],
            f"Versions of {worker}")
    there = "; ".join(version["tag"] + (" (running)" if version is running else "") for version in named)
    there = f"In {worker} there is: {there or 'nothing'}. Nothing was changed."
    found = [version for version in named if asked in (version["tag"], version["commit"], version["commit"][:7])
             or version["version"] and asked.lstrip("v") == version["version"]]
    if not found:
        raise Rejected(f'There is no version "{asked}" to go back to. {there}')
    if len(found) > 1:
        raise Rejected(f'More than one is "{asked}". Write the whole tag. {there}')
    version = found[0]
    if version is running:
        raise Rejected(f"{version['tag']} is already running. {there}")

    accepted = setting("OLD_SECRETS") == "true"
    try:
        cloudflare.put(version["id"], f"Going back to {version['tag']}: {setting('REASON')}"[:900], force=accepted)
    except Refused as error:
        if error.code == OLD_SECRET:
            raise Rejected(f"A secret changed after {version['tag']}, and that version still has the old one. Cloudflare "
                           f"says: {error} To go back with it, launch this again with old-secrets. If it was changed "
                           "because somebody else may have it, do not: deploy the correction. Nothing was changed."
                           ) from None
        raise Rejected(f"Cloudflare does not accept going back to {version['tag']}. It says: {error} Nothing was "
                       "changed.") from None
    if accepted:
        annotate("warning", f"{version['tag']} runs with the secrets that it had, also if one was changed after it.")
    print(f"{version['tag']} is running again in {worker}. It took {time.monotonic() - started:.1f} seconds.")
    output("worker", worker)
    for name in ("version", "commit", "id"):
        output(name, version[name])
    output("tag", version["tag"].partition("-")[2])
    output("previous", running["tag"].partition("-")[2])
    output("previous-id", running["id"])


def unchanged(read):
    """What is done before touching anything."""
    try:
        return read()
    except (Rejected, Refused) as reason:
        raise Rejected(f"{reason} Nothing was changed.") from None


def main():
    # A shell that starts it in the background makes it ignore a cancellation, and nothing would be put back.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    environment = setting("ENVIRONMENT")
    check_launch(environment)
    if not worker_folder():
        raise Rejected("The folder of the program did not get here. Nothing was changed.")
    try:
        {"deploy": deploy, "rollback": rollback}[sys.argv[1]](environment)
    except KeyboardInterrupt:
        raise Rejected("It was cancelled.") from None


if __name__ == "__main__":
    run(main)
