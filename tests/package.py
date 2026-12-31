"""Runs scripts/package.py over packages made here, as "pnpm pack" would leave them.

It needs Node.js 24 or later, with npm. No package has dependencies, so nothing is downloaded.
"""
import io
import json
import pathlib
import tarfile
import tempfile

from helpers import Report, rejected, script

LIBRARY = {"name": "shop-client", "version": "1.0.0", "type": "module",
           "exports": {".": {"types": "./dist/index.d.ts", "default": "./dist/index.js"}}}
FILES = {"dist/index.js": "export const sum = (a, b) => a + b;\n", "dist/index.d.ts": "export {};\n", "README.md": "",
         "LICENSE": ""}
ALLOWED = "dist/**/*.js\ndist/**/*.d.ts\n"
report = Report()


def check(allowed=ALLOWED, manifest=None, files=None, without=(), copies=1):
    content = {**FILES, **(files or {}), "package.json": json.dumps({**LIBRARY, **(manifest or {})})}
    with tempfile.TemporaryDirectory() as folder:
        for copy in range(copies):
            with tarfile.open(pathlib.Path(folder) / f"package-{copy}.tgz", "w:gz") as package:
                for name, text in content.items():
                    if name not in without:
                        member = tarfile.TarInfo(f"package/{name}")
                        member.size = len(text.encode())
                        package.addfile(member, io.BytesIO(text.encode()))
        return script("package.py", {"PACKAGE_FILES": allowed}, folder)


def accepts(name, *expected, **case):
    result = check(**case)
    report.check(name, result.returncode == 0 and all(text in result.stdout for text in expected), result.stdout,
                 result.stderr)


def rejects(name, *expected, **case):
    result = check(**case)
    reason = result.stdout.rstrip("\n").split("\n")[-1]
    report.check(name, rejected(result) and all(text in reason for text in expected), result.stdout, result.stderr)


accepts("a package with its files loads with import and with require", "shop-client loads with import",
        "shop-client loads with require")
accepts("the list can have empty lines, spaces and ./", allowed="\n  ./dist/index.js  \n\n./dist/index.d.ts\n")

# What is not in the list.
rejects("a .env, by its name", "not in package-files: .env.", files={".env": "KEY=1"})
rejects("a test, by its name", "not in package-files: dist/index.test.ts.", files={"dist/index.test.ts": ""})
rejects("every extra file is named", ".env, src/index.ts", files={".env": "", "src/index.ts": ""})
rejects("a .env inside of a folder that is allowed whole", "dist/.env", allowed="dist/**", files={"dist/.env": ""})
rejects("a hidden folder inside of it too", "dist/.cache/a.js", allowed="dist/**", files={"dist/.cache/a.js": ""})
accepts("a hidden file that is written whole", allowed="dist/**\ndist/.keep", files={"dist/.keep": ""})
rejects("* does not enter other folders", "dist/inside/a.js", allowed="dist/*.js\ndist/*.d.ts",
        files={"dist/inside/a.js": ""})
accepts("** enters all of them", files={"dist/inside/more/a.js": ""})
rejects("a point is a point, and not any letter", "dist/index_js", allowed="dist/index.js\ndist/index.d.ts",
        files={"dist/index_js": ""})
rejects("without a list, nothing is allowed", "dist/index.js", allowed=" ")

# Each library uses its own list.
OTHER = {"manifest": {"name": "shop-tax", "type": "commonjs", "exports": None, "main": "lib/tax"},
         "files": {"lib/tax.js": "exports.tax = 21;\n"}, "without": ("dist/index.js", "dist/index.d.ts")}
accepts("another library, with another list", "shop-tax loads with import", allowed="lib/*.js", **OTHER)
rejects("and not with the list of the first one", "lib/tax.js", **OTHER)

# What package.json promises.
rejects("the types are missing", "dist/index.d.ts", '"exports" of package.json', allowed="dist/**",
        without=("dist/index.d.ts",))
rejects("the types are missing, and only the list says it", "dist/**/*.d.ts, which is in package-files",
        manifest={"exports": "./dist/index.js"}, without=("dist/index.d.ts",))
for field, value in (("types", "dist/old.d.ts"), ("main", "./dist/old.js"), ("bin", {"shop": "dist/old.js"})):
    rejects(f"a file of \"{field}\" is missing", f'dist/old.{"d.ts" if field == "types" else "js"}', f'"{field}"',
            manifest={field: value})
rejects("a whole folder of \"exports\" is missing", "dist/parts/*.js",
        manifest={"exports": {".": "./dist/index.js", "./parts/*": "./dist/parts/*.js"}})
accepts("a folder of \"exports\" that is there", files={"dist/parts/a/b.js": ""},
        manifest={"exports": {".": "./dist/index.js", "./parts/*": "./dist/parts/*.js", "./parts/private/*": None}})

# How it loads.
rejects("a module that imports a file that is not there", "shop-client does not load with import", "with require",
        "ERR_MODULE_NOT_FOUND", files={"dist/index.js": 'import "./lost.js";\n'})
rejects("a dependency that package.json does not have", "Cannot find package 'left-out'",
        files={"dist/index.js": 'import "left-out";\n'})
rejects("only for import", "shop-client does not load with require",
        manifest={"exports": {".": {"import": "./dist/index.js"}}})
rejects("a second module that fails", "shop-client/admin does not load with import",
        files={"dist/admin.js": "throw new Error();"},
        manifest={"exports": {".": "./dist/index.js", "./admin": "./dist/admin.js"}})
accepts("styles and package.json are not modules", files={"dist/a.css": ""}, allowed=f"{ALLOWED}dist/*.css",
        manifest={"exports": {".": "./dist/index.js", "./a.css": "./dist/a.css", "./package.json": "./package.json"}})
accepts("a module that leaves something running", files={"dist/index.js": "setInterval(() => {}, 1000);\n"})
accepts("a program, without modules", manifest={"exports": None, "bin": "dist/index.js"})
rejects("nothing to load", "has nothing to load", manifest={"exports": None})
rejects("nothing was packed", "there are 0", copies=0)
rejects("there is another package in the folder", "there are 2", copies=2)

report.finish()
