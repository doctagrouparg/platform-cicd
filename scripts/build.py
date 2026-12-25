"""Builds the image of an environment, and publishes it with a tag that is never written twice."""
import datetime
import json
import os
import pathlib
import subprocess
import tempfile

import dockerfile
from common import Rejected, execution, image_name, image_tag, output, run, setting, summary

# The server reads these to know where an image can run, and which version it is.
LABEL = "io.github.doctagrouparg.platform-cicd"


def warn(text):
    print(f"::warning::{text}")


def public_variables(arguments):
    """The NEXT_PUBLIC_ variables of the environment. They stay in the image, and anyone can read them."""
    defined = {name: value for name, value in json.loads(setting("VARIABLES", "{}")).items()
               if name.startswith("NEXT_PUBLIC_")}
    expected = {name: has_value for name, has_value in arguments.items() if name.startswith("NEXT_PUBLIC_")}
    missing = [name for name, has_value in expected.items() if name not in defined and not has_value]
    if missing:
        raise Rejected(f"The Dockerfile needs {', '.join(missing)}. Add it to the variables of the "
                       f"{setting('ENVIRONMENT')} environment.")
    for name in expected.keys() - defined.keys():
        warn(f"{name} is not in the variables of the environment: the value of the Dockerfile is used.")
    for name in defined.keys() - expected.keys():
        warn(f"The Dockerfile has no ARG {name}, so the image does not get its value.")
    return {name: defined[name] for name in sorted(expected.keys() & defined.keys())}


def main():
    environment, version, commit = setting("ENVIRONMENT"), setting("VERSION"), setting("COMMIT")
    context = pathlib.Path(setting("CODE", "."), setting("WORKING_DIRECTORY", "."))
    file = context / setting("DOCKERFILE", "Dockerfile")
    if not file.is_file():
        raise Rejected(f"There is no {setting('DOCKERFILE', 'Dockerfile')} in {setting('WORKING_DIRECTORY', '.')}.")

    loose, arguments = dockerfile.read(file.read_text(encoding="utf-8"))
    if loose:
        found = ", ".join(f"{image} (line {line})" for line, image in loose)
        raise Rejected(f"The Dockerfile uses images that can change: {found}. Pin each one by its digest, like "
                       "node:24-alpine@sha256:… To know it: docker buildx imagetools inspect node:24-alpine")
    variables = public_variables(arguments)

    image = image_name(setting("REPO"))
    tag = image_tag(environment, version, commit, execution())
    if "APP_VERSION" in arguments:
        # So that the program can say which one it is, for example in its logs.
        variables["APP_VERSION"] = tag
    if subprocess.run(["docker", "buildx", "imagetools", "inspect", f"{image}:{tag}"],
                      capture_output=True).returncode == 0:
        raise Rejected(f"{tag} already exists, and a tag is never written twice. Launch a new deployment.")

    source = f"{setting('GITHUB_SERVER_URL', 'https://github.com')}/{setting('REPO')}"
    labels = {
        "org.opencontainers.image.source": source, "org.opencontainers.image.revision": commit,
        "org.opencontainers.image.version": version, "org.opencontainers.image.ref.name": tag,
        "org.opencontainers.image.created": f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        f"{LABEL}.environment": environment, f"{LABEL}.tree": setting("TREE"),
        f"{LABEL}.run": f"{source}/actions/runs/{setting('RUN_ID')}",
    }
    with tempfile.TemporaryDirectory() as folder:
        details = pathlib.Path(folder, "details.json")
        # Without attestations, the digest is the one of the image and not the one of a list.
        built = subprocess.run([
            "docker", "buildx", "build", "--push", "--provenance=false", "--sbom=false", "--metadata-file", details,
            "--file", file, "--tag", f"{image}:{tag}", *(f"--label={name}={value}" for name, value in labels.items()),
            *(f"--build-arg={name}" for name in variables), context,
        ], env={**os.environ, **variables})
        if built.returncode:
            raise Rejected("The image was not built, so nothing was published. Docker says why, just above.")
        digest = json.loads(details.read_text(encoding="utf-8"))["containerimage.digest"]

    output("digest", digest)
    output("execution", execution())
    only_published = setting("PUBLISH_ONLY") == "true"
    summary([("Image", f"{image}:{tag}"), ("Digest", digest), ("Commit", commit), ("Content", setting("TREE")),
             ("Variables", ", ".join(variables))],
            "Image published. It was not deployed: publish-only is on" if only_published else "Image published")
    print(f"Published {image}:{tag} ({digest})." + (" It was NOT deployed." if only_published else ""))


if __name__ == "__main__":
    run(main)
