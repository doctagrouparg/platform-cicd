"""Runs what decides if a library can be published, and what leaves it waiting on npm.

The decisions use real Git repositories. The upload uses the real npm, with an invented registry and an invented GitHub
that says who it is. It needs an npm that can leave a version waiting: 11.15 or later.
"""
import base64
import http.server
import io
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile
import threading

from helpers import REPO, Origin, Report, rejected, script

WAITING = "0f8fad5b-d9cb-469f-a165-70867728950e"
LIBRARY = {"name": "shop-client", "version": "1.1.0", "repository": f"https://github.com/{REPO}.git"}
report = Report()


class FakeNpm(http.server.ThreadingHTTPServer):
    """The part of npm that is used, and how GitHub says which workflow is running."""

    def __init__(self):
        self.packages, self.failures, self.uploads = {"shop-client": ["1.0.0"]}, 0, []
        self.trusts = self.takes = True
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                name = self.path.split("?")[0].strip("/").replace("%2f", "/").replace("%2F", "/")
                if name == "who-am-i":
                    claims = base64.urlsafe_b64encode(b'{"repository_visibility": "private"}').decode()
                    return self.answer(200, {"value": f"e30.{claims}.signature"})
                if fake.failures:
                    fake.failures -= 1
                    return self.answer(503, {"error": "busy"})
                if name not in fake.packages:
                    return self.answer(404, {"error": "Not found"})
                return self.answer(200, {"name": name, "dist-tags": {}, "versions": {
                    version: {"name": name, "version": version} for version in fake.packages[name]}})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if "/oidc/token/exchange/" in self.path:
                    return self.answer(*(201, {"token": "short-lived"}) if fake.trusts else (404, {"message": "No"}))
                if not fake.takes:
                    return self.answer(409, {"error": "shop-client@1.1.0 is already staged"})
                fake.uploads.append((self.path, self.headers["Authorization"], json.loads(body)))
                return self.answer(201, {"stageId": WAITING})

            def do_PUT(self):
                fake.uploads.append((self.path, "published without waiting", None))
                return self.answer(200, {})

            def log_message(self, *_):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.env = {"NPM_CONFIG_REGISTRY": self.url, "RETRY_SECONDS": "0.01"}


npm = FakeNpm()


def text(**changes):
    return json.dumps({name: value for name, value in {**LIBRARY, **changes}.items() if value is not None})


print("-- what can be published")
with tempfile.TemporaryDirectory() as temporary:
    temporary = pathlib.Path(temporary)
    origin, clones = Origin(temporary / "origin", branches=("develop",)), iter(range(1000))
    origin.ticket("one", "package.json", text())
    release = origin.merge("develop", "master")
    origin.git("tag", "-a", "v1.1.0", "-m", "v1.1.0", release)

    def tagged(tag, start="master", **changes):
        """A tag over what is in a branch, with other data in its package.json."""
        origin.commit(start, "package.json", text(description=tag, **changes))
        origin.git("tag", tag, start)
        return tag

    def plan(tag="v1.1.0", branch=None, **env):
        """What actions/checkout leaves: the commit of the tag, and all the branches."""
        folder = origin.clone(temporary / f"clone-{next(clones)}")
        subprocess.run(["git", "-C", folder, "checkout", "--quiet", f"origin/{branch}" if branch else tag], check=True,
                       capture_output=True)
        output = temporary / "output"
        output.write_text("")
        result = script("publish_plan.py", {
            "REF": f"refs/heads/{branch}" if branch else f"refs/tags/{tag}", "DRY_RUN": "false", "PUBLIC": "true",
            "WORKING_DIRECTORY": ".", "REPO": REPO, "CODE": str(folder), "GITHUB_OUTPUT": str(output),
            **npm.env, **env})
        return result, output.read_text()

    def accepts(name, commit, *warnings, **case):
        result, output = plan(**case)
        found = re.findall(r"^::warning::(.*)$", result.stdout, re.MULTILINE)
        report.check(name, result.returncode == 0 and output == f"commit={commit}\n" and len(found) == len(warnings)
                     and all(part in line for part, line in zip(warnings, found)), result.stdout, result.stderr, output)

    def rejects(name, *reasons, **case):
        result, output = plan(**case)
        report.check(name, rejected(result) and all(reason in result.stdout for reason in reasons) and not output,
                     result.stdout, result.stderr, output)

    accepts("the tag of a version that is on master", release)
    npm.failures = 2
    accepts("npm fails twice, and then answers", release)
    npm.failures = 9
    rejects("npm does not answer: it is not taken as if there were no versions", "npm answered 503")
    npm.failures = 0

    rejects("a branch", "this run is on develop", branch="develop")
    accepts("a branch, to try it", origin.head("develop"), branch="develop", DRY_RUN="true")
    rejects("the tag says another version", "The tag is v1.2.0, and package.json says 1.1.9",
            tag=tagged("v1.2.0", version="1.1.9"))
    rejects("also to try it", "The tag is v1.2.0", tag="v1.2.0", DRY_RUN="true")
    for tag in ("1.3.0", "v1.3", "v1.3.0-beta.1", "vv1.3.0"):
        rejects(f"{tag} is not a version", "is not a version", tag=tagged(tag, version="1.3.0"))
    rejects("a tag that is only on develop", "The tag v1.4.0 is not on master",
            tag=tagged("v1.4.0", "develop", version="1.4.0"))
    rejects("a version that is already on npm", "1.0.0 is already on npm", tag=tagged("v1.0.0", version="1.0.0"))
    accepts("the same, to try it: it says so and goes on", origin.head("v1.0.0"), "already on npm", tag="v1.0.0",
            DRY_RUN="true")
    rejects("a package that is not on npm yet", "A person publishes the first version",
            tag=tagged("v2.0.0", name="shop-tax", version="2.0.0"))
    npm.packages["@shop/tax"] = ["1.0.0"]
    accepts("a package with the name of its owner", origin.head(tagged("v2.0.1", name="@shop/tax", version="2.0.1")),
            tag="v2.0.1")
    rejects("a private package", '"private": true', tag=tagged("v2.1.0", version="2.1.0", private=True))
    accepts("the same, to try it", origin.head("v2.1.0"), '"private": true', tag="v2.1.0", DRY_RUN="true")
    tagged("v2.2.0", version="2.2.0", repository=None)
    rejects("without its repository there is no certificate of origin", '"repository"', tag="v2.2.0")
    accepts("a private repository has no certificate", origin.head("v2.2.0"), tag="v2.2.0", PUBLIC="false")
    rejects("the repository of another project", '"repository"', tag=tagged(
        "v2.3.0", version="2.3.0", repository={"type": "git", "url": "git+https://github.com/other/shop-api.git"}))
    accepts("the repository as npm writes it", origin.head(tagged("v2.4.0", version="2.4.0", repository={
        "type": "git", "url": f"git+https://github.com/{REPO}.git"})), tag="v2.4.0")
    rejects("without a version", "does not have version", tag=tagged("v2.5.0", version=None))
    (origin.folder / "sdk").mkdir()
    tagged("v2.6.0", version="0.0.1")
    origin.commit("master", "sdk/package.json", text(version="2.7.0"))
    origin.git("tag", "v2.7.0", "master")
    accepts("a library in a folder", origin.head("v2.7.0"), tag="v2.7.0", WORKING_DIRECTORY="sdk")
    rejects("a folder without a library", "cannot be read", tag="v2.7.0", WORKING_DIRECTORY="other")

print("-- how it is left waiting")
with tempfile.TemporaryDirectory() as temporary:
    temporary = pathlib.Path(temporary)

    def publish(name="shop-client", private=None, version="1.1.0", path=None, **env):
        folder = pathlib.Path(tempfile.mkdtemp(dir=temporary))
        with tarfile.open(folder / "package.tgz", "w:gz") as package:
            manifest = text(name=name, version=version, private=private)
            for file, content in (("package.json", manifest), ("index.js", "x" * 2048)):
                member = tarfile.TarInfo(f"package/{file}")
                member.size = len(content)
                package.addfile(member, io.BytesIO(content.encode()))
        page = folder / "page.md"
        npm.uploads.clear()
        env = {"DRY_RUN": "false", "PUBLIC": "false", "HOME": str(temporary), "GITHUB_ACTIONS": "true",
               "ACTIONS_ID_TOKEN_REQUEST_URL": f"{npm.url}/who-am-i?run=1", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "run",
               "NPM_CONFIG_UPDATE_NOTIFIER": "false", "NPM_CONFIG_FETCH_RETRIES": "0",
               "GITHUB_STEP_SUMMARY": str(page), **npm.env, **env}
        if path:
            env["PATH"] = f"{path}:{os.environ['PATH']}"
        return script("publish.py", env, str(folder)), page.read_text() if page.exists() else ""

    result, page = publish()
    report.check("it is uploaded to wait, without any token of the project", result.returncode == 0
                 and [upload[:2] for upload in npm.uploads] == [("/-/stage/package/shop-client", "Bearer short-lived")],
                 result.stdout, result.stderr, npm.uploads)
    report.check("and it says how to approve it, and which files it has", f"npm stage approve {WAITING}" in page
                 and "index.js | 2.0 KB" in page and "waits for a person" in result.stdout, page, result.stdout)
    result, _ = publish("@shop/tax")
    report.check("another library uploads only its own", [upload[0].lower() for upload in npm.uploads]
                 == ["/-/stage/package/@shop%2ftax"], result.stdout, result.stderr, npm.uploads)
    result, page = publish(DRY_RUN="true")
    report.check("to try it, nothing is uploaded", result.returncode == 0 and not npm.uploads
                 and "nothing was uploaded" in page and "index.js" in page and "approve" not in page, result.stdout,
                 result.stderr, npm.uploads, page)
    result, _ = publish(version="1.0.0", DRY_RUN="true")
    report.check("a version that is already on npm can also be tried", result.returncode == 0 and not npm.uploads,
                 result.stdout, result.stderr)
    result, _ = publish(version="1.0.0")
    report.check("but it is not replaced", rejected(result, "previously published versions") and not npm.uploads,
                 result.stdout, result.stderr, npm.uploads)
    result, _ = publish(private=True, DRY_RUN="true")
    report.check("a private package can also be tried", result.returncode == 0 and not npm.uploads, result.stdout,
                 result.stderr)
    result, _ = publish(private=True)
    report.check("but npm does not take it", rejected(result, "marked as private") and not npm.uploads, result.stdout,
                 result.stderr, npm.uploads)
    npm.trusts = False
    result, _ = publish()
    report.check("npm does not trust this workflow", rejected(result, "requires you to be logged in")
                 and not npm.uploads, result.stdout, result.stderr, npm.uploads)
    npm.trusts, npm.takes = True, False
    result, page = publish()
    report.check("the same version is already waiting", rejected(result, "already staged") and not page, result.stdout,
                 result.stderr)

    # The certificate needs the real services, so here only what is asked for is seen.
    (temporary / "bin").mkdir()
    (temporary / "bin" / "npm").write_text('#!/bin/sh\necho "$@"\n')
    (temporary / "bin" / "npm").chmod(0o755)
    for public in ("true", "false"):
        result, _ = publish(path=temporary / "bin", PUBLIC=public)
        report.check(f"public: {public}, the certificate of origin is {'' if public == 'true' else 'not '}asked for",
                     ("--provenance" in result.stdout) == (public == "true") and "stage publish /" in result.stdout,
                     result.stdout, result.stderr)

report.finish()
