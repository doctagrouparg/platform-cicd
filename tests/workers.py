"""Runs scripts/worker.py with the real Wrangler, against a Cloudflare made here.

It needs Node.js 24 or later, and the dependencies of tests/worker: "pnpm install" in that folder.
"""
import email.parser
import email.policy
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from helpers import OWNER, PLATFORM, ROOT, FakeGitHub, Origin, Report, rejected, script

ACCOUNT, TOKEN, DOMAIN = "0123456789abcdef" * 2, "a-key-that-nobody-should-see", "media.example.com"
BRANCH = {"develop": "develop", "staging": "staging", "production": "master"}
# What the program answers, asked as a visit would.
VISIT = """
const { default: worker } = await import(process.argv[1]);
const answer = await worker.fetch(new Request("https://media.example.com/"), JSON.parse(process.argv[2]));
console.log(await answer.text());
"""
report = Report()


class Refusal(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


class FakeCloudflare:
    """The part of its API that Wrangler and worker.py use. It keeps what was uploaded, so it can be visited."""

    def __init__(self, folder):
        self.folder, self.workers, self.domains, self.calls, self.failures = folder, {}, {}, [], []
        self.token, self.only_read, self.number = TOKEN, False, 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_call(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urllib.parse.urlparse(self.path)
                query = dict(urllib.parse.parse_qsl(url.query))
                fake.calls.append((self.command, url.path, query))
                try:
                    failure = next((item for item in fake.failures if item[0] in f"{self.command} {url.path}"), None)
                    if failure:
                        if failure[1]:
                            failure[1]()
                        raise Refusal(*failure[2])
                    if self.headers["Authorization"] != f"Bearer {fake.token}" or not url.path.startswith(
                            f"/accounts/{ACCOUNT}/") or fake.only_read and self.command != "GET":
                        raise Refusal(403, 10000, "Authentication error")
                    path = url.path[len(f"/accounts/{ACCOUNT}/"):]
                    code, answer = 200, {"success": True, "errors": [], "messages": [], "result": fake.respond(
                        self.command, path, query, body, self.headers.get("Content-Type") or "")}
                except Refusal as error:
                    code, answer = error.status, {"success": False, "messages": [], "result": None,
                                                  "errors": [{"code": error.code, "message": str(error)}]}
                data = json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = handle_call

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = {"CLOUDFLARE_API_BASE_URL": f"http://127.0.0.1:{self.server.server_port}",
                    "CLOUDFLARE_ACCOUNT_ID": ACCOUNT, "CLOUDFLARE_API_TOKEN": TOKEN}

    def respond(self, method, path, query, body, kind):
        parts = path.split("/")
        name = parts[2] if len(parts) > 2 else ""
        worker, rest = self.workers.get(name), (method, parts[1], *parts[3:])
        if rest == ("PUT", "scripts"):
            version = self.upload(name, body, kind)
            self.activate(name, version)
            return {"id": name, "tag": "a" * 32, "deployment_id": version["id"], "startup_time_ms": 1, "etag": "x"}
        if not worker:
            raise Refusal(404, 10090 if parts[1] == "services" else 10007, "This Worker does not exist on your account.")
        if rest == ("GET", "services"):
            return {"default_environment": {"environment": "production",
                                            "script": {"tag": "a" * 32, "tags": [], "last_deployed_from": "wrangler"}}}
        if rest == ("GET", "scripts", "deployments"):
            return {"deployments": worker["deployments"][::-1][:int(query.get("per_page", 10))]}
        if rest == ("POST", "scripts", "versions"):
            version = self.upload(name, body, kind)
            return {"id": version["id"], "startup_time_ms": 1, "resources": {"script": {"etag": "x"}}}
        if rest == ("POST", "scripts", "deployments"):
            order = json.loads(body)
            wanted = worker["versions"][order["versions"][0]["version_id"]]
            now = worker["versions"][worker["deployments"][-1]["versions"][0]["version_id"]]
            changed = [key for key, value in now["secrets"].items() if wanted["secrets"].get(key, value) != value]
            changed += sorted(set(now["secrets"]) ^ set(wanted["secrets"]))
            # What is newer than the one that is running already has the last ones.
            if changed and wanted["number"] < now["number"] and query.get("force") != "true":
                raise Refusal(400, 10220, "Secrets changed since this version was deployed. The following secrets have "
                                          f"changed: {', '.join(changed)}")
            return self.activate(name, wanted, order.get("annotations"))
        if rest in (("GET", "workers"), ("PATCH", "workers")):
            return {"id": "a" * 32, "name": name, "subdomain": {"enabled": False, "previews_enabled": False}, "tags": [],
                    "observability": {"enabled": False}, "logpush": False, "tail_consumers": []}
        if rest == ("GET", "workers", "versions"):
            return [{key: version[key] for key in ("id", "number", "created_on", "annotations")}
                    for version in list(worker["versions"].values())[::-1][:int(query.get("per_page", 10))]]
        if rest == ("GET", "scripts", "secrets"):
            running = worker["deployments"][-1]["versions"][0]["version_id"]
            return [{"name": key, "type": "secret_text"} for key in worker["versions"][running]["secrets"]]
        if rest == ("PATCH", "scripts", "script-settings") or rest == ("GET", "scripts", "script-settings"):
            return {}
        if rest == ("GET", "scripts", "subdomain") or rest == ("POST", "scripts", "subdomain"):
            return {"enabled": False, "previews_enabled": False}
        if rest == ("POST", "scripts", "domains", "changeset"):
            return {"added": [], "removed": [], "updated": [], "conflicting": []}
        if rest == ("PUT", "scripts", "domains", "records"):
            self.domains = {host: owner for host, owner in self.domains.items() if owner != name}
            self.domains.update({item["hostname"]: name for item in json.loads(body)["origins"]})
            return []
        raise Refusal(404, 7000, f"No route for that URI: {method} {path}")

    def upload(self, name, body, kind):
        form = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + kind.encode() + b"\r\n\r\n" + body)
        files = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                 for part in form.iter_parts()}
        metadata = json.loads(files["metadata"])
        worker = self.workers.setdefault(name, {"versions": {}, "deployments": []})
        last = next(reversed(list(worker["versions"].values())), {"secrets": {}})
        return self.keep(worker, files[metadata["main_module"]], metadata.get("annotations") or {}, last["secrets"],
                         {item["name"]: item["text"] for item in metadata["bindings"] if item["type"] == "plain_text"})

    def keep(self, worker, code, annotations, secrets, variables):
        self.number += 1
        version = {"id": str(uuid.UUID(int=self.number)), "number": len(worker["versions"]) + 1, "code": code,
                   "annotations": {"workers/triggered_by": "upload", **annotations}, "secrets": dict(secrets),
                   "variables": variables, "created_on": f"2027-01-01T10:{self.number:02d}:00.000000Z"}
        worker["versions"][version["id"]] = version
        return version

    def activate(self, name, version, annotations=None):
        deployment = {"id": str(uuid.uuid4()), "strategy": "percentage", "source": "api", "annotations": annotations,
                      "created_on": version["created_on"], "versions": [{"version_id": version["id"], "percentage": 100}]}
        self.workers[name]["deployments"].append(deployment)
        return deployment

    # What a person does, without this repository.

    def change_secret(self, name, key, value):
        worker = self.workers[name]
        last = list(worker["versions"].values())[-1]
        self.activate(name, self.keep(worker, last["code"], {"workers/triggered_by": "secret"},
                                      {**last["secrets"], key: value}, last["variables"]))

    def upload_by_hand(self, name, code):
        worker = self.workers[name]
        last = list(worker["versions"].values())[-1]
        self.activate(name, self.keep(worker, code, {}, last["secrets"], last["variables"]))

    def running(self, name):
        worker = self.workers.get(name)
        return worker and worker["versions"][worker["deployments"][-1]["versions"][0]["version_id"]]

    def visit(self, name):
        version = self.running(name)
        file = self.folder / f"{version['id']}.mjs"
        file.write_bytes(version["code"])
        said = subprocess.run(["node", "--input-type=module", "-e", VISIT, str(file),
                               json.dumps({**version["variables"], **version["secrets"]})],
                              capture_output=True, text=True)
        return json.loads(said.stdout) if said.returncode == 0 else said.stderr


class Project:
    """A repository with a program in worker/, which is deployed the way deploy-worker.yml does."""

    def __init__(self, folder):
        self.folder, self.origin, self.number = folder, Origin(folder / "origin"), 150
        self.github, self.cloudflare = FakeGitHub(), FakeCloudflare(folder)
        for branch in ("develop", "staging", "master"):
            self.origin.git("checkout", "--quiet", branch)
            shutil.copytree(ROOT / "tests" / "worker", self.origin.folder / "worker",
                            ignore=shutil.ignore_patterns("node_modules", ".wrangler"))
            (self.origin.folder / "worker" / ".gitignore").write_text("node_modules\n.wrangler\n")
            self.origin.git("add", ".")
            self.origin.git("commit", "--quiet", "-m", "the program")

    def write(self, text, branch="develop", file="worker/src/version.js"):
        self.origin.commit(branch, file, text)

    def env(self, environment, **changes):
        self.outputs = self.folder / f"outputs{self.number}"
        return {
            **self.github.env, **self.cloudflare.env, "HOME": str(self.folder), "GITHUB_OUTPUT": str(self.outputs),
            "GITHUB_STEP_SUMMARY": str(self.folder / "summary.md"), "ENVIRONMENT": environment, "FOLDER": "worker",
            "EVENT": "workflow_dispatch", "REF": f"refs/heads/{BRANCH.get(environment, 'develop')}", "ACTOR": OWNER,
            "OWNER": OWNER, "DEPLOYERS": "", "RUN_NUMBER": str(self.number), "RUN_ATTEMPT": "1", **changes,
        }

    def checkout(self, environment):
        """What the job has: that commit, without its history, and the dependencies."""
        code = self.origin.clone(self.folder / f"code{self.number}", "--depth=1", f"--branch={BRANCH[environment]}")
        if (code / "worker").exists():
            (code / "worker" / "node_modules").symlink_to(ROOT / "tests" / "worker" / "node_modules")
        return code

    def deploy(self, environment="develop", version="", **changes):
        self.number += 1
        env = self.env(environment, CODE=str(self.checkout(environment)), VERSION=version,
                       COMMIT=self.origin.head(BRANCH[environment]), **changes)
        return self.record("deploy", environment, script("worker.py", env, "deploy"), VERSION=version)

    def rollback(self, version, environment="develop", reason="It answers wrong", **changes):
        self.number += 1
        env = self.env(environment, VERSION=version, REASON=reason, PLATFORM=PLATFORM, **changes)
        return self.record("rollback", environment, script("worker.py", env, "rollback"), VERSION=version, REASON=reason)

    def record(self, action, environment, result, **asked):
        """What the last job does, and what GitHub knows of that run."""
        lines = self.outputs.read_text().splitlines() if self.outputs.exists() else []
        outputs, ended = dict(line.split("=", 1) for line in lines), "failure" if result.returncode else "success"
        needs = {action: {"result": ended, "outputs": outputs}}
        if action == "deploy":
            needs["plan"] = {"result": "success", "outputs": {"commit": self.origin.head(BRANCH[environment])}}
        workflow = "deploy-worker" if action == "deploy" else "rollback-worker"
        self.github.runs[f"{self.number}/attempts/1"] = {
            "event": "workflow_dispatch", "conclusion": ended, "head_branch": BRANCH[environment],
            "head_sha": self.origin.head(BRANCH[environment]),
            "referenced_workflows": [{"path": f"{PLATFORM}/.github/workflows/{workflow}.yml@v4.3.0"}]}
        recorded = script("record.py", {
            **self.github.env, **asked, "ACTION": action, "ENVIRONMENT": environment, "ACTOR": OWNER,
            "COMMIT": self.origin.head(BRANCH[environment]), "NEEDS": json.dumps(needs), "FOLDER": "worker",
            "RUN_ID": str(self.number), "RUN_ATTEMPT": "1", "GITHUB_STEP_SUMMARY": str(self.folder / "summary.md")})
        if recorded.returncode:
            raise RuntimeError(recorded.stdout + recorded.stderr)
        if TOKEN in result.stdout + result.stderr + json.dumps(self.github.deployments):
            report.check("the token is never shown", False, result.stdout, result.stderr)
        return result

    def tag(self, environment="develop"):
        commit = self.origin.head(BRANCH[environment])[:7]
        return f"{environment}-{commit}-{self.number}"

    def last(self):
        return self.github.deployments[-1]["payload"]

    def says(self, environment="develop"):
        return self.cloudflare.visit(f"shop-images-{environment}")


def works(name, result, *texts):
    report.check(name, result.returncode == 0 and not result.stderr and all(text in result.stdout for text in texts),
                 result.stdout, result.stderr)


def fails(name, result, *texts):
    report.check(name, rejected(result) and all(text in result.stdout.splitlines()[-1] for text in texts),
                 result.stdout, result.stderr)


def is_true(name, ok, *details):
    report.check(name, ok, *details)


def a_program(folder):
    project = Project(folder)
    cloudflare = project.cloudflare
    works("the first deployment of a program", project.deploy())
    is_true("it answers, and knows its environment", project.says() == {
        "version": "one", "environment": "develop"}, project.says())
    is_true("the other environments have nothing", list(cloudflare.workers) == ["shop-images-develop"],
            cloudflare.workers.keys())
    first, record = project.tag(), project.last()
    is_true("the record says which Worker and which version", (
        record["worker"], record["id"], record["tag"], record["folder"], record["result"]) == (
        "shop-images-develop", cloudflare.running("shop-images-develop")["id"], first, "worker", "success"), record)

    before = len(cloudflare.workers["shop-images-develop"]["versions"])
    works("the same thing twice", project.deploy(), "Nothing changed in worker since " + first)
    is_true("it uploads nothing", len(cloudflare.workers["shop-images-develop"]["versions"]) == before)
    is_true("and the record is a good one, of the version that is there",
            (project.last()["tag"], project.last()["result"]) == (first, "success"), project.last())
    project.write("something else", file="other.txt")
    works("a change out of its folder", project.deploy(), "Nothing changed in worker")
    is_true("the record has the new commit, and the version that is there",
            (project.last()["tag"], project.last()["commit"]) == (first, project.origin.head("develop")), project.last())

    project.write('export const version = "two";')
    works("a change in the program", project.deploy(), "is running in shop-images-develop")
    is_true("the new version answers", project.says()["version"] == "two", project.says())
    is_true("the record says what was there before", project.last()["previous"]["tag"] == first, project.last())
    second = project.tag()

    works("staging, with its version", project.deploy("staging", "1.5.0"), "staging-1.5.0-")
    is_true("each environment has its own program", (project.says("staging")["environment"], project.says()["version"])
            == ("staging", "two"))

    fails("going back to one that does not exist", project.rollback("list"), 'There is no version "list"',
          f"{second} (running); {first}.", "Nothing was changed.")
    fails("going back to the one that is there", project.rollback(second), "is already running")
    fails("going back without saying why", project.rollback(first, reason=""), "why")
    works("going back with its commit", project.rollback(first.split("-")[1]), f"{first} is running again", "It took ")
    is_true("the previous version answers", project.says()["version"] == "one", project.says())
    is_true("the record of going back", (project.last()["action"], project.last()["tag"], project.last()["previous"]["tag"],
            project.last()["reason"]) == ("rollback", first, second, "It answers wrong"), project.last())
    is_true("staging is the same", project.says("staging")["version"] == "one")
    project.write('export const version = "three";', "staging")
    project.deploy("staging", "1.6.0")
    works("staging goes back with its version, too", project.rollback("v1.5.0", "staging"), "staging-1.5.0-")
    works("deploying again after going back", project.deploy(), "is running in")
    is_true("it puts the new one again, although it is the same code", project.says()["version"] == "two")


def what_cannot_be_deployed(folder):
    project = Project(folder)
    cloudflare = project.cloudflare
    project.write("export const version = ;")
    fails("a program that does not build", project.deploy(), "Wrangler cannot build it", "Nothing was changed.")
    is_true("Cloudflare does not even know", not cloudflare.calls, *cloudflare.calls)
    is_true("the record says where it failed", project.last()["failed_at"] == "deploy" and project.last()["id"] == "",
            project.last())
    fails("going back when nothing was deployed", project.rollback("list"), "was ever deployed well to develop")

    project.write('export const version = "one";')
    original = (ROOT / "tests" / "worker" / "wrangler.jsonc").read_text()
    project.write(original.replace('"develop": {', '"qa": {'), file="worker/wrangler.jsonc")
    fails("an environment that is not in the configuration", project.deploy(), "Nothing was changed.")
    project.write(re.sub(r'  "env": \{.*\n  }\n', "", original, flags=re.DOTALL).replace('"local" },', '"local" }'),
                  file="worker/wrangler.jsonc")
    fails("a configuration without environments", project.deploy(), 'does not have "env.develop"')
    project.write(original, file="worker/wrangler.jsonc")

    fails("a key that is not valid", project.deploy(CLOUDFLARE_API_TOKEN="another"), "rejects CLOUDFLARE_API_TOKEN")
    fails("a key with a space", project.deploy(CLOUDFLARE_API_TOKEN=f"{TOKEN} x"), "has spaces")
    fails("without the key", project.deploy(CLOUDFLARE_API_TOKEN=""), "did not get here")
    fails("another account", project.deploy(CLOUDFLARE_ACCOUNT_ID="f" * 32), "rejects CLOUDFLARE_API_TOKEN")
    cloudflare.only_read = True
    fails("a key that can only read", project.deploy(), "rejects CLOUDFLARE_API_TOKEN", "What was running is the same.")
    cloudflare.only_read = False
    is_true("until here, nothing was uploaded", not cloudflare.workers, cloudflare.workers)
    fails("from another branch", project.deploy(REF="refs/heads/staging"), "is only launched from the develop branch")
    fails("production, by someone who cannot", project.deploy("production", "1.5.0", ACTOR="other"), "is not allowed")


def its_domain(folder):
    project = Project(folder)
    cloudflare = project.cloudflare
    records, taken = "/domains/records", (400, 100117, "The domain belongs to somebody else")
    project.deploy()
    cloudflare.domains = {"added-in-the-panel.example.com": "shop-images-develop"}
    project.write('export const version = "two";')
    works("a program that says nothing about its domain", project.deploy(), "is running in")
    is_true("keeps the ones that a person added in the panel", len(cloudflare.domains) == 1
            and not [call for call in cloudflare.calls if "/domains" in call[1]], cloudflare.domains, *cloudflare.calls)
    good = project.tag()

    with_domain(project)
    cloudflare.failures = [(records, None, taken)]
    result = project.deploy()
    fails("a deployment that fails after changing the version", result, f"{good} is running again")
    is_true("the previous one answers", project.says()["version"] == "two", project.says())
    is_true("and Wrangler said why", "belongs to somebody else" in result.stdout, result.stdout)
    # From there on, it does not answer about the deployments either.
    cloudflare.failures = [(records, lambda: cloudflare.failures.append(("/deployments", None, (400, 1, "No"))), taken)]
    fails("when nobody can know what is running", project.deploy(), "nobody knows which version is running")
    cloudflare.failures = []
    works("and the next one does not think that it is done", project.deploy(), "is running in")
    is_true("the one in the configuration takes the place of all the others", cloudflare.domains
            == {DOMAIN: "shop-images-develop"}, cloudflare.domains)

    project = Project(folder / "new")
    with_domain(project)
    project.cloudflare.failures = [(records, None, taken)]
    fails("the first time, when its domain cannot be changed", project.deploy(), "There is no previous version")
    project.cloudflare.failures = []
    works("launching it again does not think that it is done", project.deploy(), "is running in")
    is_true("the domain gets to it", project.cloudflare.domains == {DOMAIN: "shop-images-develop"})


def with_domain(project):
    configuration = (ROOT / "tests" / "worker" / "wrangler.jsonc").read_text()
    route = f'"develop": {{ "routes": [{{ "pattern": "{DOMAIN}", "custom_domain": true }}], '
    project.write(configuration.replace('"develop": { ', route), file="worker/wrangler.jsonc")


def a_secret_that_changed(folder):
    project = Project(folder)
    cloudflare, worker = project.cloudflare, "shop-images-develop"
    project.deploy()
    first = project.tag()
    cloudflare.change_secret(worker, "KEY", "old")
    project.write('export const version = "two";')
    works("a program with a secret", project.deploy())
    second = project.tag()
    is_true("a new version keeps it", cloudflare.running(worker)["secrets"] == {"KEY": "old"})
    works("going back to a version that had the same one", project.rollback(first), f"{first} is running again")
    is_true("it is the one with the secret, and not the one from before it", project.says()["version"] == "one"
            and cloudflare.running(worker)["secrets"] == {"KEY": "old"}, cloudflare.running(worker))
    project.deploy()
    second = project.tag()
    cloudflare.change_secret(worker, "KEY", "new")
    fails("one that had another", project.rollback(first), "A secret changed after " + first, "KEY", "old-secrets",
          "Nothing was changed.")
    is_true("nothing changed", project.says()["version"] == "two" and cloudflare.running(worker)["secrets"]["KEY"] == "new")
    fails("the version that is running, with its new secret, has its name", project.rollback(second), "already running")
    result = project.rollback(first, OLD_SECRETS="true")
    works("accepting it", result, "::warning::", f"{first} is running again")
    is_true("the old version, with the old secret", project.says()["version"] == "one"
            and cloudflare.running(worker)["secrets"]["KEY"] == "old")

    cloudflare.upload_by_hand(worker, b'export default { fetch: () => Response.json({ version: "by hand" }) };')
    works("what a person uploaded by hand is replaced", project.deploy(), "is running in")
    is_true("with the one of the repository", project.says()["version"] == "two", project.says())
    is_true("the record knows what was there", project.last()["previous"]["tag"] == ""
            and project.last()["previous"]["id"], project.last())


def what_gets_the_keys(folder):
    project = Project(folder)
    configuration = project.origin.folder / "worker" / "wrangler.jsonc"
    project.write(configuration.read_text().replace('"main"', '"build": { "command": "node says.js" },\n  "main"', 1),
                  file="worker/wrangler.jsonc")
    project.write("""const has = (name) => `${name} ${name in process.env}`;
console.log(`It says: ${["CLOUDFLARE_API_TOKEN", "GITHUB_TOKEN"].map(has).join(", ")}.`);""",
                  file="worker/says.js")
    result = project.deploy()
    said = [line.split("It says: ")[1] for line in result.stdout.splitlines() if "It says: " in line]
    is_true("nothing has a key until it is known that it builds, and the one of GitHub, never", said == [
        "CLOUDFLARE_API_TOKEN false, GITHUB_TOKEN false.",
        "CLOUDFLARE_API_TOKEN true, GITHUB_TOKEN false."], result.stdout)


def who_can_go_back(folder):
    project = Project(folder)
    for number in range(5):
        project.write(f'export const version = "{number}";')
        project.deploy()
    result = project.rollback("list")
    fails("only the last three, and the one that is there", result, "(running); ")
    is_true("there are four", result.stdout.splitlines()[-1].count("develop-") == 4, result.stdout)
    fails("a version that is too old", project.rollback(project.github.deployments[0]["payload"]["tag"]), "There is no")
    good = project.github.deployments[3]["payload"]["tag"]
    fails("from another branch", project.rollback(good, REF="refs/heads/master"), "is only launched from")
    fails("a key that is not valid", project.rollback(good, CLOUDFLARE_API_TOKEN="another"),
          "rejects CLOUDFLARE_API_TOKEN", "Nothing was changed.")
    # Any workflow of any branch can leave a record, and say that the program is another one.
    fake = {**project.github.deployments[4]["payload"], "worker": "another-program", "run": "999"}
    project.github.add("develop", fake)
    project.github.runs["999/attempts/1"] = {**project.github.runs["155/attempts/1"], "head_branch": "feature/x"}
    works("a record that no deployment left does not count", project.rollback(good), "in shop-images-develop")


def cancelled(folder):
    project = Project(folder)
    project.deploy()
    good = project.tag()
    project.write('export const version = "two";')
    with_domain(project)
    project.number += 1
    # Right after changing the version, and before its domain.
    reached = threading.Event()
    project.cloudflare.failures = [("/domains/records", lambda: (reached.set(), time.sleep(3)), (400, 1, "late"))]
    env = project.env("develop", CODE=str(project.checkout("develop")), VERSION="",
                      COMMIT=project.origin.head("develop"))
    running = subprocess.Popen([sys.executable, ROOT / "scripts" / "worker.py", "deploy"], text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1", **env})
    is_true("the new version got there", reached.wait(60) and project.says()["version"] == "two")
    started = time.monotonic()
    running.send_signal(signal.SIGINT)
    said, wrong = running.communicate(timeout=30)
    is_true("cancelling it puts the previous one again", running.returncode == 1 and not wrong
            and f"It was cancelled. {good} is running again." in said, said, wrong)
    is_true("before GitHub ends it by force", time.monotonic() - started < 5, time.monotonic() - started)
    is_true("and it answers", project.says()["version"] == "one")


CASES = (a_program, what_cannot_be_deployed, its_domain, a_secret_that_changed, what_gets_the_keys, who_can_go_back,
         cancelled)
if sys.argv[1:]:
    with tempfile.TemporaryDirectory() as temporary:
        next(case for case in CASES if case.__name__ == sys.argv[1])(pathlib.Path(temporary).resolve())
    report.finish()

# All of them at the same time: none uses what another one has.
running = [subprocess.Popen([sys.executable, __file__, case.__name__], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True) for case in CASES]
for case, process in zip(CASES, running):
    print(f"{case.__name__}\n{process.communicate()[0]}", end="", flush=True)
sys.exit(any(process.returncode for process in running))
