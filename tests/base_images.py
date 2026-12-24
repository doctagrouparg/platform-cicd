"""Reads Dockerfiles as build.py does: which images are not pinned, and which variables they expect."""
import sys

from helpers import ROOT, Report

sys.path.insert(0, str(ROOT / "scripts"))
import dockerfile  # noqa: E402

DIGEST = "sha256:" + "a" * 64
NODE = f"node:24-alpine@{DIGEST}"

# Each Dockerfile, with what is not pinned in it: the line and the image.
IMAGES = {
    "a pinned image": (f"FROM {NODE}", []),
    "a pinned image without its tag": (f"FROM node@{DIGEST}", []),
    "a pinned image of another registry": (f"FROM registry.example:5000/a/b:1@{DIGEST}", []),
    "a pinned image for a platform": (f"FROM --platform=$BUILDPLATFORM {NODE}", []),
    "only a tag": ("FROM node:24-alpine", [(1, "node:24-alpine")]),
    "nothing but its name": ("FROM node", [(1, "node")]),
    "half a digest": (f"FROM node@{DIGEST[:-1]}", [(1, f"node@{DIGEST[:-1]}")]),
    "another kind of digest": ("FROM node@sha512:" + "a" * 128, [(1, "node@sha512:" + "a" * 128)]),
    "in lowercase, and with spaces": ("  from   node:24   as  base", [(1, "node:24")]),
    "after a comment": ("# FROM node:22\nFROM node:24", [(2, "node:24")]),
    "after a comment and an empty line": ("# FROM node:22\n\nFROM node:24", [(3, "node:24")]),
    "scratch, which is not an image": ("FROM scratch", []),

    # Stages.
    "a stage by its name": (f"FROM {NODE} AS Build\nFROM build\nCOPY --from=BUILD /a /b", []),
    "a stage by its number": (f"FROM {NODE}\nFROM {NODE}\nCOPY --from=0 /a /b", []),
    "a number without a stage": (f"FROM {NODE}\nCOPY --from=3 /a /b", [(2, "3")]),
    "only the second stage is loose": (f"FROM {NODE} AS build\nFROM nginx:1\nCOPY --from=build /a /b",
                                       [(2, "nginx:1")]),
    "a stage that is defined later": (f"FROM later\nFROM {NODE} AS later", [(1, "later")]),

    # Images that come in through another door.
    "COPY --from an image": (f"FROM {NODE}\nCOPY --chown=1:1 --from=golang:1 /a /b", [(2, "golang:1")]),
    "COPY --from a pinned image": (f"FROM {NODE}\nCOPY --from=golang:1@{DIGEST} /a /b", []),
    "RUN with the files of an image": (f"FROM {NODE}\nRUN --mount=type=bind,from=golang:1,target=/go go build",
                                       [(2, "golang:1")]),
    "RUN with the files of a stage": (f"FROM {NODE} AS deps\nFROM {NODE}\nRUN --mount=from=deps,target=/d ls", []),
    "RUN with a cache": (f"FROM {NODE}\nRUN --mount=type=cache,target=/root/.cache pnpm install --from=x", []),
    "ONBUILD": (f"FROM {NODE}\nONBUILD COPY --from=golang:1 /a /b", [(2, "golang:1")]),
    "the program that reads the Dockerfile": (f"# syntax=docker/dockerfile:1\nFROM {NODE}",
                                              [(1, "docker/dockerfile:1")]),
    "the same one, pinned": (f"# syntax=docker/dockerfile:1@{DIGEST}\nFROM {NODE}", []),
    "a comment that looks like it": (f"# A comment\n# syntax=docker/dockerfile:1\nFROM {NODE}", []),

    # Variables.
    "a pinned image in a variable": (f"ARG BASE={NODE}\nFROM $BASE", []),
    "a pinned image, with a part in a variable": (f"ARG V=24\nFROM node:${{V}}@{DIGEST}", []),
    "a loose image in a variable": ("ARG BASE=node:24\nFROM ${BASE}", [(2, "node:24")]),
    "a variable with a default in FROM": ("ARG BASE\nFROM ${BASE:-node:24}", [(2, "node:24")]),
    "a variable without a value": ("ARG BASE\nFROM $BASE", [(2, "$BASE")]),
    "a variable of a stage, which FROM does not see": (f"FROM {NODE}\nARG BASE={NODE}\nFROM $BASE", [(3, "$BASE")]),

    # Text that is not what it looks like.
    "FROM in several lines": ("FROM \\\n  # why\n\n  node:24 \\\n  AS base\nRUN ls", [(1, "node:24")]),
    "FROM inside a script": (f"FROM {NODE}\nRUN <<EOF\nFROM node:24\nEOF\nFROM nginx:1", [(5, "nginx:1")]),
    "FROM inside a file": (f"FROM {NODE}\nCOPY <<-'END' /a\n\tFROM node:24\n\tEND\nFROM nginx:1", [(5, "nginx:1")]),
    "FROM inside a command": (f"FROM {NODE}\nRUN echo '\\\nFROM node:24'", []),
    "another escape character": ("# escape=`\nFROM `\n  node:24", [(2, "node:24")]),
    "Windows line breaks": ("FROM node:24\r\nRUN ls\r\n", [(1, "node:24")]),
}

# Each Dockerfile, with its variables and whether they have a value of their own.
VARIABLES = {
    "with and without a value": ("ARG A\nARG B=1\nARG C=", {"A": False, "B": True, "C": True}),
    "several in a line, with quotes": ('ARG A B="x y" C', {"A": False, "B": True, "C": False}),
    "repeated in another stage": (f"FROM {NODE}\nARG A=1\nFROM {NODE}\nARG A", {"A": True}),
    "not the ones of ENV": (f"FROM {NODE}\nENV A=1\nRUN ARG=2", {}),
}

report = Report()
for name, (text, expected) in IMAGES.items():
    loose, _ = dockerfile.read(text)
    report.check(f"image: {name}", loose == expected, loose, expected)
for name, (text, expected) in VARIABLES.items():
    _, arguments = dockerfile.read(text)
    report.check(f"variable: {name}", arguments == expected, arguments, expected)
report.finish()
