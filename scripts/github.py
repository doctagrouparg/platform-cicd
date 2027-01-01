"""The GitHub API: the record that every deployment leaves, and how to know that one is real."""
import datetime
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from common import BRANCHES, Rejected, setting

API_VERSION = "2026-03-10"
SCHEMA = 1
# GitHub deletes a run 90 days after it started. A record is created at the end of its run.
RUN_LIFETIME = datetime.timedelta(days=89)


class GitHub:
    def __init__(self):
        self.repository = setting("REPO")
        self.url = setting("GITHUB_API_URL", "https://api.github.com")
        self.token = setting("GITHUB_TOKEN")

    def call(self, method, path, body=None, attempts=4):
        """Returns the answer, or None if what was asked for does not exist."""
        request = urllib.request.Request(
            f"{self.url}/repos/{self.repository}/{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": API_VERSION, "User-Agent": "platform-cicd",
                     "Content-Type": "application/json"},
        )
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    return json.load(answer)
            except urllib.error.HTTPError as error:
                if error.code == 404 and method == "GET":
                    return None
                if error.code not in (429, 500, 502, 503, 504) or attempt == attempts:
                    detail = error.read(300).decode("utf-8", "replace")
                    raise Rejected(f"GitHub answered {error.code} to {method} {path.split('?')[0]}: {detail}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                if attempt == attempts:
                    raise Rejected(f"GitHub did not answer to {method} {path.split('?')[0]}: {error}") from None
            time.sleep(float(setting("RETRY_SECONDS", "3")) * attempt)

    # Records. GitHub calls them deployments. The result goes in the payload and not only in the status,
    # because GitHub keeps the previous statuses for 90 days, and a newer deployment marks them as inactive.

    def record(self, data, commit, state, description, log_url):
        """Leaves the record of an attempt. It is written once, when its result is already known."""
        created = self.call("POST", "deployments", {
            "ref": commit, "task": data["action"], "environment": data["environment"],
            "description": description[:140], "payload": {"schema": SCHEMA, **data},
            "production_environment": data["environment"] == "production",
            # Without these two, GitHub tries to merge the default branch and demands every check on the commit.
            "auto_merge": False, "required_contexts": [],
        })
        self.call("POST", f"deployments/{created['id']}/statuses",
                  {"state": state, "description": description[:140], "log_url": log_url})

    def records(self, environment, action=None, folder=""):
        """The successful records of an environment, from the newest to the oldest.

        A repository can have an image and programs for Workers, and each one is deployed on its own: folder says
        which one. A job that uses an environment can leave a record of its own, with an empty payload: it does not
        count.
        """
        page = 1
        while True:
            query = urllib.parse.urlencode({"environment": environment, "per_page": 100, "page": page})
            found = self.call("GET", f"deployments?{query}") or []
            for item in found:
                data = item.get("payload")
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except ValueError:
                        continue
                if (isinstance(data, dict) and data.get("schema") == SCHEMA and data.get("result") == "success"
                        and data.get("environment") == environment and action in (None, data.get("action"))
                        and (data.get("folder") or "") == folder):
                    yield {**data, "created_at": item["created_at"]}
            if len(found) < 100:
                return
            page += 1

    def is_real(self, record):
        """Whether the record comes from a deployment of that commit, and not from another workflow.

        Any workflow of any branch can create a record. What it cannot do is start a run from a protected
        branch: that is what is compared.
        """
        run_id, attempt = str(record.get("run", "")), str(record.get("attempt", ""))
        if not re.fullmatch(r"[0-9]+/[0-9]+", f"{run_id}/{attempt}"):
            return False
        # The attempt and not the run: if it is run again and fails, the first one was still good.
        run = self.call("GET", f"actions/runs/{run_id}/attempts/{attempt}")
        if run is None:
            created = datetime.datetime.strptime(record["created_at"], "%Y-%m-%dT%H:%M:%S%z")
            return datetime.datetime.now(datetime.timezone.utc) - created > RUN_LIFETIME
        workflow = "deploy-worker.yml" if record.get("folder") else "deploy.yml"
        shared = f"{setting('PLATFORM')}/.github/workflows/{workflow}@".lower()
        return (run["event"] == "workflow_dispatch" and run["conclusion"] == "success"
                and run["head_branch"] == BRANCHES[record["environment"]] and run["head_sha"] == record.get("commit")
                and any(used["path"].lower().startswith(shared) for used in run.get("referenced_workflows") or []))
