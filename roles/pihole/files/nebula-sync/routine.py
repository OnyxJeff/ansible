#!/usr/bin/env python3

import datetime
import fcntl
import hashlib
import http.client
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

os.umask(0o077)

ROOT = Path("/opt/docker/nebula-sync-wp01")
WORK = ROOT / "routine"

IMAGE = "ghcr.io/lovelaze/nebula-sync@sha256:951576b448c08df16cc6b46f90cc3b40c44e10dfb56e431dfd0f1ead7d435724"

TARGETS = {
    "svc-pihole": ("10.100.0.29", ROOT / "reinstatement"),
    "hml-pihole": ("10.100.0.28", ROOT / "reinstatement-hml")
}

PINS = {
    "10.100.0.11": "21ffa423a41bb340235ce7a473e519d6969d5706474488e181e2fd21847425b2",
    "10.100.0.29": "9f485184c602d64430b693883fd2039e86287a197288db7c1fc386e71aa7e4f2",
    "10.100.0.28": "aed4edb72efcb4a2fa85d47d5d47a0c9dad6afe9867d9ff7ccc5e270a1fdb8b3"
}

class GuardError(Exception):
    pass

def require(condition, message):
    if not condition:
        raise GuardError(message)

def now():
    return datetime.datetime.now().astimezone().isoformat()

def log(message):
    print(f"{now()} {message}", flush=True)

def save_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2))
    os.replace(temp, path)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def notify(kind, message):
    try:
        url = json.loads(
            (WORK / "webhooks.json").read_text()
        )[kind]

        # Require a Discord message response instead of an unconfirmed 204.
        parsed = urllib.parse.urlsplit(url)
        require(parsed.scheme == "https" and
                parsed.hostname in ("discord.com", "discordapp.com") and
                not parsed.username and not parsed.password,
                "Unexpected Discord webhook endpoint")
        query = [(key, value) for key, value in
                 urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                 if key != "wait"]
        query.append(("wait", "true"))
        url = urllib.parse.urlunsplit(parsed._replace(
            query=urllib.parse.urlencode(query)
        ))

        request = urllib.request.Request(
            url,
            data=json.dumps({
                "content": message,
                "allowed_mentions": {"parse": []}
            }).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "OnyxNet-NebulaSync/1.0"
            },
            method="POST"
        )

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect()
        )

        with opener.open(request, timeout=10) as response:
            require(response.status == 200, "Discord delivery not confirmed")
            message_id = json.load(response).get("id")
            require(isinstance(message_id, str) and message_id.isdigit(),
                    "Discord message identity missing")

        log(f"DISCORD_{kind.upper()}=DELIVERED")

    except urllib.error.HTTPError as exc:
        log(f"DISCORD_{kind.upper()}=DELIVERY_FAILED HTTP_STATUS={exc.code}")
        return False

    except Exception as exc:
        log(f"DISCORD_{kind.upper()}=DELIVERY_FAILED ERROR_CLASS={type(exc).__name__}")
        return False

    return True

def probe(ip):
    result = subprocess.run(
        ["dig", "@" + ip, "svr-aesir1.onyxnet.lan",
         "A", "+short", "+time=1", "+tries=1"],
        capture_output=True,
        text=True,
        timeout=4
    )

    return (
        result.returncode == 0
        and "10.100.0.30" in result.stdout.splitlines()
    )

def read_dns(directory, role, ip):
    url, password = (
        directory / f"{role}.secret"
    ).read_text().split("|", 1)

    require(url == f"https://{ip}:8443", "Endpoint mismatch")

    ctx = ssl.create_default_context(
        cafile=str(directory / "ca-bundle.pem")
    )

    def request(method, path, body=None, sid=None):
        conn = http.client.HTTPSConnection(
            ip, 8443, context=ctx, timeout=10
        )
        try:
            conn.connect()

            require(
                hashlib.sha256(
                    conn.sock.getpeercert(binary_form=True)
                ).hexdigest() == PINS[ip],
                "Certificate identity mismatch"
            )

            headers = {"Content-Type": "application/json"}

            if sid:
                headers["X-FTL-SID"] = sid

            conn.request(method, path, body, headers)

            response = conn.getresponse()
            data = response.read()

            require(
                response.status in (200, 204),
                f"Pi-hole API HTTP {response.status}"
            )

            return json.loads(data) if data else {}

        finally:
            conn.close()

    auth = request(
        "POST", "/api/auth",
        json.dumps({"password": password})
    )

    require(auth["session"]["valid"], "Authentication failed")

    sid = auth["session"]["sid"]

    try:
        return request(
            "GET", "/api/config/dns", sid=sid
        )["config"]["dns"]
    finally:
        request("DELETE", "/api/auth", sid=sid)

def records(dns):
    return {
        key: sorted(dns[key])
        for key in ("hosts", "cnameRecords")
    }

def protected(dns):
    return {
        key: value for key, value in dns.items()
        if key not in ("hosts", "cnameRecords")
    }

def worker(name, directory, ip, run_id):
    container = "mnt020-routine-" + name

    require(
        subprocess.run(
            ["docker", "container", "inspect", container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        ).returncode != 0,
        "Existing routine worker"
    )

    args = [
        "docker", "compose", "-p", "mnt020-" + name,
        "run", "--rm", "--no-deps", "--pull", "never",
        "--name", container, "nebula-sync"
    ]

    with open(WORK / "runs" / f"{run_id}-{name}.log", "xb") as output:
        job = subprocess.Popen(
            args, cwd=directory,
            stdout=output, stderr=subprocess.STDOUT
        )

        deadline = time.monotonic() + 45

        try:
            while job.poll() is None:
                require(
                    time.monotonic() < deadline,
                    "Worker timeout"
                )

                require(
                    probe("10.100.0.9"),
                    "Independent AESIR DNS unavailable"
                )

                time.sleep(0.3)

            require(
                job.returncode == 0,
                f"Worker exited {job.returncode}"
            )

        finally:
            if job.poll() is None:
                job.terminate()

                try:
                    job.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.wait()

            if subprocess.run(
                ["docker", "container", "inspect", container],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            ).returncode == 0:
                subprocess.run(
                    ["docker", "rm", "-f", container],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10
                )

    time.sleep(2)

    deadline = time.monotonic() + 10

    while time.monotonic() < deadline:
        if probe(ip) and probe("10.100.0.9") and probe("10.100.0.8"):
            return

        time.sleep(0.5)

    raise GuardError("Post-sync DNS recovery not confirmed")

def synchronize():
    result = {
        "timestamp": now(),
        "status": "SUCCESS",
        "targets": {}
    }

    run_id = str(time.time_ns())

    fd = None

    try:
        fd = os.open(
            "/tmp/nebula-sync.lock",
            os.O_RDONLY | os.O_NOFOLLOW
        )

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        if (WORK / "HOLD").exists():
            result["status"] = "HOLD"
            log("Synchronization held pending operator review")

        else:
            subprocess.run(
                ["sha256sum", "-c", "--status",
                 str(WORK / "deployments.sha256")],
                check=True,
                stdout=subprocess.DEVNULL
            )

            architecture = subprocess.check_output(
                ["docker", "image", "inspect", IMAGE,
                 "--format", "{{.Architecture}}"],
                text=True
            ).strip()

            require(architecture == "arm64", "Incorrect image platform")

            require(
                probe("10.100.0.9") and probe("10.100.0.8"),
                "DNS availability gate failed"
            )

            source_dir = TARGETS["svc-pihole"][1]

            source = read_dns(
                source_dir, "primary", "10.100.0.11"
            )

            intended = records(source)

            require(len(intended["hosts"]) >= 1,
                    "Authoritative hosts depleted")

            require(len(intended["cnameRecords"]) >= 25,
                    "Authoritative CNAME guard rejected reduction")

            for name, (ip, directory) in TARGETS.items():
                before = read_dns(directory, "replica", ip)

                if records(before) == intended:
                    result["targets"][name] = "NO_CHANGE"
                    log(f"{name}: NO_CHANGE")
                    continue

                for key in ("hosts", "cnameRecords"):
                    require(
                        len(intended[key]) >= 0.8 * len(before[key]),
                        f"{name}: Material source reduction"
                    )

                save_json(
                    WORK / "recovery" / f"{run_id}-{name}.json",
                    {"timestamp": now(), "target": name, "dns": before}
                )

                try:
                    worker(name, directory, ip, run_id)

                    after = read_dns(directory, "replica", ip)

                    require(
                        records(after) == intended,
                        f"{name}: Record convergence failed"
                    )

                    require(
                        protected(after) == protected(before),
                        f"{name}: Protected DNS settings changed"
                    )

                    require(
                        read_dns(source_dir, "primary", "10.100.0.11")
                        == source,
                        "Primary DNS state changed unexpectedly"
                    )

                except Exception:
                    (WORK / "HOLD").write_text(
                        f"{now()} {name}: Operator review required\n"
                    )
                    raise

                result["targets"][name] = "SYNCED"
                log(f"{name}: SYNCED")

    except Exception as exc:
        result["status"] = "FAILURE"

        reason = str(exc) if isinstance(exc, GuardError) else type(exc).__name__

        result["reason"] = reason

        log("FAILURE: " + reason)

        notify(
            "failure",
            "❌ Nebula Sync — FAILURE\n"
            + reason
            + "\nReview the protected local execution logs on svr-odin."
        )

    finally:
        save_json(WORK / "latest.json", result)

        with open(WORK / "events.jsonl", "a") as output:
            output.write(json.dumps(result) + "\n")

        if fd is not None:
            os.close(fd)

    log("STATUS=" + result["status"])

    return 0 if result["status"] == "SUCCESS" else 1

def daily():
    # Serialize reporting without contending with the synchronization lock.
    fd = os.open(WORK / "daily-report.lock",
                 os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Daily report already in progress")
            return 1
        return daily_report()
    finally:
        os.close(fd)

def daily_report():
    today = datetime.datetime.now().astimezone().date().isoformat()
    receipt = WORK / ("daily-" + today + ".receipt")

    if receipt.exists():
        return 0

    latest = json.loads((WORK / "latest.json").read_text())

    age = (
        datetime.datetime.now().astimezone()
        - datetime.datetime.fromisoformat(latest["timestamp"])
    ).total_seconds()

    if latest["status"] != "SUCCESS" or age > 5400:
        log("Daily success report suppressed: unhealthy or stale status")
        return 1

    details = "\n".join(
        f"{name}: {status}"
        for name, status in latest["targets"].items()
    )

    delivered = notify(
        "success",
        "✅ Nebula Sync — Daily Status\n"
        "Odin synchronization checks successful.\n"
        + details
        + "\nLast completed check: " + datetime.datetime.fromisoformat(
            latest["timestamp"]
        ).astimezone().strftime("%Y-%m-%d %H:%M")
    )

    if not delivered:
        return 1

    receipt.touch(exist_ok=False)
    return 0

if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(2)

    if sys.argv[1] == "sync":
        sys.exit(synchronize())

    if sys.argv[1] == "daily":
        sys.exit(daily())

    sys.exit(2)
