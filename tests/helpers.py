"""What the tests share: real Git repositories, a GitHub API to talk to, and how each case is reported."""
import datetime
import http.server
import json
import os
import pathlib
import subprocess
import sys
import threading
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER, REPO, PLATFORM = "owner", "owner/shop-api", "owner/platform-cicd"


class Report:
    """Counts the cases and shows what happened in the ones that fail."""

    def __init__(self):
        self.total = self.failures = 0

    def check(self, name, ok, *details):
        self.total += 1
        self.failures += not ok
        print("ok  " if ok else "FAIL", name, flush=True)
        if not ok:
            print(*(f"      {line}" for detail in details for line in str(detail).splitlines()), sep="\n", flush=True)

    def finish(self):
        print(f"{self.total - self.failures} of {self.total} cases passed")
        sys.exit(1 if self.failures else 0)


def script(name, env, *arguments, folder=None):
    """Runs a script exactly as the workflow does: only with the variables it gets."""
    return subprocess.run([sys.executable, ROOT / "scripts" / name, *arguments], cwd=folder, capture_output=True,
                          text=True, env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1", **env})


def rejected(result, text=""):
    """A crash does not count as a rejection: it ends with a message, in a single line, and it is the right one."""
    last = result.stdout.rstrip("\n").split("\n")[-1]
    return result.returncode == 1 and last.startswith("::error::") and text in last and not result.stderr


class Origin:
    """A repository on GitHub, with its two ways of merging a pull request."""

    def __init__(self, folder, branches=("develop", "staging")):
        self.folder = pathlib.Path(folder)
        self.folder.mkdir(parents=True)
        self.git("init", "--quiet", "--initial-branch=master")
        self.git("commit", "--quiet", "--allow-empty", "-m", "first commit")
        for branch in branches:
            self.branch(branch, "master")

    def git(self, *arguments):
        options = {"user.name": "test", "user.email": "test@example.com", "core.hooksPath": "/dev/null",
                   "commit.gpgsign": "false", "tag.gpgsign": "false", "advice.detachedHead": "false"}
        settings = [part for name, value in options.items() for part in ("-c", f"{name}={value}")]
        done = subprocess.run(["git", *settings, *arguments], cwd=self.folder, capture_output=True, text=True,
                              env={**os.environ, "LC_ALL": "C"})
        if done.returncode:
            raise RuntimeError(f"git {' '.join(arguments)}: {done.stdout}{done.stderr}")
        return done.stdout.strip()

    def branch(self, name, start):
        self.git("branch", name, start)

    def commit(self, branch, file, text=None):
        self.git("checkout", "--quiet", branch)
        (self.folder / file).write_text(f"{text or file}\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", f"change {file}")
        return self.head("HEAD")

    def squash(self, source, target):
        """How a ticket enters develop: one commit, without its history."""
        self.git("checkout", "--quiet", target)
        self.git("merge", "--quiet", "--squash", source)
        self.git("commit", "--quiet", "-m", f"feat: {source}")
        return self.head(target)

    def merge(self, source, target, resolve=None):
        """A merge commit. If it conflicts, resolve says how the file ends."""
        self.git("checkout", "--quiet", target)
        try:
            self.git("merge", "--quiet", "--no-ff", "-m", f"Merge {source}", source)
        except RuntimeError:
            if not resolve:
                raise
            file, text = resolve
            (self.folder / file).write_text(f"{text}\n", encoding="utf-8")
            self.git("add", ".")
            self.git("commit", "--quiet", "-m", f"Merge {source}")
        return self.head(target)

    def ticket(self, name, file=None, text=None):
        """A whole ticket: its branch, its work and its squash in develop."""
        self.branch(f"feature/{name}", "develop")
        self.commit(f"feature/{name}", file or f"{name}.txt", text)
        return self.squash(f"feature/{name}", "develop")

    def head(self, reference):
        return self.git("rev-parse", f"{reference}^{{commit}}")

    def tree(self, reference):
        return self.git("rev-parse", f"{reference}^{{tree}}")

    def clone(self, folder, *options):
        """What actions/checkout leaves with fetch-depth: 0."""
        subprocess.run(["git", "clone", "--quiet", *options, self.folder.as_uri(), folder], check=True,
                       capture_output=True)
        return folder


class FakeGitHub:
    """The part of the GitHub API that the scripts use, with the same answers."""

    def __init__(self):
        self.deployments, self.statuses, self.runs, self.failures, self.calls = [], [], {}, 0, []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_call(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append((self.command, self.path))
                if fake.failures:
                    fake.failures -= 1
                    return self.answer(502, {"message": "Server Error"})
                if self.headers["Authorization"] != "Bearer token":
                    return self.answer(401, {"message": "Bad credentials"})
                url = urllib.parse.urlparse(self.path)
                path, query = url.path.replace(f"/repos/{REPO}/", "", 1), dict(urllib.parse.parse_qsl(url.query))
                return self.answer(*fake.respond(self.command, path, query, body))

            do_GET = do_POST = handle_call

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = {"GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}", "GITHUB_TOKEN": "token",
                    "REPO": REPO, "PLATFORM": PLATFORM, "RETRY_SECONDS": "0.01"}

    def respond(self, method, path, query, body):
        parts = path.split("/")
        if (method, path) == ("GET", "deployments"):
            found = [item for item in reversed(self.deployments) if item["environment"] == query["environment"]]
            size, page = int(query["per_page"]), int(query["page"])
            return 200, found[(page - 1) * size:page * size]
        if (method, path) == ("POST", "deployments"):
            return 201, self.add(body["environment"], body["payload"], body)
        if method == "POST" and len(parts) == 3 and parts[2] == "statuses":
            self.statuses.append((int(parts[1]), body))
            return 201, body
        if method == "GET" and parts[:2] == ["actions", "runs"] and "/".join(parts[2:]) in self.runs:
            return 200, self.runs["/".join(parts[2:])]
        return 404, {"message": "Not Found"}

    def add(self, environment, payload, body=None, days_ago=0):
        created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_ago)
        item = {"id": len(self.deployments) + 1, "environment": environment, "payload": payload, "request": body,
                "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ")}
        self.deployments.append(item)
        return item
