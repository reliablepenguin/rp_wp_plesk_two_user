#!/usr/bin/python3 -I
"""Repair only known CageFS personal directories on opted-in two-user homes."""
import argparse
from contextlib import ExitStack
import fcntl
import grp
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys

CONFIG = Path("/etc/rp-cagefs-guard.conf")
VHOSTS = Path("/var/www/vhosts")
# Explicit paths only. Never enumerate session data or tenant-created children.
REQUIRED = ("var", "var/spool", "var/spool/cron")
PATHS = REQUIRED + (
    "var/lib", "var/lib/php", "var/lib/php/session", "var/run",
    "var/run/cagefs", "var/run/screen", "var/cache",
    "var/cache/php-eaccelerator", "var/php", "var/php/apm", "var/php/apm/db",
)
DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def parse(lines):
    sites = {}
    for n, line in enumerate(lines, 1):
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        error = f"invalid or duplicate entry at line {n}"
        require(len(fields) == 3 or fields[3:] == ["include-cagefs"], error)
        domain, runtime, deploy = fields[:3]
        require(domain not in sites and len(domain) <= 253 and "." in domain, error)
        require(all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in domain.split(".")), error)
        require(runtime != deploy and all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", u)
                                        for u in (runtime, deploy)), error)
        sites[domain] = runtime, deploy, len(fields) == 4
    require(sites, "empty allowlist")
    return sites


def identities(domain, runtime, deploy):
    home = str(VHOSTS / domain)
    users = [p for p in pwd.getpwall() if p.pw_dir == home]
    require(len(users) == 2 and {u.pw_name for u in users} == {runtime, deploy},
            "expected exactly the two configured users sharing this home")
    a, b = pwd.getpwnam(runtime), pwd.getpwnam(deploy)
    require(a.pw_dir == b.pw_dir == home and min(a.pw_uid, b.pw_uid) >= 1000
            and a.pw_uid != b.pw_uid, "unexpected UID or home")
    return a.pw_uid, b.pw_uid


def status(user):
    result = subprocess.run(["/usr/sbin/cagefsctl", "--user-status", user],
                            text=True, capture_output=True, timeout=5, check=False)
    # Some CageFS versions report a disabled account with exit status 1.
    # Only accept a single explicit state, never the exit code alone.
    out, err = result.stdout.strip(), result.stderr.strip()
    require((result.returncode, out, err) in {
                (0, "Enabled", ""), (0, "Disabled", ""),
                (1, "Disabled", ""), (1, "", "Disabled"),
            },
            f"unexpected CageFS status for {user} (exit {result.returncode}, "
            f"stdout={out[:80]!r}, stderr={err[:80]!r})")
    return out or err


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise ValueError("cannot validate mount")


def inspect_site(domain, runtime, deploy, apply=False, *, include_cagefs=False):
    uid, old = identities(domain, runtime, deploy)
    with ExitStack() as stack:
        def directory(parent, name):
            fd = os.open(name, DIR, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        home = directory(None, VHOSTS / domain)
        mount = mount_id(home)
        require(os.fstat(home).st_uid in (old, uid), "unexpected home owner")
        cage = directory(home, ".cagefs")
        require(mount_id(cage) == mount, "mount boundary at .cagefs")
        top = os.fstat(cage)
        dirs = {"": cage}
        pending = []
        if top.st_uid != uid:
            require(include_cagefs and top.st_uid == old, "review .cagefs owner manually")
            require(os.fstat(home).st_uid == old and stat.S_IMODE(top.st_mode) == 0o771
                    and top.st_gid == grp.getgrnam("psacln").gr_gid,
                    "unexpected home owner, .cagefs permissions or group")
            # Reverse iteration repairs this directory last, after all children.
            pending.append((".", cage, top))
        # Pin all components before writing anything. Reject symlinks and bind mounts.
        for path in PATHS:
            parent, _, name = path.rpartition("/")
            if parent not in dirs:
                continue
            try:
                fd = directory(dirs[parent], name)
            except FileNotFoundError:
                if path in REQUIRED:
                    raise
                continue
            dirs[path] = fd
            info = os.fstat(fd)
            require(mount_id(fd) == mount, f"mount boundary at {path}")
            require(info.st_uid in (old, uid), f"unexpected owner at {path}")
            if info.st_uid == old:
                pending.append((path, fd, info))

        # Avoid invoking the vendor CLI on every clean timer tick.
        if not apply or pending:
            require(status(runtime) == "Enabled" and status(deploy) == "Disabled",
                    "review CageFS account status")
        if not pending:
            if not apply:
                print(f"OK {domain} ({len(dirs)-1} directories)")
            return 0
        if not apply:
            print(f"DRIFT {domain} {deploy} -> {runtime}:",
                  ", ".join(path for path, _, _ in pending))
            return 1
        for path, fd, before in reversed(pending):
            current = os.fstat(fd)
            require(current.st_uid == old and current.st_ctime_ns == before.st_ctime_ns,
                    f"metadata changed during check at {path}")
            os.fchown(fd, uid, -1)
            after = os.fstat(fd)
            require((after.st_uid, after.st_gid, after.st_mode) ==
                    (uid, before.st_gid, before.st_mode), f"verify failed at {path}")
            target = Path(domain) / ".cagefs" / path
            print(f"REPAIRED {target} {deploy} -> {runtime}", flush=True)
        return 0


def run(apply, config):
    meta = os.fstat(config.fileno())
    require(stat.S_ISREG(meta.st_mode) and meta.st_uid == 0 and not meta.st_mode & 0o022,
            "config must be a root-owned regular file without group or other write access")
    fcntl.flock(config, fcntl.LOCK_EX | fcntl.LOCK_NB)
    sites = parse(config)
    rc = 0
    for domain, (runtime, deploy, include_cagefs) in sites.items():
        try:
            rc = max(rc, inspect_site(domain, runtime, deploy, apply,
                                      include_cagefs=include_cagefs))
        except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
            print(f"ERROR {domain}: {exc}", file=sys.stderr)
            rc = 2
    return rc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="repair verified drift")
    mode.add_argument("--check", action="store_true", help="report only (default)")
    parser.add_argument("--config", type=Path, default=CONFIG, help="root-owned allowlist")
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0, "run as root")
        with os.fdopen(os.open(args.config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as config:
            return run(args.apply, config)
    except (ValueError, OSError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
