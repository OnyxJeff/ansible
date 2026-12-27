#!/usr/bin/env python3
"""Apply source-only MNT-020 deployment files to the already commissioned Odin.

No worker runs, service restarts, package changes, DNS/API writes or image pulls.
The existing sync lock covers validation, deployment and rollback.
"""
import fcntl
import hashlib
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path("/opt/docker/nebula-sync-wp01")
WORK = ROOT / "routine"
CRON = Path("/etc/cron.d/mnt020-nebula-sync")
IMAGE = "ghcr.io/lovelaze/nebula-sync@sha256:951576b448c08df16cc6b46f90cc3b40c44e10dfb56e431dfd0f1ead7d435724"
CA_PINS = {
    "odin": "43c7f7677f774610a1db0014c33b5c446d50b82a680a4514364656ee7a3fbb2c",
    "svc": "2ae8d2108022064c4bf85cc65ad778f69762197e71e06f6869d0b94cd3b051e9",
    "hml": "a7a3a52d7aed1e6325d2cca5b65fe9b63b1f7e1bc3de570d2021d1572ae8e5b6",
}
STACKS = {"reinstatement": "svc", "reinstatement-hml": "hml"}
MANIFEST = WORK / "deployments.sha256"


class GuardError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise GuardError(message)


def regular(path):
    require(path.is_file() and not path.is_symlink(),
            "Missing or unsafe file: " + str(path))
    return path


def directory(path):
    require(path.is_dir() and not path.is_symlink(),
            "Missing or unsafe directory: " + str(path))


def under_root(path):
    require(path.resolve() == path, "Unsafe path: " + str(path))
    require(path.is_relative_to(ROOT), "Unexpected deployment destination")
    return path


def command(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                            timeout=30, check=False)
    require(result.returncode == 0, "Preflight command failed: " + args[0])
    return result.stdout.strip()


def manifest_check():
    command(["sha256sum", "-c", "--status", str(MANIFEST)], cwd=ROOT)


def fingerprint(path):
    return hashlib.sha256(regular(path).read_bytes()).hexdigest()


def cert_fingerprints(path):
    pem = regular(path).read_text()
    certs = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                       pem, flags=re.S)
    require(certs and not re.sub(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", "", pem,
        flags=re.S).strip(), "Unexpected trust bundle material")
    return [hashlib.sha256(ssl.PEM_cert_to_DER_cert(c)).hexdigest() for c in certs]


def verify_legacy_cron():
    for user in ("root", "potentpi1"):
        result = subprocess.run(["crontab", "-u", user, "-l"], capture_output=True,
                                text=True, timeout=10)
        if result.returncode != 0:
            require(result.returncode == 1 and "no crontab for" in result.stderr.lower(),
                    "Unable to inspect legacy crontab")
            continue
        for line in result.stdout.splitlines():
            line = line.strip().lower()
            require(line.startswith("#") or not (
                "nebula" in line and ("docker" in line or "routine.py" in line)
            ), "Unexpected active legacy synchronization cron")


def same_metadata(path, uid, gid, mode):
    info = path.stat()
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, mode)


def install_bytes(data, dest, uid, gid, mode):
    """Replace one regular file atomically without following a destination symlink."""
    regular(dest)
    fd, temp = tempfile.mkstemp(prefix=".mnt020-", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.fchown(output.fileno(), uid, gid)
            os.fchmod(output.fileno(), mode)
        os.replace(temp, dest)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def reconcile(stage):
    require(os.geteuid() == 0, "Root required")
    require(command(["hostname", "-s"]) == "svr-odin", "Unexpected host")
    require(stage.name.startswith("mnt020-ansible-") and stage.resolve() == stage,
            "Unexpected staging directory")
    directory(stage)
    require(same_metadata(stage, 0, 0, 0o700), "Unsafe stage permissions")
    directory(ROOT)
    directory(WORK)
    require(ROOT.resolve() == ROOT, "Unsafe deployment root")
    require(not (WORK / "HOLD").exists(), "Operator HOLD is present")
    require(command(["systemctl", "is-active", "cron"]) == "active", "Cron inactive")
    regular(CRON)
    cron_lines = lambda p: [line.strip() for line in p.read_text().splitlines()
                            if line.strip()]
    require(cron_lines(CRON) == cron_lines(regular(stage / "mnt020-nebula-sync.cron")),
            "Existing routine schedule differs; separate schedule authorization required")
    verify_legacy_cron()
    require(not any("nebula" in name.lower() or name.startswith("mnt020-routine-")
                    for name in command(["docker", "ps", "--format", "{{.Names}}"]).splitlines()),
            "Unexpected active worker")
    image = json.loads(command(["docker", "image", "inspect", IMAGE]))[0]
    require(image["Architecture"] == "arm64" and image["Os"] == "linux" and
            IMAGE in image["RepoDigests"], "Captured image identity mismatch")
    regular(MANIFEST)
    manifest_check()
    compile(regular(stage / "routine/routine.py").read_bytes(), "routine.py", "exec")

    # Each destination must already exist: this is not an uncommissioned-node installer.
    managed = {}
    for stack, target in STACKS.items():
        base = under_root(ROOT / stack)
        directory(base)
        empty = under_root(base / "empty-ca-dir")
        directory(empty)
        require(not any(empty.iterdir()), "Live empty CA directory is not empty")
        require(cert_fingerprints(stage / stack / "ca-bundle.pem")
                == [CA_PINS["odin"], CA_PINS[target]], "Unexpected staged trust identity")
        require(set(cert_fingerprints(base / "ca-bundle.pem"))
                <= set(CA_PINS.values()) and
                {CA_PINS["odin"], CA_PINS[target]} <= set(cert_fingerprints(base / "ca-bundle.pem")),
                "Unexpected current trust identity")
        command(["docker", "compose", "config", "--quiet"], cwd=stage / stack)
        for name, mode, uid, gid in (
            ("docker-compose.yml", 0o600, 0, 0),
            ("dns.env", 0o600, 0, 0),
            ("ca-bundle.pem", 0o444, 0, 0),
            ("primary.secret", 0o400, 1001, 1001),
            ("replica.secret", 0o400, 1001, 1001),
        ):
            src = regular(stage / stack / name)
            dest = regular(under_root(base / name))
            if name.endswith(".secret"):
                require(src.read_bytes() == dest.read_bytes(),
                        "Vault credential does not match accepted live credential")
            managed[dest] = (src.read_bytes(), uid, gid, mode)
    for name, mode in (("routine.py", 0o700), ("webhooks.json", 0o600)):
        src = regular(stage / "routine" / name)
        dest = regular(under_root(WORK / name))
        if name == "webhooks.json":
            require(json.loads(src.read_bytes()) == json.loads(dest.read_bytes()),
                    "Vault webhooks do not match accepted live settings")
        managed[dest] = (src.read_bytes(), 0, 0, mode)

    # Do not change the live schedule, secrets, runtime state, historical evidence,
    # native services, or TLS settings. Protect the staged deployment as a set.
    manifest = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {dest}\n"
        for dest, (data, uid, gid, mode) in sorted(managed.items())
    ).encode()
    managed[MANIFEST] = (manifest, 0, 0, 0o600)

    changes = [(dest, data, uid, gid, mode) for dest, (data, uid, gid, mode)
               in managed.items()
               if dest.read_bytes() != data or not same_metadata(dest, uid, gid, mode)]
    if not changes:
        print("RECONCILE=NO_CHANGE")
        return

    # Protected rollback of exactly the managed files. Never copy database content
    # or private native TLS keys. File backups may contain secrets; keep root-only.
    backup_root = WORK / "ansible-deployment-backups"
    if not backup_root.exists():
        backup_root.mkdir(mode=0o700)
    directory(backup_root)
    require(same_metadata(backup_root, 0, 0, 0o700), "Unsafe backup directory")
    backup = backup_root / str(time.time_ns())
    backup.mkdir(mode=0o700)
    originals = {}
    for dest, _, _, _, _ in changes:
        saved = backup / dest.relative_to(ROOT)
        saved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = dest.read_bytes()
        info = dest.stat()
        saved.write_bytes(data)
        saved.chmod(0o600)
        originals[dest] = (saved, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
    (backup / "metadata.json").write_text(json.dumps([
        {"path": str(dest), "uid": uid, "gid": gid, "mode": mode,
         "sha256": fingerprint(saved)}
        for dest, (saved, uid, gid, mode) in originals.items()
    ], indent=2))
    applied = []
    try:
        for dest, data, uid, gid, mode in changes:
            applied.append(dest)
            install_bytes(data, dest, uid, gid, mode)
        manifest_check()
    except Exception:
        try:
            for dest in reversed(applied):
                saved, uid, gid, mode = originals[dest]
                install_bytes(saved.read_bytes(), dest, uid, gid, mode)
            manifest_check()
            print("DEPLOYMENT_ROLLBACK=PASS")
        except Exception:
            # Existing routine stops before any worker when HOLD is present.
            (WORK / "HOLD").write_text("MNT-020 Ansible deployment rollback needs operator review\n")
            print("DEPLOYMENT_ROLLBACK=FAILED; HOLD set")
        raise
    print("RECONCILE=CHANGED")
    print("RECOVERY_DIRECTORY=" + str(backup))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        require(len(sys.argv) == 2, "Expected staging path")
        fd = os.open("/tmp/nebula-sync.lock", os.O_RDONLY | os.O_NOFOLLOW)
        try:
            require(stat.S_ISREG(os.fstat(fd).st_mode), "Unsafe shared lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reconcile(Path(sys.argv[1]))
        finally:
            os.close(fd)
    except Exception as exc:
        # Do not print exception content from subprocess, JSON, or secret operations.
        print("STOP: " + (str(exc) if isinstance(exc, GuardError) else type(exc).__name__))
        sys.exit(1)
