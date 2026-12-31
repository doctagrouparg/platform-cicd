"""Decides whether a version of a library can be published, before building anything."""
import json
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from common import Rejected, Repository, annotate, output, run, setting
from plan import VERSION


def read_manifest(folder):
    try:
        return json.loads((pathlib.Path(folder) / "package.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError) as error:
        raise Rejected(f"The package.json of the library cannot be read: {error}") from None


def check_tag(repository, commit, tag, version):
    if not (tag.startswith("v") and VERSION.fullmatch(tag[1:])):
        raise Rejected(f'"{tag}" is not a version. The tag to publish is like v1.5.0.')
    if tag != f"v{version}":
        raise Rejected(f"The tag is {tag}, and package.json says {version}. A tag is never moved: correct the "
                       "version, and publish the next one.")
    if not repository.contains(repository.branch("master"), commit):
        raise Rejected(f"The tag {tag} is not on master.")


def on_npm(name, attempts=4):
    """The versions of a package that are on npm, or None if it is not there.

    npm also looks, but if it gets no answer it goes on as if there were none.
    """
    registry = setting("NPM_CONFIG_REGISTRY", "https://registry.npmjs.org").rstrip("/")
    request = urllib.request.Request(f"{registry}/{urllib.parse.quote(name, safe='@')}", headers={
        "Accept": "application/vnd.npm.install-v1+json", "User-Agent": "platform-cicd"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                return list(json.load(answer)["versions"])
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code not in (429, 500, 502, 503, 504) or attempt == attempts:
                raise Rejected(f"npm answered {error.code} when asked for {name}.") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if attempt == attempts:
                raise Rejected(f"npm did not answer when asked for {name}: {error}") from None
        time.sleep(float(setting("RETRY_SECONDS", "3")) * attempt)


def obstacles(manifest):
    """Why npm would not take this version, or would take it badly."""
    name, version = manifest["name"], manifest["version"]
    if manifest.get("private"):
        yield 'package.json says "private": true, and npm does not publish it like that.'
    if setting("PUBLIC") == "true":
        # The certificate of origin says the repository, and npm compares it with this one.
        source = manifest.get("repository") or ""
        source = source.get("url", "") if isinstance(source, dict) else source
        if not re.search(rf"(^|[/:]){re.escape(setting('REPO'))}(\.git)?$", source):
            yield f'"repository" in package.json is not {setting("REPO")}, written the same way.'
    versions = on_npm(name)
    if versions is None:
        yield (f"{name} is not on npm. A person publishes the first version from a computer: npm only trusts a "
               "workflow for a package that already exists.")
    elif version in versions:
        yield f"{name} {version} is already on npm. A version is never replaced: publish the next one."


def main():
    repository, dry_run = Repository(setting("CODE", ".")), setting("DRY_RUN") == "true"
    manifest = read_manifest(pathlib.Path(repository.folder) / setting("WORKING_DIRECTORY", "."))
    absent = [field for field in ("name", "version") if not manifest.get(field)]
    if absent:
        raise Rejected(f"package.json does not have {' and '.join(absent)}.")

    commit, ref = repository.commit("HEAD"), setting("REF")
    if ref.startswith("refs/tags/"):
        check_tag(repository, commit, ref[len("refs/tags/"):], manifest["version"])
    elif not dry_run:
        raise Rejected("Only the tag of a version is published, and this run is on "
                       f"{ref.replace('refs/heads/', '')}. To try it without publishing, use dry-run: true.")

    found = list(obstacles(manifest))
    if found and not dry_run:
        raise Rejected("\n".join(found))
    for text in found:
        annotate("warning", f"It would not be published: {text}")
    output("commit", commit)
    print(f"OK: {manifest['name']} {manifest['version']}, commit {commit}.")


if __name__ == "__main__":
    run(main)
