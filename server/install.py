#!/usr/bin/python3
"""Prepares a server to receive the deployments of a project in one environment.

    sudo python3 install.py shop staging --key "ssh-ed25519 AAAA..."

It can be run again: with a new key, the previous one stops working, and nothing else changes.
"""
import argparse
import os
import pathlib
import re
import shutil
import subprocess
import sys

USER = "gh-deploy"
PROGRAM = pathlib.Path("/usr/local/lib/platform-cicd/receiver.py")
UNIT = pathlib.Path("/etc/systemd/system/platform-cicd-recover.service")
KEY = re.compile(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) ([A-Za-z0-9+/]+=*)(?: .*)?")


def run(*command, **options):
    return subprocess.run(command, check=True, text=True, **options)


def stop(reason):
    sys.exit(f"Not done: {reason}")


def read_arguments():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", help="the name of its folder in /opt")
    parser.add_argument("environment", choices=["develop", "staging", "production"])
    parser.add_argument("--key", required=True, help="the public key: what the .pub file has")
    parser.add_argument("--registry", default="ghcr.io/doctagrouparg", help="where its images are")
    options = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", options.project):
        stop("the project only has lowercase letters, numbers and hyphens.")
    if not re.fullmatch(r"[a-z0-9.:/_-]+", options.registry):
        stop("the registry is written like ghcr.io/owner.")
    if not KEY.fullmatch(options.key.strip()):
        stop("the key is not a public key. It is the only line of the .pub file.")
    return options


def check_server():
    if os.geteuid() != 0:
        stop("run it with sudo.")
    if not shutil.which("docker"):
        stop("install Docker Engine and its Compose plugin first.")
    version = subprocess.run(["docker", "compose", "version", "--short"], capture_output=True, text=True).stdout
    if tuple(map(int, re.findall(r"\d+", version)[:2])) < (2, 24):
        stop("Docker Compose 2.24 or later is needed.")


def authorize(home, name, key, command):
    """The line that ties the key to this project and environment. Its last word says which line it is."""
    file = home / ".ssh" / "authorized_keys"
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    others = [line for line in lines if line.split()[-1:] != [name]]
    taken = next((line.split()[-1] for line in others if key.split()[1] in line.split()), None)
    if taken:
        stop(f"that key is already the one of {taken}. Each environment has its own.")
    file.parent.mkdir(mode=0o755, exist_ok=True)
    draft = file.with_name("authorized_keys.new")
    draft.write_text("\n".join([*others, f'restrict,command="{command}" {key} {name}']) + "\n", encoding="utf-8")
    # It belongs to root: whoever deploys cannot give more permissions to their own key.
    draft.chmod(0o644)
    os.replace(draft, file)


def main():
    options = read_arguments()
    check_server()
    name = f"{options.project}-{options.environment}"
    source = pathlib.Path(__file__).resolve().with_name("receiver.py")

    if subprocess.run(["id", USER], capture_output=True).returncode:
        run("useradd", "--create-home", "--shell", "/bin/sh", USER)
        # No password works, but the account is not locked: some servers reject the keys of a locked one.
        run("usermod", "--password", "*", USER)
    run("usermod", "--append", "--groups", "docker", USER)

    home = pathlib.Path(run("getent", "passwd", USER, capture_output=True).stdout.split(":")[5])
    kind, value = KEY.fullmatch(options.key.strip()).groups()
    authorize(home, name, f"{kind} {value}",
              f"/usr/bin/python3 -I {PROGRAM} {options.project} {options.environment} {options.registry}")

    PROGRAM.parent.mkdir(parents=True, exist_ok=True)
    draft = PROGRAM.with_name("receiver.py.new")
    shutil.copyfile(source, draft)
    draft.chmod(0o755)
    os.replace(draft, PROGRAM)

    folder = pathlib.Path("/opt", options.project, options.environment)
    folder.mkdir(parents=True, exist_ok=True)
    run("chown", f"{USER}:{USER}", folder)
    # What root leaves here, like .env, belongs to the group that has to read it. Nobody else gets in.
    folder.chmod(0o2750)

    if pathlib.Path("/run/systemd/system").is_dir():
        UNIT.write_text(f"""[Unit]
Description=Finish the deployments that a restart of the server interrupted
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
User={USER}
ExecStart=/usr/bin/python3 -I {PROGRAM} --recover-all

[Install]
WantedBy=multi-user.target
""", encoding="utf-8")
        run("systemctl", "daemon-reload")
        run("systemctl", "enable", "--quiet", UNIT.name)

    print(f"{name} is ready to receive deployments in {folder}.")
    if not (home / ".docker" / "config.json").exists():
        host = options.registry.split("/")[0]
        print(f"Missing: the credential of the registry, with sudo -u {USER} -H docker login {host}")
    identity = pathlib.Path("/etc/ssh/ssh_host_ed25519_key.pub")
    if identity.exists():
        print("VPS_KNOWN_HOSTS is this line, with the same address as VPS_HOST. If the port is not 22, it is "
              "written [address]:port.")
        print("<address>", *identity.read_text(encoding="utf-8").split()[:2])


if __name__ == "__main__":
    main()
