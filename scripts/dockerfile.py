"""Reads a Dockerfile to know what it downloads and which variables it expects."""
import re
import shlex

PINNED = re.compile(r".+@sha256:[0-9a-f]{64}")
HEREDOC = re.compile(r"<<-?\s*([\"']?)([A-Za-z_][A-Za-z0-9_]*)\1")
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")


def instructions(text):
    """Every instruction with its line number, once comments, line breaks and heredocs are solved."""
    lines = text.splitlines()
    escape = "\\"
    # Parser directives are comments, and they only count before anything else.
    for line in lines:
        directive = re.fullmatch(r"\s*#\s*([a-zA-Z]+)\s*=\s*(.+?)\s*", line)
        if not directive:
            break
        name, value = directive[1].lower(), directive[2]
        if name == "escape":
            escape = value
        if name == "syntax":
            yield lines.index(line) + 1, "SYNTAX", value

    position = 0
    while position < len(lines):
        start, whole = None, ""
        while position < len(lines):
            line = lines[position]
            position += 1
            if line.lstrip().startswith("#") or (whole and not line.strip()):
                continue
            start = start or position
            if line.rstrip().endswith(escape):
                whole += line.rstrip()[:-1] + " "
                continue
            whole += line
            break
        word, _, rest = whole.strip().partition(" ")
        if word.upper() == "ONBUILD":
            word, _, rest = rest.strip().partition(" ")
        if not word:
            continue
        if word.upper() in ("RUN", "COPY", "ADD"):
            # The text of a heredoc is not made of instructions.
            for _, end in HEREDOC.findall(rest):
                while position < len(lines) and lines[position].strip() != end:
                    position += 1
                position += 1
        yield start, word.upper(), rest.strip()


def words(text):
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def read(text):
    """Returns what is not pinned, as (line, image), and the ARG variables, with whether each has a value."""
    loose, arguments, stages, values = [], {}, set(), {}
    for line, name, rest in instructions(text):
        images = []
        if name == "SYNTAX":
            images = [rest]
        elif name == "ARG":
            for word in words(rest):
                variable, has_value, value = word.partition("=")
                arguments[variable] = arguments.get(variable, False) or bool(has_value)
                if not stages and has_value:
                    # Only the ones above the first FROM can be used in a FROM.
                    values[variable] = value
        elif name == "FROM":
            parts = [word for word in words(rest) if not word.startswith("--")]
            image = VARIABLE.sub(lambda m: values.get(m[1] or m[3], m[2] or ""), parts[0]) if parts else ""
            if image.lower() != "scratch" and image.lower() not in stages:
                images = [image or rest]
            stages.add(str(len([stage for stage in stages if stage.isdigit()])))
            if len(parts) == 3 and parts[1].upper() == "AS":
                stages.add(parts[2].lower())
        elif name in ("COPY", "ADD", "RUN"):
            for option in words(rest):
                if not option.startswith("--"):
                    break
                source = re.search(r"^--from=(.+)$|^--mount=(?:.*,)?from=([^,]+)", option)
                if source and (source[1] or source[2]).lower() not in stages:
                    images.append(source[1] or source[2])
        loose += [(line, image) for image in images if not PINNED.fullmatch(image)]
    return loose, arguments
