"""Checks what the linters do not: what each workflow gives to its scripts, and that the README can be copied.

It needs Docker, for actionlint.
"""
import ast
import pathlib
import re
import shutil
import subprocess
import tempfile

from helpers import ROOT, Report

# actionlint v1.7.12, the same one as in test.yml.
ACTIONLINT = "docker.io/rhysd/actionlint@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667"
FOLDER = ROOT / ".github" / "workflows"
# GitHub always gives the first ones, and only the tests change the others.
NOT_GIVEN = {"GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_API_URL", "GITHUB_SERVER_URL", "REGISTRY", "RETRY_SECONDS",
             "MINUTE", "NPM_CONFIG_REGISTRY", "CLOUDFLARE_API_BASE_URL"}
# The same script serves several workflows, and each one uses a part.
DOKPLOY = {"DOKPLOY_URL", "DOKPLOY_API_KEY", "DOKPLOY_ENVIRONMENT_ID", "DOKPLOY_COMPOSE_ID"}
OTHER_PART = {
    ("deploy.yml", "dokploy"): {"REASON"},
    ("rollback.yml", "dokploy"): {"COMMIT", "TREE", "EXECUTION", "IMAGE_DIGEST"},
    ("deploy.yml", "record"): {"REASON", "PLATFORM", "FOLDER"}, ("rollback.yml", "record"): {"PLATFORM", "FOLDER"},
    ("deploy.yml", "plan"): {"FOLDER", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"},
    ("deploy-worker.yml", "plan"): DOKPLOY | {"PUBLISH_ONLY"},
    ("deploy-worker.yml", "worker"): {"REASON", "OLD_SECRETS", "PLATFORM"},
    ("rollback-worker.yml", "worker"): {"CODE", "COMMIT", "RUN_ATTEMPT", "RUN_NUMBER"},
    ("deploy-worker.yml", "record"): {"REASON", "PLATFORM"}, ("rollback-worker.yml", "record"): {"PLATFORM"},
}
# Who can deploy depends on these. With github.actor, anyone could run again what someone else launched.
SOURCES = {
    "EVENT": "github.event_name", "REF": "github.ref", "ACTOR": "github.triggering_actor",
    "OWNER": "github.repository_owner", "DEPLOYERS": "vars.PRODUCTION_DEPLOYERS",
}
# The names that a script does not read one by one.
CONSTANTS = ("SECRETS", "VARIABLES", "WORKER_SECRETS")
report = Report()


def tree(module):
    return ast.parse((ROOT / "scripts" / f"{module}.py").read_text(encoding="utf-8"))


def read_in(node):
    """The names of the variables that a piece of code reads."""
    found = set()
    for call in ast.walk(node):
        name = getattr(getattr(call, "func", None), "id", None) or getattr(getattr(call, "func", None), "attr", None)
        if isinstance(call, ast.Call) and name in ("setting", "get") and isinstance(call.args[0], ast.Constant):
            found |= {call.args[0].value} & {str(call.args[0].value).upper()}
        if isinstance(call, ast.Assign) and call.targets[0].__dict__.get("id") in CONSTANTS:
            found |= {item.value for item in call.value.elts}
    return found


def variables(script):
    """What a script reads, by itself and through what it imports from the other modules."""
    found = read_in(tree(script))
    for node in ast.walk(tree(script)):
        if isinstance(node, ast.ImportFrom) and node.module in ("common", "github"):
            names = {alias.name for alias in node.names}
            for part in tree(node.module).body:
                if getattr(part, "name", None) in names:
                    found |= read_in(part)
    return found


def steps(text):
    """The variables and the script of each step."""
    for step in re.findall(r"^      - name: .*\n((?: {8}.*\n|\n)*)", text, re.MULTILINE):
        env = re.search(r"^ {8}env:\n((?: {10}.*\n)+)", step, re.MULTILINE)
        script = re.search(r"^ {8}run:(.*\n(?: {10}.*\n|\n)*)", step, re.MULTILINE)
        yield set(re.findall(r"^ {10}([A-Z_]+):", env[1] if env else "", re.MULTILINE)), script[1] if script else ""


def permissions(text):
    """The most that any job of a workflow asks for. The one that calls it has to give the same."""
    found = {}
    for name, level in re.findall(r"^ +(contents|packages|deployments|actions|id-token): (read|write)$", text, re.MULTILINE):
        found[name] = max(level, found.get(name, ""))
    return found


for file in sorted(FOLDER.glob("*.yml")):
    text = file.read_text(encoding="utf-8")
    scripts = [script for _, script in steps(text) if script]
    report.check(f"{file.name}: no script has an expression pasted in it", "${{" not in "".join(scripts)
                 and len(scripts) == len(re.findall(r"^ {8}run:", text, re.MULTILINE)), *scripts)
    loose = [line.strip() for line in text.splitlines() if re.search(r"^\s*(- )?uses:", line)
             and not re.search(r"uses: (\./\.github/workflows/[\w-]+\.yml|[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+)$", line)]
    report.check(f"{file.name}: every action is pinned by its SHA, and says its version", not loose, *loose)
    report.check(f"{file.name}: no checkout leaves its credentials",
                 text.count("uses: actions/checkout@") == text.count("persist-credentials: false"))
    report.check(f"{file.name}: GitHub leaves no record of its own for an environment",
                 len(re.findall(r"^    environment:", text, re.MULTILINE))
                 == len(re.findall(r"^      deployment: false$", text, re.MULTILINE)))
    wrong = [line for line in re.findall(rf"^ {{10}}((?:{'|'.join(SOURCES)}): .*)$", text, re.MULTILINE)
             if line != "{}: ${{{{ {} }}}}".format(line.split(":")[0], SOURCES[line.split(":")[0]])]
    report.check(f"{file.name}: who launched it, and from where, is what GitHub says", not wrong, *wrong)
    for given, run in steps(text):
        for script in re.findall(r"scripts/(\w+)\.py", run):
            expected = variables(script) - NOT_GIVEN - OTHER_PART.get((file.name, script), set())
            report.check(f"{file.name}: {script}.py gets what it reads, and nothing else", given == expected,
                         f"missing: {sorted(expected - given)}", f"not read: {sorted(given - expected)}")

readme = (ROOT / "README.md").read_text(encoding="utf-8")
examples = dict(re.findall(r"`\.github/workflows/([\w-]+\.yml)`:\n\n```yaml\n(.*?)```", readme, re.DOTALL))
report.check("the README has the six files", sorted(examples) == [
    "ci.yml", "deploy-worker.yml", "deploy.yml", "publish.yml", "rollback-worker.yml", "rollback.yml"], examples)
versions = set(re.findall(r"platform-cicd/\.github/workflows/[\w-]+\.yml@(\S+)", readme))
report.check("all of them use the same version", len(versions) == 1 and re.fullmatch(r"v\d+\.\d+\.\d+", *versions),
             versions)
with tempfile.TemporaryDirectory() as temporary:
    # As if they were in the same repository, so actionlint compares what they pass with what each one expects.
    project = pathlib.Path(temporary).resolve() / ".github"
    # actionlint runs with a user of its own.
    project.parent.chmod(0o755)
    shutil.copytree(ROOT / ".github", project)
    (project.parent / ".git").mkdir()
    for name, text in examples.items():
        # Nobody else compares these two, and without them nothing starts, or a secret arrives empty.
        shared = (FOLDER / name).read_text(encoding="utf-8")
        report.check(f"{name} gives the permissions that the shared workflow asks for",
                     permissions(text) == permissions(shared), permissions(text), permissions(shared))
        report.check(f"{name} passes every secret", re.findall(r"^ +(\w+): \$\{\{ secrets\.\1 }}$", text, re.MULTILINE)
                     == re.findall(r"^ {6}((?:DOKPLOY|CLOUDFLARE)_\w+):$", shared, re.MULTILINE), text)
        text, count = re.subn(r"uses: \S+/platform-cicd/(\S+)@\S+", r"uses: ./\1", text)
        report.check(f"{name} calls the shared workflow with its name", count == 1 and f"workflows/{name}" in text,
                     text)
        (project / "workflows" / f"example-{name}").write_text(text, encoding="utf-8")
    lint = subprocess.run(["docker", "run", "--rm", "--network=none", f"--volume={project.parent}:/repo:ro",
                           "--workdir=/repo", ACTIONLINT, "-no-color"], capture_output=True, text=True)
    report.check("and they are valid", lint.returncode == 0, lint.stdout, lint.stderr)
    turns = [re.search(r"^concurrency:\n(?: .*\n)+", text, re.MULTILINE)[0]
             for name, text in examples.items() if name not in ("ci.yml", "publish.yml")]
    report.check("a deployment and a rollback wait for each other", len(turns) == 4 and len(set(turns)) == 1
                 and "queue: max" in turns[0] and "inputs.environment" in turns[0], *turns)

report.finish()
