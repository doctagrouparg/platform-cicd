"""Runs scripts/dokploy.py against a false Dokploy, for what a real one does not do when it is asked.

It loses connections, answers late, sends to other addresses and never ends. What Dokploy really does with a compose
file is in deployments.py.
"""
import http.server
import json
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

from helpers import OWNER, REPO, ROOT, Report, rejected

KEY, ADDRESS = "the-key-of-develop", "127.0.0.1"
DIGESTS = [f"sha256:{number:064x}" for number in range(9)]
report = Report()


def image(number, repository="shop-api"):
    return f"ghcr.io/{OWNER}/{repository}@{DIGESTS[number]}"


def sha(number):
    return f"{number}{number:06}{number:033}"


def ran(number, name="SHOP_API_IMAGE"):
    return f"# Ran well: {name}={image(number)} develop-{number}{number:06}-{number} {sha(number)} {sha(number)} 2026-01-01T00:00:00Z"


def changing(until, works, name="SHOP_WEB_IMAGE"):
    return f"# GitHub is changing {name} until {until}. The one that works is {works}"


def variables(*notes, api="", web="", migrate=True, profiles="none"):
    return "\n".join(["# Of the team", *notes, f"SHOP_API_IMAGE={api}", *(["SHOP_API_MIGRATE_IMAGE="] if migrate else []),
                      f"SHOP_WEB_IMAGE={web}", f"COMPOSE_PROFILES={profiles}", "OTHER='it stays'"])


class FakeDokploy:
    """The four routes. Each order ends as the test says, and what it does not say ends well."""

    def __init__(self, env, results=(), before=None):
        self.env, self.results, self.before = env, list(results), before
        self.deployments, self.orders, self.calls, self.written = [], [], [], []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, code, body, kind="application/json", **headers):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(code)
                for name, value in {"Content-Type": kind, "Content-Length": len(data), **headers}.items():
                    self.send_header(name.replace("_", "-"), str(value))
                self.end_headers()
                self.wfile.write(data)

            def handle_call(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                url = urllib.parse.urlparse(self.path)
                name = url.path.removeprefix("/api/")
                fake.calls.append((name, self.headers.get("x-api-key")))
                special = fake.before and fake.before(fake, name)
                if special == "cut":
                    return self.connection.close()
                if special:
                    return self.answer(*special[:2], **(special[2] if len(special) > 2 else {}))
                if self.headers.get("x-api-key") != KEY:
                    return self.answer(401, {"message": "Unauthorized"})
                return self.answer(200, fake.respond(name, body))

            do_GET = do_POST = handle_call

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer((ADDRESS, 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://{ADDRESS}:{self.server.server_port}"

    def respond(self, name, body):
        if name == "environment.one":
            # Some of what is there, and must not be shown.
            return {"name": "develop", "env": self.env, "compose": [{"composeId": "service", "env": "PASSWORD=x"}]}
        if name == "environment.update":
            self.env = body["env"]
            self.written.append(self.env)
            return {}
        if name == "compose.deploy":
            result = self.results.pop(0) if self.results else "done"
            self.orders.append((body["description"], self.env))
            if result:
                self.deployments.insert(0, {"status": "running", "description": f"{body['description']}\nCommit: 1"})
                item = self.deployments[0]
                threading.Timer(0.05, item.update, [{"status": result}]).start()
            return {"success": True, "message": "Deployment queued"}
        return self.deployments


class Run:
    """A deployment or a rollback, as the workflow launches it."""

    def __init__(self, folder, dokploy, action="deploy", number=5, repository=REPO, **changes):
        self.outputs = folder / "outputs"
        self.outputs.write_text("")
        env = {
            "ENVIRONMENT": "develop", "REPO": repository, "ACTOR": OWNER, "OWNER": OWNER, "EVENT": "workflow_dispatch",
            "REF": "refs/heads/develop", "MINUTE": "0.12", "GITHUB_OUTPUT": str(self.outputs), "RUN_ID": "77",
            "DOKPLOY_URL": dokploy.url, "DOKPLOY_API_KEY": KEY, "DOKPLOY_ENVIRONMENT_ID": "environment",
            "DOKPLOY_COMPOSE_ID": "service", "PYTHONDONTWRITEBYTECODE": "1",
            **({"COMMIT": sha(number), "TREE": sha(number), "EXECUTION": str(number),
                "IMAGE_DIGEST": DIGESTS[number]} if action == "deploy" else {"REASON": "x"}), **changes}
        self.process = subprocess.Popen([sys.executable, ROOT / "scripts" / "dokploy.py", action], env=env, text=True,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def end(self):
        said = self.process.communicate(timeout=60)
        self.result = subprocess.CompletedProcess([], self.process.returncode, *said)
        self.said = "".join(said)
        self.values = dict(line.split("=", 1) for line in self.outputs.read_text().splitlines())
        return self

    def good(self):
        return self.result.returncode == 0 and not self.result.stderr and self.private()

    def bad(self, *expected):
        return (rejected(self.result, expected[0]) and all(part in self.said for part in expected) and self.private()
                and not self.values)

    def private(self):
        return not any(secret in self.said for secret in (KEY, ADDRESS, "PASSWORD", "of the server"))


def value(text, name):
    return re.search(rf"^{name}=(.*)$", text, re.MULTILINE)[1]


def the_steps(folder):
    dokploy = FakeDokploy(variables(ran(3), ran(2), ran(1), api=image(3), web=image(1, "shop-web")))
    run = Run(folder, dokploy).end()
    steps = [{name: value(env, name) for name in ("SHOP_API_IMAGE", "SHOP_API_MIGRATE_IMAGE", "COMPOSE_PROFILES")}
             for _, env in dokploy.orders]
    report.check("first the migrations, without touching any service, and then only the ones of this repository",
                 run.good() and steps == [
                     {"SHOP_API_IMAGE": image(3), "SHOP_API_MIGRATE_IMAGE": image(5), "COMPOSE_PROFILES": "none"},
                     {"SHOP_API_IMAGE": image(5), "SHOP_API_MIGRATE_IMAGE": "", "COMPOSE_PROFILES": "SHOP_API"}],
                 run.said, *steps)
    report.check("says what was there before", run.values == {"previous": "3000003-3", "previous-digest": DIGESTS[3]},
                 run.values)
    expected = variables(ran(5), ran(3), ran(2), api=image(5), web=image(1, "shop-web"), profiles="SHOP_API,SHOP_WEB")
    when = re.compile(r"\d{4}-\d\d-\d\dT[\d:]+Z")
    report.check("the last three versions stay in the variables, and the rest does not change",
                 when.sub("", dokploy.env) == when.sub("", expected), dokploy.env)
    report.check("Dokploy keeps a description that starts like this", all(
        order.startswith("Tag: develop-5000005-5, ") for order, _ in dokploy.orders), dokploy.orders)

    dokploy = FakeDokploy(variables(migrate=False).replace("\n", "\r\n"))
    run = Run(folder, dokploy).end()
    report.check("without the variable of the migrations, only one step", run.good() and len(dokploy.orders) == 1
                 and not run.values, run.said, run.values)
    dokploy = FakeDokploy(variables(api="ghcr.io/owner/shop-api:by-hand"))
    run = Run(folder, dokploy).end()
    report.check("over a version that a person wrote by hand", run.good() and not run.values, run.said, run.values)
    dokploy = FakeDokploy(variables(ran(3), api=image(3)), ["done", "error"])
    run = Run(folder, dokploy).end()
    report.check("goes back with the same steps", run.bad("The previous version is running again")
                 and [value(env, "SHOP_API_IMAGE") for _, env in dokploy.orders] == [image(3), image(5), image(3)]
                 and dokploy.env.count("Ran well") == 1, run.said, *dokploy.orders)
    dokploy = FakeDokploy(variables(ran(3), ran(2), api=image(3)), [None])
    run = Run(folder, dokploy, "rollback", VERSION="2000002", MINUTE="0.02").end()
    report.check("an order that never starts", run.bad("did not get to start", "What was running is the same")
                 and value(dokploy.env, "SHOP_API_IMAGE") == image(3) and len(dokploy.orders) == 1, run.said)
    dokploy = FakeDokploy(variables(ran(3), ran(2), api=image(3)), ["running"])
    run = Run(folder, dokploy, "rollback", VERSION="2000002", MINUTE="0.02").end()
    report.check("an order that never ends", run.bad("did not end in time", "The previous version is running again"),
                 run.said)


def the_turn(folder):
    later, before = "2999-01-01T00:00:00Z", "2020-01-01T00:00:00Z"
    busy = variables(changing(later, image(1, "shop-web")), web=image(2, "shop-web"), profiles="SHOP_WEB")
    dokploy = FakeDokploy(busy)
    run = Run(folder, dokploy, MINUTE="0.02").end()
    report.check("if the turn never comes, nothing is written", run.bad("did not end in time")
                 and dokploy.written == [] and not dokploy.orders, run.said, *dokploy.written)

    dokploy = FakeDokploy(busy)
    run = Run(folder, dokploy)
    time.sleep(0.5)
    waited = not dokploy.orders
    dokploy.env = variables(web=image(2, "shop-web"), profiles="SHOP_WEB")
    run.end()
    report.check("waits until the other one ends", waited and run.good() and "Waiting for the turn" in run.said
                 and value(dokploy.env, "COMPOSE_PROFILES") == "SHOP_API,SHOP_WEB", run.said, dokploy.env)

    dokploy = FakeDokploy(variables(changing(before, "nothing"), web=image(2, "shop-web"), profiles="SHOP_WEB"))
    run = Run(folder, dokploy).end()
    report.check("one that never ended does not stop the others, and it does not stay with a version that does not "
                 "work", run.good() and "SHOP_WEB_IMAGE never ended" in run.said and "is changing" not in dokploy.env
                 and value(dokploy.env, "SHOP_WEB_IMAGE") == "" and value(dokploy.env, "COMPOSE_PROFILES") == "SHOP_API",
                 run.said, dokploy.env)

    # The two read at the same time, and the other one writes last.
    lost = []

    def write_over(fake, name):
        if name == "environment.one" and fake.written and not lost:
            lost.append(fake.written[0])
            fake.env = busy
            threading.Timer(0.5, setattr, [fake, "env", variables(web=image(2, "shop-web"))]).start()

    dokploy = FakeDokploy(variables(), before=write_over)
    run = Run(folder, dokploy).end()
    report.check("two that take the turn at the same time: the one that was erased waits", run.good() and lost
                 and "Waiting for the turn" in run.said, run.said)

    dokploy = FakeDokploy(variables(ran(3), changing(later, image(3), "SHOP_API_IMAGE"), api=image(4)),
                          ["done", "error"])
    run = Run(folder, dokploy).end()
    report.check("after a run of its own that was lost, goes back to the one that worked", run.bad(
        "The previous version is running again") and value(dokploy.env, "SHOP_API_IMAGE") == image(3), run.said,
        dokploy.env)


def the_connection(folder):
    def always(*answer):
        return lambda fake, name: answer

    def after(calls, *answer):
        return lambda fake, name: answer if len(fake.calls) > calls else None

    def once(name, *answers):
        left = list(answers)
        return lambda fake, asked: left.pop(0) if asked == name and left else None

    page = {"kind": "text/html"}
    for name, before, expected in [
        ("another address", always(302, "", {"Location": "https://example.com/"}), "DOKPLOY_URL sends to another"),
        ("a firewall", always(403, "Blocked of the server", page), "Something in front of Dokploy"),
        ("a key without access", always(403, {"message": "of the server"}), "Dokploy rejects DOKPLOY_API_KEY"),
        ("an expired key", always(401, {"message": "Unauthorized"}), "Dokploy rejects DOKPLOY_API_KEY"),
        ("nothing with that ID", always(404, {"message": "of the server"}), "Dokploy does not have the environment"),
        ("Traefik without Dokploy", always(404, "404 page not found", page), "it answered 404"),
        ("a page that is not Dokploy", always(200, "<html>", page), "is not Dokploy"),
        ("an error of Dokploy", always(500, {"message": "of the server"}), "it answered 500"),
        ("a connection that is cut", always("cut"), "there is no connection"),
        ("an order that is not accepted", always(400, {"message": "of the server"}), "does not accept the order (400)"),
    ]:
        if before(None, "")[0] == "cut":
            before = lambda *_: "cut"
        dokploy = FakeDokploy(variables(), before=before)
        run = Run(folder, dokploy, MINUTE="0.02").end()
        report.check(f"says that there is {name}", run.bad(expected, "Nothing was changed.") and not dokploy.written,
                     run.said)
    for name, address in {"without https": "http://dokploy.example.com", "that is not one": "panel", "with a user":
                          "https://user:pass@dokploy.example.com", "with another port": "https://[::1"}.items():
        run = Run(folder, dokploy, DOKPLOY_URL=address).end()
        report.check(f"rejects an address {name}", run.bad("is not an address like") and address not in run.said,
                     run.said)
    run = Run(folder, dokploy, DOKPLOY_COMPOSE_ID="").end()
    report.check("says that something did not get here", run.bad("did not get here"), run.said)

    # A redirection of an order would take the key to someone else.
    other = FakeDokploy("")
    dokploy = FakeDokploy(variables(), before=always(307, "", {"Location": f"{other.url}/api/environment.one"}))
    Run(folder, dokploy).end()
    report.check("the key does not follow a redirection", len(dokploy.calls) == 1 and not other.calls, other.calls)

    unstable = [(502, "Bad Gateway", page), "cut", (429, {"message": "x"}, {"Retry_After": 1})]
    for name in ("environment.one", "compose.deploy", "deployment.allByCompose"):
        dokploy = FakeDokploy(variables(ran(3), api=image(3)), before=once(name, *unstable))
        run = Run(folder, dokploy).end()
        report.check(f"tries again if {name} fails three times", run.good() and not once(name)(None, name), run.said)
    dokploy = FakeDokploy(variables(ran(3), api=image(3)), before=once("environment.update", "cut"))
    run = Run(folder, dokploy).end()
    report.check("and if the turn could not be written", run.good(), run.said)

    dokploy = FakeDokploy(variables(ran(3), api=image(3)), before=lambda fake, name: (
        503, "") if len(fake.orders) == 1 and name == "deployment.allByCompose" else None)
    run = Run(folder, dokploy, MINUTE="0.02").end()
    report.check("if it stops answering during the migrations, nothing changed", run.bad(
        "What was running is the same."), run.said)
    dokploy = FakeDokploy(variables(ran(3), api=image(3)), before=lambda fake, name: (
        503, "") if len(fake.orders) == 2 else None)
    run = Run(folder, dokploy, MINUTE="0.02").end()
    report.check("if it stops answering during the version, says that nobody goes back", run.bad(
        "Dokploy stopped answering in the middle", "Look at the server now."), run.said)


def a_cancellation(folder):
    busy = variables(changing("2999-01-01T00:00:00Z", "nothing"), profiles="SHOP_WEB")
    for name, env, results, orders, expected in [
        ("while it waits", busy, [], 0, "Nothing was changed."),
        ("during the migrations", variables(ran(3), api=image(3)), ["running"], 1, "What was running is the same."),
        ("during the version", variables(ran(3), api=image(3)), ["done", "running"], 2, "Dokploy has the order"),
        ("during a first version", variables(), ["done", "running"], 2, "there is no previous version"),
    ]:
        dokploy = FakeDokploy(env, results)
        run = Run(folder, dokploy, MINUTE="1.2")
        limit = time.monotonic() + 20
        while time.monotonic() < limit and not (len(dokploy.orders) == orders and len(dokploy.calls) > 1):
            time.sleep(0.02)
        time.sleep(0.2)
        run.process.send_signal(signal.SIGINT)
        time.sleep(0.05)
        run.process.send_signal(signal.SIGTERM)
        run.end()
        back = dokploy.orders[orders:]
        ok = run.bad("It was cancelled", expected) and dokploy.env.count("SHOP_API_MIGRATE_IMAGE=\n") == 1
        if expected == "Dokploy has the order":
            ok = ok and len(back) == 1 and value(back[0][1], "SHOP_API_IMAGE") == image(3) and "is changing SHOP_API_" in (
                dokploy.env) and value(dokploy.env, "COMPOSE_PROFILES") == "SHOP_API"
        elif env == busy:
            ok = ok and not back and dokploy.env == busy
        else:
            ok = ok and not back and value(dokploy.env, "SHOP_API_IMAGE") == value(env, "SHOP_API_IMAGE") and (
                "is changing" not in dokploy.env)
        report.check(f"cancelled {name}", ok, run.said, dokploy.env, *back)


with tempfile.TemporaryDirectory() as temporary:
    for case in (the_steps, the_turn, the_connection, a_cancellation):
        print(f"-- {case.__name__.replace('_', ' ')}")
        case(pathlib.Path(temporary).resolve())
report.finish()
