"""Checks a package of npm before it is published: what it has inside, and that it loads in an empty project.

    package.py <folder>    The folder where "pnpm pack" left it, alone.
"""
import json
import pathlib
import posixpath
import re
import subprocess
import sys
import tarfile
import tempfile

from common import Rejected, run, setting

# npm adds these ones to every package, whatever the project says.
ALWAYS = re.compile(r"package\.json|(readme|licen[cs]e)(\.\w+)?", re.IGNORECASE)
LOAD = {
    "import": ["--input-type=module", "--eval", "await import(process.argv[1]); process.exit()"],
    "require": ["--input-type=commonjs", "--eval", "require(process.argv[1]); process.exit()"],
}


def covers(line, name):
    """Whether a line of the list allows a file: * is any name, and ** any folder.

    As in a terminal, neither of them includes what starts with a dot: a ".env" has to be written whole.
    """
    *folders, last = line.split("/")
    visible = r"(?!\.)[^/]+"
    found = "".join(f"(?:{visible}/)*" if part == "**" else f"{one_name(part)}/" for part in folders)
    found += f"(?:{visible}/)*{visible}" if last == "**" else one_name(last)
    return re.fullmatch(found, name) is not None


def one_name(part):
    return (r"(?!\.)" if part.startswith("*") else "") + re.escape(part).replace(r"\*", "[^/]*")


def paths(value):
    """Every path inside a field of package.json, which can have conditions inside of others."""
    if isinstance(value, str):
        return [value]
    inside = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [path for item in inside for path in paths(item)]


def is_there(field, path, files):
    path = posixpath.normpath(path)
    if field == "exports" and "*" in path:
        return any(re.fullmatch(re.escape(path).replace(r"\*", ".+"), name) for name in files)
    # Only in "main", Node.js completes the name.
    return any(path + end in files for end in (("", ".js", ".json", "/index.js") if field == "main" else ("",)))


def missing(manifest, files):
    """What package.json promises, and is not in the package."""
    for field in ("main", "module", "types", "typings", "bin", "exports"):
        for path in dict.fromkeys(paths(manifest.get(field))):
            if not is_there(field, path, files):
                yield f"{path}, which is in \"{field}\" of package.json"


def modules(manifest, files):
    """The names that another project can load."""
    name, exports = manifest["name"], manifest.get("exports")
    if exports is None:
        return [name] if manifest.get("main") or "index.js" in files else []
    if not isinstance(exports, dict) or not any(key.startswith(".") for key in exports):
        exports = {".": exports}
    return [name + key[1:] for key, value in exports.items()
            if "*" not in key and any(path.endswith((".js", ".mjs", ".cjs")) for path in paths(value))]


def check_content(manifest, files, allowed):
    extra = [name for name in files if not ALWAYS.fullmatch(name) and not any(covers(line, name) for line in allowed)]
    unused = [line for line in allowed if not any(covers(line, name) for name in files)]
    absent = [*missing(manifest, files), *(f"{line}, which is in package-files" for line in unused)]
    problems = []
    if extra:
        problems.append(f"The package has files that are not in package-files: {', '.join(extra)}.")
    if absent:
        problems.append(f"The package does not have: {'; '.join(absent)}.")
    if problems:
        raise Rejected("\n".join(problems))


def check_load(package, names):
    """Installs it as another project would, and loads each one of its modules."""
    version = subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as project:
        (pathlib.Path(project) / "package.json").write_text('{ "private": true }\n', encoding="utf-8")
        install = subprocess.run(["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", str(package)],
                                 cwd=project, capture_output=True, text=True)
        if install.returncode:
            print(install.stdout, install.stderr, sep="\n")
            raise Rejected(f"The package cannot be installed in an empty project, in Node.js {version}.")
        problems = []
        for name in names:
            for way, options in LOAD.items():
                loaded = subprocess.run(["node", *options, name], cwd=project, capture_output=True, text=True)
                if loaded.returncode:
                    print(loaded.stderr)
                    reason = re.search(r"^\w*Error\b.*$", loaded.stderr, re.MULTILINE)
                    problems.append(f"{name} does not load with {way} in Node.js {version}"
                                    + (f": {reason[0]}" if reason else "."))
                else:
                    print(f"{name} loads with {way} in Node.js {version}.")
        if problems:
            raise Rejected("\n".join(problems))


def read(folder):
    """The only package of a folder: its path, its package.json, and how many bytes each file has."""
    packages = list(pathlib.Path(folder).resolve().glob("*.tgz"))
    if len(packages) != 1:
        raise Rejected(f"There should be one package, and there are {len(packages)}.")
    with tarfile.open(packages[0]) as content:
        # Everything is inside of a folder, "package".
        inside = {member.name.split("/", 1)[1]: member for member in content if not member.isdir()}
        manifest = json.load(content.extractfile(inside["package.json"]))
    return packages[0], manifest, {name: inside[name].size for name in sorted(inside)}


def main():
    package, manifest, files = read(sys.argv[1])
    print(f"{manifest['name']} has {len(files)} files:", *files, sep="\n  ")

    allowed = [posixpath.normpath(line.strip()) for line in setting("PACKAGE_FILES").splitlines() if line.strip()]
    check_content(manifest, files, allowed)
    names = modules(manifest, files)
    if not names and not manifest.get("bin"):
        raise Rejected("The package has nothing to load: its package.json has no module in \"exports\" or in \"main\".")
    check_load(package, names)


if __name__ == "__main__":
    run(main)
