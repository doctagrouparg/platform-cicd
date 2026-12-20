"""Runs the real script of the "pr-rules" job in ci.yml with cases that must pass and cases that must fail."""
import os
import subprocess
import sys

from workflow_script import ROOT, step_script

SCRIPT = step_script("Check branches and title")

PASS, FAIL = True, False
T = "feat(DP-12): add the API"
CASES = [
    # type, head, base, title, comes from a fork, expected
    ("deployable", "feature/DP-12-api", "develop", T, False, PASS),
    ("deployable", "fix/DP-13-total", "develop", "fix: correct the total", False, PASS),
    ("deployable", "renovate/next", "develop", "chore: bump next", False, PASS),
    ("deployable", "develop", "staging", "Version 4", False, PASS),
    ("deployable", "staging", "master", "Version 4", False, PASS),
    ("deployable", "hotfix/DP-20-charge", "master", "fix: charge", False, PASS),
    ("deployable", "master", "staging", "Bring the hotfix back", False, PASS),
    ("deployable", "master", "develop", "Bring the hotfix back", False, PASS),
    ("deployable", "feature/DP-2", "feature/DP-1", "anything", False, PASS),
    ("deployable", "feature/DP-12-api", "develop", T, True, PASS),
    ("library", "develop", "master", "Version 1.0.0", False, PASS),
    ("prototype", "feature/panel", "develop", "feat: panel", False, PASS),
    ("deployable", "feature/DP-12-api", "staging", T, False, FAIL),
    ("deployable", "feature/DP-12-api", "master", T, False, FAIL),
    ("deployable", "develop", "master", "Version 4", False, FAIL),
    ("deployable", "hotfix/DP-20-charge", "develop", "fix: charge", False, FAIL),
    ("deployable", "whatever", "develop", T, False, FAIL),
    ("deployable", "staging", "master", "Version 4", True, FAIL),
    ("deployable", "hotfix/x", "master", "fix: x", True, FAIL),
    ("deployable", "feature/DP-12-api", "develop", "add the API", False, FAIL),
    ("deployable", "feature/DP-12-api", "develop", "feat:missing space", False, FAIL),
    ("deployable", "feature/DP-12-api", "develop", "[feature/DP-12] feat: api", False, FAIL),
    ("library", "develop", "staging", "Version", False, FAIL),
    ("prototype", "develop", "master", "Version", False, FAIL),
    ("other", "feature/x", "develop", T, False, FAIL),
    # Attempts to run code through the title or the branch name.
    ("deployable", "feature/x", "develop", 'feat: "; touch INJECTED; echo "', False, PASS),
    ("deployable", "feature/$(touch${IFS}INJECTED)", "develop", "feat: `touch INJECTED`", False, PASS),
]

failures = 0
for repo_type, head, base, title, fork, expected in CASES:
    env = {
        "PATH": os.environ["PATH"], "REPO_TYPE": repo_type, "HEAD": head, "BASE": base, "TITLE": title,
        "REPO": "owner/repo", "HEAD_REPO": "other/repo" if fork else "owner/repo",
    }
    r = subprocess.run(["bash", "-c", SCRIPT], env=env, cwd=ROOT, capture_output=True, text=True)
    # A crash in the script does not count as a rejection: there has to be a message.
    passed = r.returncode == 0
    ok = passed == expected and not r.stderr and (passed or "::error::" in r.stdout)
    failures += not ok
    print("ok  " if ok else "FAIL", f"{repo_type}: {head} -> {base} | {title}{' (fork)' if fork else ''}")
    if not ok:
        print("     ", r.returncode, r.stdout.strip(), r.stderr.strip())

if (ROOT / "INJECTED").exists():
    sys.exit("Code from the title or the branch name was executed.")
print(f"{len(CASES) - failures} of {len(CASES)} cases passed")
sys.exit(1 if failures else 0)
