"""Runs scripts/pr_rules.py with cases that must pass and cases that must fail, on real Git repositories."""
import pathlib
import tempfile

from helpers import REPO, Origin, Report, rejected, script

report = Report()
TITLE = "feat(DP-12): add the API"
TICKET, RELEASE, HOTFIX = ["feature", "bugfix", "renovate", "dependabot"], "release/1.5.0", "hotfix"
HEADS = [
    "feature/DP-1-api", "bugfix/DP-2-total", "hotfix/DP-3-charge", "renovate/next", "dependabot/npm", "release/1.5.0",
    "develop", "staging", "master", "fix/DP-4-old", "docs/readme", "hotfix", "features/x",
]
# Which sources each target accepts. Every other combination has to be rejected.
ACCEPTED = {
    ("deployable", "develop"): [*TICKET, HOTFIX, "master"],
    ("deployable", RELEASE): ["bugfix", HOTFIX],
    ("deployable", "staging"): ["release", HOTFIX],
    ("deployable", "master"): ["release", HOTFIX],
    ("library", "develop"): [*TICKET, HOTFIX, "master"],
    ("library", RELEASE): [],
    ("library", "staging"): [],
    ("library", "master"): ["develop", HOTFIX],
    ("prototype", "develop"): TICKET,
    ("prototype", RELEASE): [],
    ("prototype", "staging"): [],
    ("prototype", "master"): [],
}


def launch(code, head, base, title=TITLE, repo_type="deployable", fork=False, commit=""):
    return script("pr_rules.py", {
        "REPO_TYPE": repo_type, "BASE": base, "HEAD": head, "TITLE": title, "CODE": str(code), "HEAD_COMMIT": commit,
        "REPO": REPO, "HEAD_REPO": "other/shop-api" if fork else REPO,
    }, folder=code)


def passes(result):
    return result.returncode == 0 and not result.stderr and "::error::" not in result.stdout


def story(folder):
    """v1.4.0 is published, 1.5.0 is being validated, and develop already has work for the next one."""
    origin = Origin(folder)
    origin.ticket("DP-1")
    origin.branch("release/1.4.0", "develop")
    origin.merge("release/1.4.0", "staging")
    origin.merge("release/1.4.0", "master")
    origin.git("tag", "v1.4.0", "master")
    origin.merge("master", "develop")
    origin.ticket("DP-2")
    origin.branch(RELEASE, "develop")
    origin.merge(RELEASE, "staging")
    origin.ticket("DP-5")
    return origin


def hotfix(origin, start="master"):
    origin.branch("hotfix/DP-3", start)
    origin.commit("hotfix/DP-3", "charge.txt")


# Each of these leaves a head branch ready, and returns it with the targets where it has to pass or be rejected.

def clean_hotfix(origin):
    hotfix(origin)
    return "hotfix/DP-3", ["develop", "staging", "master", RELEASE], None


def hotfix_already_in_develop(origin):
    hotfix(origin)
    origin.merge("hotfix/DP-3", "develop")
    origin.ticket("DP-6")
    return "hotfix/DP-3", ["staging", "master", RELEASE], None


def hotfix_corrected_after_testing(origin):
    hotfix(origin)
    origin.merge("hotfix/DP-3", "develop")
    origin.commit("hotfix/DP-3", "charge2.txt")
    return "hotfix/DP-3", ["develop", "staging", "master", RELEASE], None


def second_hotfix(origin):
    hotfix(origin)
    for target in ("develop", "master", "staging"):
        origin.merge("hotfix/DP-3", target)
    origin.branch("hotfix/DP-4", "master")
    origin.commit("hotfix/DP-4", "stock.txt")
    return "hotfix/DP-4", ["develop", "staging", "master", RELEASE], None


def hotfix_after_closing_the_version(origin):
    origin.merge(RELEASE, "master")
    origin.merge("master", "develop")
    hotfix(origin)
    return "hotfix/DP-3", ["develop", "staging", "master"], None


def update_branch_from_develop(origin):
    hotfix(origin)
    origin.merge("develop", "hotfix/DP-3")
    return "hotfix/DP-3", ["develop", "staging", "master", RELEASE], "brings work from develop"


def update_branch_from_the_release(origin):
    hotfix(origin)
    origin.merge(RELEASE, "hotfix/DP-3")
    return "hotfix/DP-3", ["master", RELEASE], "brings work from develop"


def update_branch_from_master(origin):
    hotfix(origin)
    origin.branch("hotfix/DP-4", "master")
    origin.commit("hotfix/DP-4", "stock.txt")
    origin.merge("hotfix/DP-4", "master")
    origin.merge("master", "hotfix/DP-3")
    return "hotfix/DP-3", ["master"], "a merge of another branch"


def hotfix_from_develop(origin):
    hotfix(origin, "develop")
    return "hotfix/DP-3", ["develop", "master"], "brings work from develop"


def hotfix_from_the_release(origin):
    hotfix(origin, RELEASE)
    return "hotfix/DP-3", ["master"], "brings work from develop"


def hotfix_that_copies_a_ticket_branch(origin):
    # The work of a ticket that was not merged yet: it is on nobody's history, but it comes with a merge.
    hotfix(origin)
    origin.branch("feature/DP-7", "develop")
    origin.commit("feature/DP-7", "DP-7.txt")
    origin.merge("feature/DP-7", "hotfix/DP-3")
    return "hotfix/DP-3", ["master"], "brings work from develop"


def correction_of_the_release(origin):
    origin.branch("bugfix/DP-8", RELEASE)
    origin.commit("bugfix/DP-8", "total.txt")
    return "bugfix/DP-8", [RELEASE], None


def correction_after_a_hotfix_in_the_release(origin):
    hotfix(origin)
    origin.merge("hotfix/DP-3", "develop")
    origin.merge("hotfix/DP-3", RELEASE)
    origin.branch("bugfix/DP-8", RELEASE)
    origin.commit("bugfix/DP-8", "total.txt")
    return "bugfix/DP-8", [RELEASE], None


def conflict_solved_for_the_release(origin):
    # The hotfix does not merge cleanly into the release: a bugfix/… branch from the release brings it.
    origin.branch("hotfix/DP-3", "master")
    origin.commit("hotfix/DP-3", "DP-1.txt", "corrected in production")
    origin.branch("bugfix/DP-9", RELEASE)
    origin.commit("bugfix/DP-9", "DP-1.txt", "changed by the release")
    origin.squash("bugfix/DP-9", RELEASE)
    origin.merge("hotfix/DP-3", "develop")
    origin.branch("bugfix/DP-3-conflict", RELEASE)
    origin.merge("hotfix/DP-3", "bugfix/DP-3-conflict", resolve=("DP-1.txt", "both"))
    return "bugfix/DP-3-conflict", [RELEASE], None


def conflict_solved_for_develop(origin):
    # This one leaves from develop, so it does have its work: it only goes there.
    origin.branch("hotfix/DP-3", "master")
    origin.commit("hotfix/DP-3", "DP-1.txt", "corrected in production")
    origin.ticket("DP-9", "DP-1.txt", "changed in develop")
    origin.branch("bugfix/DP-3-conflict", "develop")
    origin.merge("hotfix/DP-3", "bugfix/DP-3-conflict", resolve=("DP-1.txt", "both"))
    return "bugfix/DP-3-conflict", ["develop"], None


def correction_from_develop(origin):
    origin.branch("bugfix/DP-8", "develop")
    origin.commit("bugfix/DP-8", "total.txt")
    return "bugfix/DP-8", [RELEASE], "brings work from develop"


def correction_with_develop_merged(origin):
    correction_of_the_release(origin)
    origin.merge("develop", "bugfix/DP-8")
    return "bugfix/DP-8", [RELEASE], "brings work from develop"


CONTENT = [
    clean_hotfix, hotfix_already_in_develop, hotfix_corrected_after_testing, second_hotfix,
    hotfix_after_closing_the_version, correction_of_the_release, correction_after_a_hotfix_in_the_release,
    conflict_solved_for_the_release, conflict_solved_for_develop,
    update_branch_from_develop, update_branch_from_the_release, update_branch_from_master, hotfix_from_develop,
    hotfix_from_the_release, hotfix_that_copies_a_ticket_branch, correction_from_develop,
    correction_with_develop_merged,
]

with tempfile.TemporaryDirectory() as temporary:
    folder = pathlib.Path(temporary).resolve()
    base = story(folder / "origin")
    base.branch("hotfix/DP-3-charge", "master")
    base.branch("bugfix/DP-2-total", RELEASE)
    code = base.clone(folder / "code")

    for (repo_type, target), names in ACCEPTED.items():
        accepted = []
        for head in HEADS:
            result = launch(code, head, target, repo_type=repo_type, commit=base.head("master"))
            if passes(result):
                accepted.append(head)
            elif not rejected(result):
                report.check(f"{head} -> {target}", False, result.stdout, result.stderr)
        expected = [head for head in HEADS if head.split("/")[0] in names and head != "hotfix"]
        report.check(f"{repo_type}: {target} only accepts {' '.join(expected) or 'nothing'}", accepted == expected,
                     f"accepted {accepted}")

    for head, target, title, fork, repo_type, expected in [
        # Only the pull requests that can be squashed need a title with its type.
        ("feature/x", "develop", "add the API", False, "deployable", "The title must start with"),
        ("feature/x", "develop", "feat:missing space", False, "deployable", "The title must start with"),
        ("feature/x", "develop", "[feature/DP-12] feat: api", False, "deployable", "The title must start with"),
        ("feature/x", "develop", "feat: ", False, "deployable", "The title must start with"),
        ("hotfix/DP-3-charge", "develop", "Charge", False, "deployable", "The title must start with"),
        ("bugfix/DP-2-total", RELEASE, "correct the total", False, "deployable", "The title must start with"),
        ("bugfix/DP-2-total", RELEASE, "fix: correct the total", False, "deployable", None),
        ("feature/x", "develop", "feat!: remove the old API", False, "deployable", None),
        ("release/1.5.0", "staging", "Release 1.5.0", False, "deployable", None),
        ("release/1.5.0", "master", "Release 1.5.0", False, "deployable", None),
        ("hotfix/DP-3-charge", "master", "Charge", False, "deployable", None),
        ("master", "develop", "Close 1.5.0", False, "deployable", None),
        ("develop", "master", "Version 2.0.0", False, "library", None),
        # The old name of bugfix/….
        ("fix/DP-4", "develop", TITLE, False, "deployable", "fix/… is now called bugfix/…"),
        ("fix/DP-4", RELEASE, TITLE, False, "deployable", "fix/… is now called bugfix/…"),
        ("fix/DP-4", "develop", TITLE, False, "prototype", "fix/… is now called bugfix/…"),
        # A release is always X.Y.0.
        ("release/1.5.1", "staging", TITLE, False, "deployable", "It has to be release/X.Y.0"),
        ("release/1.5", "master", TITLE, False, "deployable", "It has to be release/X.Y.0"),
        ("release/v1.5.0", "staging", TITLE, False, "deployable", "It has to be release/X.Y.0"),
        ("release/01.5.0", "staging", TITLE, False, "deployable", "It has to be release/X.Y.0"),
        ("bugfix/DP-2-total", "release/1.5.1", TITLE, False, "deployable", "It has to be release/X.Y.0"),
        # Someone else's branch with the same name.
        ("feature/x", "develop", TITLE, True, "deployable", None),
        ("master", "develop", TITLE, True, "deployable", "comes from another repository"),
        ("release/1.5.0", "master", TITLE, True, "deployable", "comes from another repository"),
        ("hotfix/DP-3-charge", "master", TITLE, True, "deployable", "comes from another repository"),
        ("develop", "master", TITLE, True, "library", "comes from another repository"),
        # A branch that is not protected accepts anything.
        ("feature/b", "feature/a", "anything", False, "deployable", None),
        ("feature/x", "develop", TITLE, False, "other", "Unknown repository type"),
        # Attempts to run code, or to write workflow commands, through the title or the name of the branch.
        ("feature/x", "develop", 'feat: "; touch INJECTED; echo "', False, "deployable", None),
        ("feature/$(touch${IFS}INJECTED)", "develop", "feat: `touch INJECTED`", False, "deployable", None),
        ("x%0A::error::y", "develop", TITLE, False, "deployable", "x%250A::error::y"),
    ]:
        result = launch(code, head, target, title, repo_type, fork, commit=base.head("master"))
        ok = rejected(result, expected) if expected else passes(result)
        report.check(f"{'rejects' if expected else 'accepts'} {head} -> {target} | {title}{' (fork)' if fork else ''}",
                     ok, result.stdout, result.stderr)
    report.check("nothing was executed", not (code / "INJECTED").exists())

    for number, build in enumerate(CONTENT):
        origin = story(folder / f"origin{number}")
        head, targets, expected = build(origin)
        code = origin.clone(folder / f"code{number}")
        for target in targets:
            result = launch(code, head, target, commit=origin.head(head))
            ok = rejected(result, expected) if expected else passes(result)
            report.check(f"{'rejects' if expected else 'accepts'} {build.__name__.replace('_', ' ')} -> {target}", ok,
                         result.stdout, result.stderr)

    # Without the history it cannot be known what the branch brings, so it cannot pass.
    origin = story(folder / "shallow")
    head, _, _ = update_branch_from_develop(origin)
    code = origin.clone(folder / "shallow-code", "--depth=1", "--branch=hotfix/DP-3")
    result = launch(code, head, "master", commit=origin.head(head))
    report.check("rejects a hotfix whose history was not downloaded", rejected(result), result.stdout, result.stderr)

report.finish()
