"""Runs the real script of the "secrets" job in ci.yml on repositories built for the test. Requires Docker."""
import os
import pathlib
import random
import string
import subprocess
import sys
import tempfile

from workflow_script import step_script

SCRIPT = step_script("Scan the code and its history for secrets")
# Built at run time: a realistic key written here would make this repository fail its own scan.
KEY = "ghp_" + "".join(random.Random(7).choices(string.ascii_letters + string.digits, k=36))


def git(folder, *args):
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "core.hooksPath=/dev/null",
         "-c", "commit.gpgsign=false", *args],
        cwd=folder, check=True, capture_output=True,
    )


def commit_file(folder, name, text):
    (folder / name).write_text(text, encoding="utf-8")
    git(folder, "add", ".")
    git(folder, "commit", "-m", f"add {name}")


def clean(folder):
    git(folder, "init")
    commit_file(folder, "a.txt", "hello\n")


def with_key(folder):
    clean(folder)
    commit_file(folder, "config.txt", f'token = "{KEY}"\n')


def deleted_key(folder):
    with_key(folder)
    git(folder, "rm", "config.txt")
    git(folder, "commit", "-m", "delete the key")


CASES = [
    ("clean repository", clean, True, "no leaks found"),
    ("key in the code", with_key, False, "config.txt"),
    ("deleted key that is still in the history", deleted_key, False, "config.txt"),
    ("git cannot read the repository", lambda folder: None, False, "could not be scanned"),
]

failures = 0
with tempfile.TemporaryDirectory() as base:
    for i, (name, build, expected, text) in enumerate(CASES):
        repo, temp = pathlib.Path(base, f"repo{i}"), pathlib.Path(base, f"temp{i}")
        repo.mkdir()
        temp.mkdir()
        build(repo)
        r = subprocess.run(
            ["bash", "-c", SCRIPT], capture_output=True, text=True,
            env={**os.environ, "GITHUB_WORKSPACE": str(repo.resolve()), "RUNNER_TEMP": str(temp)},
        )
        ok = (r.returncode == 0) == expected and text in r.stdout and KEY not in r.stdout + r.stderr
        failures += not ok
        print("ok  " if ok else "FAIL", name)
        if not ok:
            print(r.returncode, r.stdout.replace(KEY, "[NOT REDACTED]"), r.stderr.replace(KEY, "[NOT REDACTED]"))

print(f"{len(CASES) - failures} of {len(CASES)} cases passed")
sys.exit(1 if failures else 0)
