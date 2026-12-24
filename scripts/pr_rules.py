"""Rejects a pull request that comes from the wrong branch, has a bad title or brings work that is not its own."""
import fnmatch
import os
import re

from common import Rejected, Repository, run, setting

TICKETS = ["feature/*", "bugfix/*", "renovate/*", "dependabot/*"]
# "release" stands for every release/X.Y.0 branch.
ACCEPTED = {
    "deployable": {
        "develop": [*TICKETS, "hotfix/*", "master"],
        "release": ["bugfix/*", "hotfix/*"],
        "staging": ["release/*", "hotfix/*"],
        "master": ["release/*", "hotfix/*"],
    },
    "library": {
        "develop": [*TICKETS, "hotfix/*", "master"],
        "master": ["develop", "hotfix/*"],
    },
    "prototype": {
        "develop": TICKETS,
    },
}
LONG_LIVED = ("develop", "staging", "master", "release/", "hotfix/")
RELEASE = re.compile(r"release/(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.0")
TITLE = re.compile(r"(feat|fix|refactor|test|docs|chore)(\([A-Za-z0-9._-]+\))?!?: [^ ].*")


def check_branches(repo_type, base, head, same_repository):
    """Returns whether the target is one of the protected branches."""
    if repo_type not in ACCEPTED:
        raise Rejected(f'Unknown repository type "{repo_type}". Use deployable, library or prototype.')
    target = "release" if base.startswith("release/") else base
    if target not in ("develop", "release", "staging", "master"):
        return False
    if target not in ACCEPTED[repo_type]:
        name = "release/… branches" if target == "release" else f"the {base} branch"
        raise Rejected(f"A {repo_type} repository does not use {name}.")

    for name in (base, head):
        if name.startswith("release/") and not RELEASE.fullmatch(name):
            raise Rejected(f'"{name}" is not a valid release. It has to be release/X.Y.0: '
                           "a PATCH version only comes from a hotfix/… branch.")

    accepted = ACCEPTED[repo_type][target]
    if not any(fnmatch.fnmatchcase(head, pattern) for pattern in accepted):
        renamed = " fix/… is now called bugfix/…: rename the branch." if head.startswith("fix/") else ""
        raise Rejected(f'{base} does not accept "{head}". Accepted: {" ".join(accepted)}.{renamed}')

    # A long-lived branch only counts if it belongs to this repository, not to a fork with the same name.
    if head.startswith(LONG_LIVED) and not same_repository:
        raise Rejected(f"The {head} branch comes from another repository.")
    return True


def check_title(base, head, title):
    """The squash merge turns the title into the commit message, and only these two accept squash."""
    if (base == "develop" and head != "master") or base.startswith("release/"):
        if not TITLE.fullmatch(title):
            raise Rejected("The title must start with feat, fix, refactor, test, docs or chore. "
                           "Example: feat(DP-12): add the API.")


def check_content(repository, base, head, head_commit):
    """A hotfix reaches master, and a correction reaches the release: neither can bring unapproved work along."""
    hotfix = head.startswith("hotfix/")
    if not hotfix and not (head.startswith("bugfix/") and base.startswith("release/")):
        return
    # A hotfix leaves from master, wherever it goes. A correction leaves from the release it returns to.
    origin = "master" if hotfix else base
    start, commit = repository.branch(origin), repository.commit(head_commit)
    if not commit:
        raise Rejected(f"The history of {head} could not be read.")

    merges = repository.brings(start, commit)[1] if hotfix else []
    foreign = repository.from_develop(start, commit, repository.branch("develop"))
    if merges or foreign:
        found = ", ".join(commit[:7] for commit in (foreign or merges)[:5])
        what = f"work from develop that is not in {origin}" if foreign else "a merge of another branch"
        raise Rejected(f"{head} brings {what}: {found}. It can only carry its own commits. Create it again from "
                       f"{origin}, with a cherry-pick of the correction, and never merge another branch into it: "
                       "that is what Update branch does. If it conflicts, solve it in a bugfix/… branch.")


def main():
    base, head = setting("BASE"), setting("HEAD")
    protected = check_branches(setting("REPO_TYPE"), base, head, setting("HEAD_REPO") == setting("REPO"))
    if not protected:
        print(f"OK: {base} is not a protected branch, so the source is not checked.")
        return
    check_title(base, head, os.environ.get("TITLE", ""))
    check_content(Repository(setting("CODE", ".")), base, head, setting("HEAD_COMMIT"))
    print(f"OK: {head} into {base}.")


if __name__ == "__main__":
    run(main)
