"""What the scripts that run on GitHub Actions share: messages, names, Git and who can deploy."""
import os
import re
import subprocess
import sys

# Each environment is only deployed from its own branch.
BRANCHES = {"develop": "develop", "staging": "staging", "production": "master"}


class Rejected(Exception):
    """The run cannot go on. Whoever launched it reads this text."""


def run(main):
    """Runs a script. A rejection ends in red, with its reason and without a stack trace."""
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    try:
        main()
    except Rejected as reason:
        annotate("error", reason)
        sys.exit(1)


def annotate(level, text):
    """Shows a text on the page of the run, as an error or as a warning."""
    # Encoded, so that a branch or a title cannot add workflow commands of its own.
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{text}")


def setting(name, default=""):
    """Reads a value from the environment. An empty one counts as missing, as GitHub sends it that way."""
    return os.environ.get(name, "").strip() or default


def output(name, value):
    """Leaves a value for the next jobs.

    Only numbers and hashes go through here. GitHub drops, without failing, any output that contains
    the value of a secret, and a user called "staging" would be enough to lose the tag of the image. The name of
    a Worker can also go: the secrets that its workflow has are longer, or have a dot.
    """
    allowed = r"[a-z0-9_][a-z0-9_-]*" if name == "worker" else r"[0-9a-f.-]*|sha256:[0-9a-f]{64}"
    if not re.fullmatch(allowed, str(value)):
        raise ValueError(f"The output {name} is not a number or a hash.")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        file.write(f"{name}={value}\n")


def summary(rows, title):
    """Adds a table to the page of the run."""
    path = setting("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as file:
        file.write(f"### {cell(title)}\n\n| | |\n| --- | --- |\n")
        file.writelines(f"| {cell(name)} | {cell(value)} |\n" for name, value in rows if value)
        file.write("\n")


def cell(text):
    """Text that a person wrote, or that came from the server, shown as it is and not as Markdown."""
    text = " ".join(str(text).split())
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`*_{}\[\]()#+!|~@])", r"\\\1", text)


# Names. Every job works them out from the same data, instead of passing them to the next one.

def worker_folder():
    """Where the program for Cloudflare Workers is, always written in the same way. Without one, it is an image."""
    return os.path.normpath(setting("FOLDER")) if setting("FOLDER") else ""


def service_name(repository):
    return repository.split("/")[-1].lower()


def image_name(repository):
    return f"{setting('REGISTRY', 'ghcr.io')}/{repository.lower()}"


def image_tag(environment, version, commit, execution):
    """develop-aabb001-152, staging-1.5.0-bbcc002-153. A second attempt of the same run is 153.2."""
    return "-".join(part for part in (environment, version, commit[:7], execution) if part)


def execution():
    """The run, plus its attempt when it was run again. So a tag is never written twice."""
    number, attempt = setting("RUN_NUMBER"), setting("RUN_ATTEMPT", "1")
    return number if attempt == "1" else f"{number}.{attempt}"


def check_launch(environment):
    """Who launched the run, how, and from which branch.

    Every job that can touch a server repeats this check: GitHub lets anyone with write permission
    run a single job of an old run again, without going through the previous ones.
    """
    if environment not in BRANCHES:
        raise Rejected(f'Unknown environment "{environment}". Use develop, staging or production.')
    if setting("EVENT") != "workflow_dispatch":
        raise Rejected("A person launches each deployment, with Run workflow. This run started from "
                       f"{setting('EVENT') or 'an unknown event'}.")
    branch, ref = BRANCHES[environment], setting("REF")
    if ref != f"refs/heads/{branch}":
        raise Rejected(f"{environment} is only launched from the {branch} branch, and this run is on "
                       f"{ref.replace('refs/heads/', '').replace('refs/tags/', 'the tag ')}.")
    if environment == "production":
        # The person who launched this attempt, who may not be the one who launched the first.
        person, owner = setting("ACTOR"), setting("OWNER")
        allowed = [name.lstrip("@") for name in re.split(r"[\s,;]+", setting("DEPLOYERS")) if name.lstrip("@")]
        if person.lower() not in [name.lower() for name in allowed or [owner]]:
            raise Rejected(f"{person} is not allowed to deploy to production. The list is the "
                           "PRODUCTION_DEPLOYERS variable of the production environment, and without it "
                           "only the owner of the account can.")


class Repository:
    """Reads a Git repository. Every name goes in as a full reference or a hash, never as an option."""

    def __init__(self, folder):
        self.folder = folder

    def git(self, *arguments, accept=(0,)):
        result = subprocess.run(["git", "-C", self.folder, *arguments], capture_output=True, text=True)
        if result.returncode not in accept:
            raise RuntimeError(f"git {arguments[0]} failed: {result.stderr.strip()}")
        return result

    def commit(self, reference):
        """The commit of a branch, a tag or a hash, or None if it is not here."""
        found = self.git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{reference}^{{commit}}",
                         accept=(0, 1, 128))
        return found.stdout.strip() if found.returncode == 0 else None

    def branch(self, name):
        commit = self.commit(f"refs/remotes/origin/{name}")
        if not commit:
            raise Rejected(f"The {name} branch does not exist.")
        return commit

    def tree(self, commit):
        """The hash of the content. Two commits with the same files have the same one."""
        return self.git("rev-parse", "--verify", "--end-of-options", f"{commit}^{{tree}}").stdout.strip()

    def parents(self, commit):
        return self.git("rev-list", "--parents", "--max-count=1", commit).stdout.split()[1:]

    def contains(self, commit, other):
        """Whether other is part of the history of commit. A commit that is not here is not part of it."""
        if not self.commit(commit) or not self.commit(other):
            return False
        return self.git("merge-base", "--is-ancestor", other, commit, accept=(0, 1)).returncode == 0

    def brings(self, base, head):
        """What head adds to base: every commit, and which ones are merges."""
        lines = [line.split() for line in self.git("rev-list", "--parents", f"{base}..{head}").stdout.splitlines()]
        return [line[0] for line in lines], [line[0] for line in lines if len(line) > 2]

    def from_develop(self, base, head, develop):
        """Which of the commits that head adds to base are work from develop.

        Everything that enters develop leaves one commit on its first-parent line: the squash of a ticket
        or a merge. A hotfix that was already merged into develop is not a false alarm, because its own
        commits stay on the second parent.
        """
        line = set(self.git("rev-list", "--first-parent", develop, f"^{base}").stdout.split())
        return [commit for commit in self.brings(base, head)[0] if commit in line]
