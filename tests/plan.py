"""Runs scripts/plan.py and scripts/record.py through the whole life of several versions, against a GitHub API."""
import json
import pathlib
import subprocess
import sys
import tempfile

from helpers import OWNER, PLATFORM, ROOT, FakeGitHub, Origin, Report, rejected, script

report = Report()
BRANCH = {"develop": "develop", "staging": "staging", "production": "master"}
SECRETS = {name: "true" for name in (
    "DOKPLOY_URL", "DOKPLOY_API_KEY", "DOKPLOY_ENVIRONMENT_ID", "DOKPLOY_COMPOSE_ID")}
SHARED = f"{PLATFORM}/.github/workflows/deploy.yml@v2.0.0"


class Project:
    """A repository with its GitHub: it launches deployments the way deploy.yml does."""

    def __init__(self, folder):
        self.folder, self.origin, self.github, self.number = folder, Origin(folder / "origin"), FakeGitHub(), 150

    def plan(self, environment, version="", **changes):
        self.number += 1
        code = self.origin.clone(self.folder / f"code{self.number}")
        outputs = self.folder / f"outputs{self.number}"
        env = {
            **self.github.env, **SECRETS, "CODE": str(code), "GITHUB_OUTPUT": str(outputs),
            "ENVIRONMENT": environment, "VERSION": version, "EVENT": "workflow_dispatch",
            "REF": f"refs/heads/{BRANCH.get(environment, 'develop')}", "ACTOR": OWNER, "OWNER": OWNER, "DEPLOYERS": "",
            "COMMIT": self.origin.head(BRANCH.get(environment, "develop")), "PUBLISH_ONLY": "false", **changes,
        }
        result = script("plan.py", env)
        lines = outputs.read_text().splitlines() if outputs.exists() else []
        return result, dict(line.split("=", 1) for line in lines)

    def deploy(self, environment, version="", server="success", **run):
        """A whole run: the plan, a build and a server that always work, and the record."""
        result, plan = self.plan(environment, version)
        if result.returncode:
            return result, plan
        digest = f"sha256:{self.number:064x}"
        needs = {
            "plan": {"result": "success", "outputs": plan}, "checks": {"result": "success", "outputs": {}},
            "build": {"result": "success", "outputs": {"digest": digest, "execution": str(self.number)}},
            "deploy": {"result": server, "outputs": {}},
        }
        self.github.runs[f"{self.number}/attempts/1"] = {
            "event": "workflow_dispatch", "conclusion": server, "head_branch": BRANCH[environment],
            "head_sha": self.origin.head(BRANCH[environment]), "referenced_workflows": [{"path": SHARED}], **run,
        }
        recorded = self.record(environment, needs, version)
        if recorded.returncode:
            raise RuntimeError(recorded.stdout + recorded.stderr)
        return result, plan

    def record(self, environment, needs, version="", action="deploy", **changes):
        return script("record.py", {
            **self.github.env, "ACTION": action, "ENVIRONMENT": environment, "VERSION": version, "ACTOR": OWNER,
            "COMMIT": self.origin.head(BRANCH.get(environment, "develop")), "NEEDS": json.dumps(needs),
            "RUN_ID": str(self.number), "RUN_NUMBER": str(self.number), "RUN_ATTEMPT": "1",
            "GITHUB_STEP_SUMMARY": str(self.folder / "summary.md"), **changes,
        })

    # The moves of a version, one after the other.

    def release(self, number):
        self.origin.branch(f"release/{number}", "develop")
        self.origin.merge(f"release/{number}", "staging")

    def publish(self, number, source=None):
        self.origin.merge(source or f"release/{number}", "master")
        self.origin.git("tag", f"v{number}", "master")

    def hotfix(self, name, start="master", file=None, text=None):
        self.origin.branch(f"hotfix/{name}", start)
        self.origin.commit(f"hotfix/{name}", file or f"{name}.txt", text)
        return f"hotfix/{name}"


def accepts(name, outcome, version=None, commit=None):
    result, plan = outcome
    ok = (result.returncode == 0 and not result.stderr and version in (None, plan.get("version"))
          and commit in (None, plan.get("commit")))
    report.check(f"accepts {name}", ok, result.stdout, result.stderr, plan)


def rejects(name, outcome, text):
    report.check(f"rejects {name}", rejected(outcome[0], text), outcome[0].stdout, outcome[0].stderr)


def published(folder):
    """v1.4.0 went through the three environments, and its cycle was closed."""
    project = Project(folder)
    project.origin.ticket("DP-1")
    project.release("1.4.0")
    project.deploy("staging")
    project.publish("1.4.0")
    project.origin.merge("master", "develop")
    return project


def who_and_what(folder):
    project = published(folder)
    accepts("develop, from develop", project.plan("develop"), "", project.origin.head("develop"))
    rejects("an unknown environment", project.plan("qa"), 'Unknown environment "qa"')
    rejects("no environment", project.plan(""), "Unknown environment")
    for environment, branch in [("develop", "staging"), ("staging", "develop"), ("production", "develop"),
                                ("production", "staging"), ("develop", "feature/x"), ("staging", "release/1.5.0")]:
        rejects(f"{environment} from {branch}", project.plan(environment, REF=f"refs/heads/{branch}"),
                f"{environment} is only launched from the {BRANCH[environment]} branch")
    rejects("a tag called like the branch", project.plan("develop", REF="refs/tags/develop"), "is only launched from")
    rejects("a run that no person launched", project.plan("develop", EVENT="push"), "A person launches each deployment")
    rejects("a version in staging", project.plan("staging", "v1.4.0"), "The version is only for production")
    for version in ("", "1.4.0", "v1.4", "v1.4.0-rc1", "v01.4.0", "master", "v1.4.0\n::warning::x", "--upload-pack=x"):
        rejects(f"production with the version {version!r}", project.plan("production", version), "is not a version")
    rejects("a tag that does not exist", project.plan("production", "v9.0.0"), "The tag v9.0.0 does not exist")

    production = ("production", "v1.4.0")
    accepts("the owner, without a list", project.plan(*production))
    rejects("another person, without a list", project.plan(*production, ACTOR="other"), "other is not allowed")
    accepts("a person on the list", project.plan(*production, ACTOR="Other", DEPLOYERS="someone, @other"))
    rejects("the owner, if the list leaves them out", project.plan(*production, DEPLOYERS="other"), "is not allowed")
    accepts("another person in staging", project.plan("staging", ACTOR="other"))

    rejects("an environment without its secrets", project.plan("develop", DOKPLOY_URL="false", DOKPLOY_COMPOSE_ID=""),
            "The develop environment does not have DOKPLOY_URL, DOKPLOY_COMPOSE_ID.")
    accepts("only publishing, without secrets",
            project.plan("develop", PUBLISH_ONLY="true", **{name: "false" for name in SECRETS}))


def a_version(folder):
    project = published(folder)
    origin = project.origin
    accepts("v1.4.0, validated in staging", project.plan("production", "v1.4.0"), "1.4.0", origin.head("v1.4.0"))
    origin.ticket("DP-2")
    project.release("1.5.0")
    accepts("staging with an open release", project.plan("staging"), "1.5.0", origin.head("staging"))
    origin.ticket("DP-3")
    project.publish("1.5.0")
    rejects("a release that was never deployed to staging", project.plan("production", "v1.5.0"),
            "The content of v1.5.0 was never deployed successfully to Staging")
    project.deploy("staging", server="failure")
    rejects("a release whose deployment to staging failed", project.plan("production", "v1.5.0"),
            "was never deployed successfully")
    project.deploy("staging")
    accepts("a release that was deployed to staging", project.plan("production", "v1.5.0"), "1.5.0",
            origin.head("v1.5.0"))
    accepts("the previous version again", project.plan("production", "v1.4.0"), "1.4.0", origin.head("v1.4.0"))

    origin.git("tag", "v1.6.0", "develop")
    rejects("a tag that is not on master", project.plan("production", "v1.6.0"), "is not on master")


def corrections_while_validating(folder):
    project = published(folder)
    origin = project.origin
    origin.ticket("DP-2")
    project.release("1.5.0")
    project.deploy("staging")
    origin.branch("bugfix/DP-3", "release/1.5.0")
    origin.commit("bugfix/DP-3", "total.txt")
    origin.squash("bugfix/DP-3", "release/1.5.0")
    project.publish("1.5.0")
    rejects("a correction that did not go through staging again", project.plan("production", "v1.5.0"),
            "was never deployed successfully to Staging")
    origin.merge("release/1.5.0", "staging")
    accepts("staging after a correction", project.plan("staging"), "1.5.0")
    project.deploy("staging")
    accepts("the corrected release", project.plan("production", "v1.5.0"), "1.5.0")


def a_hotfix(folder):
    project = published(folder)
    origin = project.origin
    origin.ticket("DP-2")
    fix = project.hotfix("DP-3")
    project.publish("1.4.1", fix)
    rejects("a hotfix that did not reach develop", project.plan("production", "v1.4.1"),
            "was never deployed successfully to Development")
    project.deploy("develop")
    rejects("a hotfix, after deploying a develop without it", project.plan("production", "v1.4.1"),
            "was never deployed successfully to Development")
    origin.merge(fix, "develop")
    rejects("a hotfix that is in develop, but was not deployed", project.plan("production", "v1.4.1"),
            "was never deployed successfully to Development")
    project.deploy("develop", server="failure")
    rejects("a hotfix whose deployment to develop failed", project.plan("production", "v1.4.1"),
            "was never deployed successfully to Development")
    project.deploy("develop")
    accepts("a hotfix that was tested in develop", project.plan("production", "v1.4.1"), "1.4.1",
            origin.head("v1.4.1"))

    origin.merge(fix, "staging")
    accepts("staging with only the hotfix", project.plan("staging"), "1.4.1")
    second = project.hotfix("DP-4")
    origin.merge(second, "develop")
    project.publish("1.4.2", second)
    rejects("a second hotfix that was not tested", project.plan("production", "v1.4.2"), "(" + origin.head(second)[:7])
    project.deploy("develop")
    accepts("a second hotfix over the first", project.plan("production", "v1.4.2"), "1.4.2")

    origin.commit(second, "more.txt")
    origin.merge(second, "master")
    origin.git("tag", "v1.4.3", "master")
    rejects("a later commit of the same hotfix, not tested", project.plan("production", "v1.4.3"),
            "The correction in v1.4.3")


def a_hotfix_while_validating(folder):
    project = published(folder)
    origin = project.origin
    origin.ticket("DP-2")
    project.release("1.5.0")
    project.deploy("staging")
    fix = project.hotfix("DP-3")
    origin.merge(fix, "develop")
    project.deploy("develop")
    project.publish("1.4.1", fix)
    accepts("a hotfix during a validation", project.plan("production", "v1.4.1"), "1.4.1")
    origin.merge(fix, "staging")
    origin.merge(fix, "release/1.5.0")
    accepts("staging with the release and the hotfix", project.plan("staging"), "1.5.0")
    project.deploy("staging")
    project.publish("1.5.0")
    accepts("the release that carries the hotfix", project.plan("production", "v1.5.0"), "1.5.0")


def a_hotfix_with_conflicts(folder):
    project = published(folder)
    origin = project.origin
    origin.ticket("DP-2", "DP-1.txt", "changed in develop")
    fix = project.hotfix("DP-3", file="DP-1.txt", text="corrected in production")
    origin.branch("bugfix/DP-3-conflict", "develop")
    origin.merge(fix, "bugfix/DP-3-conflict", resolve=("DP-1.txt", "both"))
    project.publish("1.4.1", fix)
    before = origin.head("develop")
    origin.squash("bugfix/DP-3-conflict", "develop")
    project.deploy("develop")
    rejects("a conflict that entered develop with a squash", project.plan("production", "v1.4.1"),
            "with a merge commit")
    origin.git("reset", "--quiet", "--hard", before)
    origin.merge("bugfix/DP-3-conflict", "develop")
    project.deploy("develop")
    accepts("a conflict solved in a bugfix/… branch", project.plan("production", "v1.4.1"), "1.4.1")


def what_cannot_hide_under_a_hotfix(folder):
    project = published(folder)
    origin = project.origin
    origin.ticket("DP-2")
    project.release("1.5.0")
    project.publish("1.5.0")
    fix = project.hotfix("DP-3")
    origin.merge(fix, "develop")
    project.deploy("develop")
    project.publish("1.5.1", fix)
    rejects("a hotfix over a release that nobody validated", project.plan("production", "v1.5.1"),
            "v1.5.0 brings more than a hotfix")

    project = published(folder / "renamed")
    origin = project.origin
    origin.ticket("DP-2")
    origin.branch("release/1.5.0", "develop")
    project.publish("1.4.1", "release/1.5.0")
    origin.merge("master", "develop")
    project.deploy("develop")
    rejects("a release disguised as a PATCH", project.plan("production", "v1.4.1"), "v1.4.1 brings more than a hotfix")

    project = published(folder / "direct")
    project.origin.commit("master", "direct.txt")
    project.origin.git("tag", "v1.4.1", "master")
    rejects("a commit made on master", project.plan("production", "v1.4.1"), "is not the merge of a hotfix")


def the_version_in_staging(folder):
    project = Project(folder)
    rejects("staging without any release", project.plan("staging"), "staging has no version")
    project = published(folder / "renamed")
    origin = project.origin
    origin.ticket("DP-2")
    project.release("1.5.0")
    origin.branch("release/2.0.0", "release/1.5.0")
    accepts("a release that changed its number", project.plan("staging"), "2.0.0")
    origin.ticket("DP-3")
    origin.branch("bugfix/DP-4", "release/2.0.0")
    origin.commit("bugfix/DP-4", "total.txt")
    origin.squash("bugfix/DP-4", "release/2.0.0")
    origin.merge("release/2.0.0", "staging")
    accepts("the new number, after a correction", project.plan("staging"), "2.0.0")
    project.publish("2.0.0")
    origin.merge("master", "develop")
    project.release("2.10.0")
    accepts("2.10.0, which goes after 2.9.0", project.plan("staging"), "2.10.0")


def false_records(folder):
    """The content of v1.5.0 has records in staging, but none comes from a deployment."""
    project = published(folder)
    origin, github = project.origin, project.github
    origin.ticket("DP-2")
    project.release("1.5.0")
    project.publish("1.5.0")
    commit, plan = origin.head("staging"), ("production", "v1.5.0")
    good = {"schema": 1, "action": "deploy", "environment": "staging", "result": "success", "commit": commit,
            "run": "900", "attempt": "1"}
    first = "900/attempts/1"
    run = {"event": "workflow_dispatch", "conclusion": "success", "head_branch": "staging", "head_sha": commit,
           "referenced_workflows": [{"path": SHARED}]}
    never = "was never deployed successfully to Staging"

    for name, payload in [
        ("the record that GitHub makes for a job with an environment", {}),
        ("a payload that is only text", "deployed"), ("a record without its schema", {**good, "schema": None}),
        ("a rollback", {**good, "action": "rollback"}), ("a record that failed", {**good, "result": "failure"}),
        ("a record of develop", {**good, "environment": "develop"}),
        ("a record without a run", {**good, "run": ""}), ("a run that is not a number", {**good, "run": "../1"}),
        ("a run that was never there", {**good, "run": "901"}),
        ("a record without its attempt", {**good, "attempt": ""}),
        ("another attempt, that failed", {**good, "attempt": "2"}),
        ("a commit that is not in the repository", {**good, "commit": "0" * 40}),
    ]:
        github.runs.update({first: run, "900/attempts/2": {**run, "conclusion": "failure"}})
        github.deployments[1:] = []
        github.add("staging", payload)
        rejects(name, project.plan(*plan), never)

    for name, changes in [
        ("a run of another branch", {"head_branch": "feature/x"}), ("a run of another commit", {"head_sha": "1" * 40}),
        ("a run that no person launched", {"event": "push"}), ("a run that failed", {"conclusion": "failure"}),
        ("a run of the CI", {"referenced_workflows": [{"path": SHARED.replace("deploy.yml", "ci.yml")}]}),
        ("a run of someone else's workflow", {"referenced_workflows": [{"path": f"other/{SHARED}"}]}),
        ("a run without shared workflows", {"referenced_workflows": []}),
    ]:
        github.runs[first], github.deployments[1:] = {**run, **changes}, []
        github.add("staging", good)
        rejects(name, project.plan(*plan), never)

    # And the same data, when it is real.
    github.runs[first], github.deployments[1:] = run, []
    github.add("staging", good)
    accepts("a real record, though it was run again and failed", project.plan(*plan))
    github.deployments[1:] = []
    github.add("staging", json.dumps(good))
    accepts("a real record, with its payload as text", project.plan(*plan))
    del github.runs[first]
    rejects("a recent record whose run is not there", project.plan(*plan), never)
    github.deployments[1:] = []
    github.add("staging", good, days_ago=100)
    accepts("an old record, whose run GitHub already deleted", project.plan(*plan))

    # It is on the second page.
    for _ in range(130):
        github.add("staging", {})
    accepts("a record with 130 newer ones", project.plan(*plan))
    github.failures = 2
    accepts("a GitHub that fails twice", project.plan(*plan))
    github.failures = 99
    rejects("a GitHub that does not come back", project.plan(*plan), "GitHub answered 502")


def what_is_recorded(folder):
    project = published(folder)
    github, last = project.github, lambda: project.github.deployments[-1]
    first = last()["payload"]
    report.check("records who, what, when and from where", first == {
        "schema": 1, "action": "deploy", "environment": "staging", "result": "success", "failed_at": "",
        "version": "1.4.0", "commit": project.origin.head("staging"), "tree": project.origin.tree("staging"),
        "digest": f"sha256:{151:064x}", "image": "ghcr.io/owner/shop-api",
        "tag": f"staging-1.4.0-{project.origin.head('staging')[:7]}-151", "previous": {"tag": "", "digest": ""},
        "requested": "", "reason": "", "by": OWNER, "run": "151", "attempt": "1",
    }, json.dumps(first, indent=1))
    request = last()["request"]
    report.check("GitHub does not merge anything, nor ask for checks", request["auto_merge"] is False
                 and request["required_contexts"] == [] and request["ref"] == first["commit"], request)
    report.check("marks it as successful", github.statuses[-1][1]["state"] == "success"
                 and github.statuses[-1][1]["log_url"].endswith("/owner/shop-api/actions/runs/151/attempts/1"),
                 github.statuses[-1])

    project.origin.ticket("DP-2")
    project.release("1.5.0")
    project.deploy("staging", server="failure")
    failed = last()["payload"]
    report.check("records the ones that fail, and what was there before", failed["result"] == "failure"
                 and failed["failed_at"] == "deploy" and failed["version"] == "1.5.0"
                 and failed["previous"] == {"tag": first["tag"], "digest": first["digest"]}
                 and github.statuses[-1][1]["state"] == "failure", failed)

    skipped = {"result": "skipped", "outputs": None}
    needs = {"plan": {"result": "failure", "outputs": {}}, "checks": skipped, "build": skipped, "deploy": skipped}
    result = project.record("production", needs, "v9.0.0")
    data = last()["payload"]
    report.check("records the ones that are rejected at the start", result.returncode == 0
                 and (data["result"], data["failed_at"], data["requested"], data["commit"], data["tag"])
                 == ("failure", "plan", "v9.0.0", "", ""), result.stdout, result.stderr, data)
    needs["plan"]["result"] = "cancelled"
    project.record("develop", needs)
    report.check("records the ones that are cancelled", last()["payload"]["result"] == "cancelled", last())

    target = {"version": "1.4.0", "commit": first["commit"], "tree": first["tree"], "execution": "151",
              "digest": first["digest"], "previous": "1.5.0-abcdef0-152.2", "previous-digest": f"sha256:{152:064x}"}
    result = project.record("staging", {"rollback": {"result": "success", "outputs": target}}, "1.4.0", "rollback",
                            REASON="Orders | fail <b>since</b> `1.5.0`\n::error::x", ACTOR="other", RUN_ATTEMPT="2")
    data = last()["payload"]
    report.check("records a rollback with its reason", data["action"] == "rollback" and data["tag"] == first["tag"]
                 and data["previous"] == {"tag": "staging-1.5.0-abcdef0-152.2", "digest": f"sha256:{152:064x}"}
                 and data["reason"].startswith("Orders") and data["by"] == "other" and data["attempt"] == "2",
                 result.stdout, result.stderr, data)
    target.pop("previous")
    project.record("staging", {"rollback": {"result": "success", "outputs": target}}, "1.4.0", "rollback")
    report.check("records that the previous image was one that a person wrote by hand",
                 last()["payload"]["previous"] == {"tag": "", "digest": f"sha256:{152:064x}"}, last())
    page = (project.folder / "summary.md").read_text()
    report.check("what a person wrote does not change the page of the run",
                 r"Orders \| fail &lt;b&gt;since&lt;/b&gt; \`1.5.0\` ::error::x" in page, page[-900:])

    before = len(github.deployments)
    result = project.record("qa", {"plan": {"result": "failure", "outputs": {}}})
    report.check("does not create environments that do not exist", len(github.deployments) == before
                 and result.returncode == 0, result.stdout, result.stderr)


def a_worker(folder):
    """A program for Cloudflare Workers, in the same repository as an image: each one is validated on its own."""
    project = published(folder)
    origin, github = project.origin, project.github
    worker = {"FOLDER": "./worker/", "CLOUDFLARE_ACCOUNT_ID": "true", "CLOUDFLARE_API_TOKEN": "true",
              **{name: "" for name in SECRETS}}
    accepts("develop, without anything of Dokploy", project.plan("develop", **worker), "", origin.head("develop"))
    rejects("a Worker without its key", project.plan("develop", **{**worker, "CLOUDFLARE_API_TOKEN": "false"}),
            "The develop environment does not have CLOUDFLARE_API_TOKEN.")
    rejects("a Worker, when only the image was deployed to staging", project.plan("production", "v1.4.0", **worker),
            "The content of v1.4.0 was never deployed successfully to Staging")
    record = {**github.deployments[-1]["payload"], "folder": "worker", "worker": "shop-images-staging", "run": "900"}
    github.runs["900/attempts/1"] = github.runs["151/attempts/1"]
    github.add("staging", record)
    rejects("a Worker whose record comes from the deployment of an image", project.plan("production", "v1.4.0", **worker),
            "was never deployed successfully to Staging")
    github.runs["900/attempts/1"] = {**github.runs["151/attempts/1"], "referenced_workflows": [
        {"path": SHARED.replace("deploy.yml", "deploy-worker.yml")}]}
    accepts("a Worker that was deployed to staging", project.plan("production", "v1.4.0", **worker), "1.4.0")
    rejects("another Worker of the same repository", project.plan("production", "v1.4.0", **{**worker, "FOLDER": "other"}),
            "was never deployed successfully to Staging")
    github.deployments[:1] = []
    rejects("the image, when only the Worker was deployed to staging", project.plan("production", "v1.4.0"),
            "was never deployed successfully to Staging")


def what_the_next_jobs_get(folder):
    folder.mkdir()
    code = "import sys, common; common.output('name', sys.argv[1])"
    for value, accepted in [("1.5.0-bbcc002-153.2", True), (f"sha256:{'a' * 64}", True), ("", True),
                            ("staging-1.5.0-bbcc002-153", False), ("1.5.0\nother=1", False), ("sha256:a", False)]:
        file = folder / "outputs"
        file.write_text("")
        done = subprocess.run([sys.executable, "-c", code, value], cwd=ROOT / "scripts", capture_output=True, text=True,
                              env={"GITHUB_OUTPUT": str(file), "PYTHONDONTWRITEBYTECODE": "1"})
        report.check(f"{'passes' if accepted else 'does not pass'} {value!r}", (done.returncode == 0) == accepted
                     and file.read_text() == (f"name={value}\n" if accepted else ""), done.stderr, file.read_text())


with tempfile.TemporaryDirectory() as temporary:
    for case in (who_and_what, a_version, corrections_while_validating, a_hotfix, a_hotfix_while_validating,
                 a_hotfix_with_conflicts, what_cannot_hide_under_a_hotfix, the_version_in_staging, false_records,
                 what_is_recorded, a_worker, what_the_next_jobs_get):
        print(f"-- {case.__name__.replace('_', ' ')}")
        case(pathlib.Path(temporary).resolve() / case.__name__)
report.finish()
