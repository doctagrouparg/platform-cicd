"""Sends an order to the server of an environment, and waits until it is done: deploy a version or go back to one."""
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time

from common import Rejected, check_launch, image_name, output, project_name, run, service_name, setting, summary

# Where server/install.py leaves the program that deploys.
PROGRAM = "/usr/local/lib/platform-cicd/receiver.py"
# What ssh says, and what it means. The message of ssh is not shown: it has the address of the server.
FATAL = {
    r"host key|HOST IDENTIFICATION": "The server is not the one in VPS_KNOWN_HOSTS, so nothing was sent. If it was "
                                     "replaced on purpose, update that secret. If not, find out why first",
    # With half a key, ssh says this and also what comes next: the reason goes first.
    r"Load key|invalid format|error in libcrypto": "VPS_SSH_KEY is not a complete private key without a passphrase",
    r"Permission denied|Too many authentication failures": "The server does not accept VPS_SSH_KEY for VPS_USER",
}


class Server:
    """The connection. It only accepts the identity in VPS_KNOWN_HOSTS, and it does not forward anything."""

    def __init__(self, folder, project, environment):
        host, user, port = setting("VPS_HOST"), setting("VPS_USER"), setting("VPS_PORT", "22")
        key, known = setting("VPS_SSH_KEY"), setting("VPS_KNOWN_HOSTS")
        if not (host and user and key and known):
            raise Rejected("VPS_HOST, VPS_USER, VPS_SSH_KEY or VPS_KNOWN_HOSTS did not get here.")
        files = {}
        for name, text in (("key", key), ("known_hosts", known)):
            files[name] = pathlib.Path(folder, name)
            with open(os.open(files[name], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                # A secret pasted from Windows, or without its last line break, is still the same key.
                file.write(text.replace("\r", "") + "\n")
        options = {
            "BatchMode": "yes", "StrictHostKeyChecking": "yes", "UserKnownHostsFile": files["known_hosts"],
            "GlobalKnownHostsFile": "/dev/null", "IdentityFile": files["key"], "IdentitiesOnly": "yes",
            "IdentityAgent": "none", "ClearAllForwardings": "yes", "ConnectTimeout": "15",
            "ServerAliveInterval": "15", "ServerAliveCountMax": "4",
        }
        self.command = ["ssh", "-F", "/dev/null", "-T", "-p", port, "-l", user,
                        *(part for name, value in options.items() for part in ("-o", f"{name}={value}")), "--", host]
        self.program = ["/usr/bin/python3", "-I", PROGRAM, project, environment]

    def order(self, *parts):
        """Sends the order until the server answers how it ended.

        If the connection is lost, the same order is sent again. The server does one at a time, and if it had
        already done this one, it answers the same.
        """
        received = False
        for wait in (1, 2, 4, 8, 12, None):
            answer, heard, code, error = self.send(parts)
            received = received or heard
            if answer is not None:
                return answer
            for pattern, meaning in FATAL.items():
                if re.search(pattern, error, re.IGNORECASE):
                    raise Rejected(f"{meaning}.")
            if code != 255 and not received:
                # 255 is ssh itself. Anything else comes from the other side.
                raise Rejected("The server accepted the key, but the program that deploys is not there. Install it "
                               "again. Nothing was changed.")
            if wait:
                print(f"The connection {'was lost' if heard else 'failed'}. Trying again.")
                time.sleep(wait * float(setting("RETRY_SECONDS", "5")))
        raise Rejected("The connection was lost, and the server does not answer. It finishes on its own, or goes "
                       "back to the previous version. Launch this again to know how it ended." if received else
                       "The server does not answer: check VPS_HOST, and that it is on. Nothing was changed.")

    def send(self, parts):
        """Returns the final answer, whether the server said anything, and how ssh ended."""
        last, answer = None, None
        # On the other side there is a shell. Quoted, it does not take any part of the order as its own.
        command = shlex.join([*self.program, *parts])
        with subprocess.Popen([*self.command, command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace") as process:
            for line in process.stdout:
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if "say" not in data:
                    answer = data
                elif data["say"] != last:
                    last = data["say"]
                    # With something before it, a line can never be a workflow command.
                    print("server |", " ".join(str(last).split()))
            error = process.stderr.read()
        if answer and "failed" in answer:
            raise Rejected(str(answer["failed"]))
        return (answer or {}).get("done"), last is not None, process.returncode, error


def short(version):
    """1.5.0-bbcc002-153: the tag without its environment, which is the part that has letters."""
    return version["tag"].split("-", 1)[1]


def deploy(server, environment, repository):
    done = server.order("deploy", f"{image_name(repository)}@{setting('IMAGE_DIGEST')}")
    print(f"{done['version']['tag']} is running in {environment}.")
    return done


def rollback(server, environment, repository):
    """Only goes back to a version that already ran well there. If it cannot tell which one, it changes nothing."""
    asked = setting("VERSION")
    if not asked or not setting("REASON"):
        raise Rejected("Write which version to go back to, and why: the reason stays in the record.")
    versions = server.order("status", service_name(repository))
    summary([(version["tag"], "running" if version["running"] else f"since {version['since']}")
             for version in versions], f"Versions in {environment}")
    there = "; ".join(version["tag"] + (" (running)" if version["running"] else "") for version in versions)
    there = f"In {environment} there is: {there or 'nothing'}. Nothing was changed."
    found = [version for version in versions if asked in (
        version["tag"], version["commit"], version["commit"][:7])
        or version["version"] and asked.lstrip("v") == version["version"]]
    if not found:
        raise Rejected(f'There is no version "{asked}" to go back to. {there}')
    if len(found) > 1:
        raise Rejected(f'More than one is "{asked}". Write the whole tag. {there}')
    if found[0]["running"]:
        raise Rejected(f"{found[0]['tag']} is already running. {there}")
    done = server.order("rollback", found[0]["image"])
    print(f"{done['version']['tag']} is running again in {environment}.")
    version = done["version"]
    for name in ("version", "commit", "tree"):
        output(name, version[name])
    output("digest", version["image"].split("@")[1])
    output("execution", version["tag"].rsplit("-", 1)[1])
    return done


def main():
    environment, action = setting("ENVIRONMENT"), sys.argv[1]
    check_launch(environment)
    with tempfile.TemporaryDirectory() as folder:
        done = {"deploy": deploy, "rollback": rollback}[action](
            Server(folder, project_name(), environment), environment, setting("REPO"))
    if done["previous"]:
        output("previous", short(done["previous"]))
        output("previous-digest", done["previous"]["image"].split("@")[1])


if __name__ == "__main__":
    run(main)
