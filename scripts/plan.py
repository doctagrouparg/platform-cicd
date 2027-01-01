"""Decides whether a deployment can go on, and which commit it builds. Nothing is built before this."""
import re

from common import Rejected, Repository, check_launch, output, run, setting, worker_folder
from github import GitHub

VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SECRETS = ("DOKPLOY_URL", "DOKPLOY_API_KEY")
VARIABLES = ("DOKPLOY_ENVIRONMENT_ID", "DOKPLOY_COMPOSE_ID")
WORKER_SECRETS = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")


def check_version(environment, version):
    if environment != "production":
        if version:
            raise Rejected(f"The version is only for production. {environment} deploys the latest of its branch.")
    elif not (version.startswith("v") and VERSION.fullmatch(version[1:])):
        raise Rejected(f'"{version}" is not a version. Production needs the tag to deploy, like v1.5.0.')


def check_server(environment):
    """Better to know it now than after building. Of each one, only whether it has a value gets here."""
    if worker_folder():
        missing = [name for name in WORKER_SECRETS if setting(name) != "true"]
        if missing:
            raise Rejected(f"The {environment} environment does not have {' nor '.join(missing)}. Add them in Settings, "
                           "Environments, as secrets. The workflow of the project passes each one by its name.")
        return
    missing = [name for name in SECRETS + VARIABLES if setting(name) != "true"]
    if missing:
        raise Rejected(f"The {environment} environment does not have {', '.join(missing)}. Add them in Settings, "
                       f"Environments: {' and '.join(SECRETS)} are secrets, and deploy.yml passes each one by its "
                       "name. The other two are variables. A project that has no server yet uses publish-only: true.")


def check_production(repository, github, version):
    """Production only builds what was already tested: a release in Staging, and a hotfix in Development."""
    commit = repository.commit(f"refs/tags/{version}")
    if not commit:
        raise Rejected(f"The tag {version} does not exist.")
    if not repository.contains(repository.branch("master"), commit):
        raise Rejected(f"The tag {version} is not on master.")

    in_staging = list(github.records("staging", "deploy", worker_folder()))
    in_develop = list(github.records("develop", "deploy", worker_folder()))
    develop = repository.branch("develop")

    def validated(content):
        # The content is read from Git, and not from the record.
        return any(repository.commit(record["commit"]) and repository.tree(record["commit"]) == content
                   and github.is_real(record) for record in in_staging)

    def tested(correction):
        return any(repository.contains(record["commit"], correction) and github.is_real(record)
                   for record in in_develop)

    step = commit
    while not validated(repository.tree(step)):
        name = repository.git("tag", "--points-at", step, "--list", "v*").stdout.split() or [step[:7]]
        if version.endswith(".0"):
            raise Rejected(f"The content of {version} was never deployed successfully to Staging. Deploy Staging, "
                           "validate it and launch this again. If it was already validated, master has something "
                           "else: check what was merged into it after the release.")
        # A hotfix goes over a version that was validated. Each step down is one more hotfix.
        parents = repository.parents(step)
        if len(parents) != 2:
            raise Rejected(f"{name[0]} is not the merge of a hotfix, nor content that was deployed successfully to "
                           "Staging. The tag of a version goes on its merge commit in master.")
        previous, correction = parents
        if repository.brings(previous, correction)[1] or repository.from_develop(previous, correction, develop):
            raise Rejected(f"{name[0]} brings more than a hotfix, and its content was never deployed successfully to "
                           "Staging.")
        if not tested(correction):
            raise Rejected(f"The correction in {name[0]} ({correction[:7]}) was never deployed successfully to "
                           "Development. Merge the hotfix into develop with a merge commit, because a squash "
                           "loses track of it, deploy Development, test it and launch this again.")
        step = previous
    return commit


def staging_version(repository, commit):
    """The version that is in staging: the open release, or the last one with the hotfixes that came later.

    staging only receives merges of release/X.Y.0 and hotfix/… branches. What was merged belongs to the lowest
    version that contains it, because each version also has everything the previous ones had.
    """
    tips = []
    references = repository.git("for-each-ref", "--format=%(refname)", "refs/tags/v*", "refs/remotes/origin/release/")
    for reference in references.stdout.split():
        number = VERSION.fullmatch(re.sub(r"^refs/(tags/v|remotes/origin/release/)", "", reference))
        tip = repository.commit(reference)
        if number and tip:
            tips.append((tuple(map(int, number.groups())), tip, reference.startswith("refs/tags/")))

    def abandoned(number, tip):
        # Its work went on under a higher number, and this one was never published.
        return any(other > number and repository.contains(later, tip) for other, later, _ in tips)

    versions = sorted((number, tip) for number, tip, published in tips if published or not abandoned(number, tip))
    found = None
    merges = repository.git("rev-list", "--first-parent", "--merges", "--parents", commit)
    for line in merges.stdout.splitlines():
        merged = line.split()[2]
        number = next((number for number, tip in versions if repository.contains(tip, merged)), None)
        found = max(filter(None, (found, number)), default=None)
        if number and number[2] == 0:
            break
    if not found:
        raise Rejected("staging has no version: nothing from a release/X.Y.0 branch was merged into it.")
    return ".".join(map(str, found))


def main():
    environment, version = setting("ENVIRONMENT"), setting("VERSION")
    check_launch(environment)
    check_version(environment, version)
    if setting("PUBLISH_ONLY") != "true":
        check_server(environment)

    repository, commit = Repository(setting("CODE", ".")), setting("COMMIT")
    if environment == "production":
        commit, version = check_production(repository, GitHub(), version), version[1:]
    elif environment == "staging":
        version = staging_version(repository, commit)
    output("commit", commit)
    output("tree", repository.tree(commit))
    output("version", version)
    print(f"OK: {environment} builds {version or 'the latest of develop'}, commit {commit}.")


if __name__ == "__main__":
    run(main)
