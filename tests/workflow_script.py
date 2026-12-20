"""Reads the real script of a step from ci.yml, so the tests run exactly what GitHub runs."""
import pathlib
import textwrap

ROOT = pathlib.Path(__file__).resolve().parent.parent


def step_script(name):
    lines = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8").splitlines()
    step = next(i for i, l in enumerate(lines) if l.strip() == f"- name: {name}")
    start = next(i for i in range(step + 1, len(lines)) if lines[i].strip() == "run: |") + 1
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        block.append(line)
    return textwrap.dedent("\n".join(block))
