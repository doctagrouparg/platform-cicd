"""Leaves a package waiting on npm. Nobody can install it until a person approves it with their second factor.

    publish.py <folder>    The folder where the package is, alone. It was built and checked by another job.

There is no token: npm trusts the workflow, and GitHub says which one this is.
"""
import re
import subprocess
import sys

from common import Rejected, run, setting, summary
from package import read


def upload(package, dry_run):
    """Gives the package to npm, and returns the number that it gets while it waits."""
    command = ["npm", "stage", "publish", str(package)]
    if setting("PUBLIC") == "true":
        # The certificate of origin. npm also adds it on its own but, if it cannot, it goes on without it in silence.
        command.append("--provenance")
    if dry_run:
        # With --force, npm also tries a version that it already has. The first job said so, as a warning.
        command += ["--dry-run", "--force"]
    done = subprocess.run(command, capture_output=True, text=True)
    print(done.stdout, done.stderr, sep="\n")
    if done.returncode:
        reasons = re.findall(r"^npm (?:error|ERR!) (?!code |A complete log|\s*$)(.*)$", done.stderr, re.MULTILINE)
        raise Rejected("npm did not take the package"
                       + (f": {' '.join(reason.strip() for reason in reasons[:4])}" if reasons else "."))
    waiting = re.search(r"staged with id ([0-9a-f-]{36})", done.stdout)
    return waiting[1] if waiting else ""


def main():
    package, manifest, files = read(sys.argv[1])
    dry_run = setting("DRY_RUN") == "true"
    name = f"{manifest['name']} {manifest['version']}"
    waiting = upload(package, dry_run)
    summary([
        ("Result", "It was a test: nothing was uploaded" if dry_run else "It waits for a person to approve it on npm"),
        ("To approve it", waiting and f"npm stage approve {waiting}"),
        ("Files", f"{len(files)}, {sum(files.values()) / 1024:.1f} KB"),
        *((file, f"{size / 1024:.1f} KB") for file, size in files.items()),
    ], name)
    print(f"OK: {name} " + ("was not uploaded, because it was a test." if dry_run
                            else f"waits for a person to approve it on npm, with the number {waiting}."))


if __name__ == "__main__":
    run(main)
