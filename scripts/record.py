"""Leaves in GitHub the record of a deployment or a rollback, also when it failed, and shows it in the run."""
import json

from common import BRANCHES, image_name, image_tag, run, setting, summary
from github import GitHub

# In the order they run: the first one that did not end well is where it failed.
STAGES = {
    "plan": "the checks before building", "checks": "the checks of the code", "build": "the build of the image",
    "deploy": "the server", "rollback": "the server",
}


def main():
    environment, action = setting("ENVIRONMENT"), setting("ACTION")
    if environment not in BRANCHES:
        print(f'There is nothing to record: "{environment}" is not an environment.')
        return

    needs, found = json.loads(setting("NEEDS")), {}
    for job in needs.values():
        # A job that did not run has none.
        found.update(job.get("outputs") or {})
    failed = [name for name in STAGES if name in needs and needs[name]["result"] != "success"]
    cancelled = any(job["result"] == "cancelled" for job in needs.values())
    result = "success" if not failed else "cancelled" if cancelled else "failure"

    github = GitHub()
    if found.get("previous-digest"):
        # A person may have written that image by hand, and then its tag is not known.
        previous = {"tag": f"{environment}-{found['previous']}" if found.get("previous") else "",
                    "digest": found["previous-digest"]}
    else:
        # It did not get to know what was running: it is what was recorded last.
        last = next(github.records(environment), {})
        previous = {"tag": last.get("tag", ""), "digest": last.get("digest", "")}
    version, commit, digest = (found.get(name, "") for name in ("version", "commit", "digest"))
    data = {
        "action": action, "environment": environment, "result": result, "failed_at": (failed or [""])[0],
        "version": version, "commit": commit, "tree": found.get("tree", ""), "digest": digest,
        "image": image_name(setting("REPO")) if digest else "",
        "tag": image_tag(environment, version, commit, found["execution"]) if digest else "",
        "previous": previous, "requested": setting("VERSION"), "reason": setting("REASON")[:500],
        "by": setting("ACTOR"), "run": setting("RUN_ID"), "attempt": setting("RUN_ATTEMPT", "1"),
    }

    outcome = "done" if result == "success" else f"{result} in {STAGES[failed[0]]}"
    title = f"{'Rollback' if action == 'rollback' else 'Deployment'} to {environment}: {outcome}"
    summary([
        ("Version", version or data["requested"]), ("Commit", commit), ("Content", data["tree"]),
        ("Image", data["tag"]), ("Digest", digest), ("Reason", data["reason"]), ("Launched by", data["by"]),
        ("Before this", previous["tag"] or previous["digest"] or "nothing"),
    ], title)

    url = f"{setting('GITHUB_SERVER_URL', 'https://github.com')}/{setting('REPO')}/actions/runs/{data['run']}"
    # An attempt that was rejected at the start has no commit of its own: GitHub asks for one, and gets the branch's.
    github.record(data, commit or setting("COMMIT"), "success" if result == "success" else "failure",
                  f"{title}. {data['tag'] or data['requested']}", f"{url}/attempts/{data['attempt']}")
    print(f"Recorded. {title}.")


if __name__ == "__main__":
    run(main)
