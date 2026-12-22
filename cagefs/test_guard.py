"""Exercise real directory traversal with simulated tenant UIDs and CageFS."""
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import guard


class StatusTests(unittest.TestCase):
    def query(self, code, out, err=""):
        # Run a real child so check=True would reproduce the original failure.
        run = subprocess.run

        def cli(command, **options):
            self.assertEqual(command, ["/usr/sbin/cagefsctl", "--user-status", "deploy"])
            return run(["/bin/sh", "-c", 'printf %s "$1"; printf %s "$2" >&2; exit "$3"',
                        "stub", out, err, str(code)], **options)

        with patch.object(guard.subprocess, "run", side_effect=cli):
            return guard.status("deploy")

    def test_disabled_exit_one(self):
        self.assertEqual(self.query(1, "Disabled\n"), "Disabled")
        self.assertEqual(self.query(1, "", "Disabled\n"), "Disabled")

    def test_normal_exit(self):
        for state in ("Enabled", "Disabled"):
            self.assertEqual(self.query(0, state + "\n"), state)

    def test_reject_ambiguous_and_failed_checks(self):
        for result in [(1, ""), (1, "Enabled"), (2, "Disabled"), (0, "Unknown"),
                       (1, "Disabled", "error"), (0, "Enabled\nDisabled")]:
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.query(*result)


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.domain = "example.com"
        self.home = self.base / self.domain
        self.cage = self.home / ".cagefs"
        for name in guard.PATHS:
            (self.cage / name).mkdir(parents=True, exist_ok=True)
        (self.home / "httpdocs").mkdir()
        (self.cage / "var/lib/php/session/test").write_text("session data")
        (self.cage / "var/cache/tenant").mkdir()
        self.runtime, self.deploy = 11001, 11002
        self.users = {name: SimpleNamespace(pw_name=name, pw_uid=uid, pw_dir=str(self.home))
                      for name, uid in (("runtime", self.runtime), ("deploy", self.deploy))}
        self.changed = []
        self.owners = {self.cage: self.runtime}
        real_stat = os.fstat

        def path_of(fd):
            return Path(os.readlink(f"/proc/self/fd/{fd}"))

        def info(fd):
            s = real_stat(fd)
            return SimpleNamespace(st_uid=self.owners.get(path_of(fd), self.deploy),
                                   st_mode=s.st_mode, st_gid=s.st_gid, st_ctime_ns=s.st_ctime_ns)

        def chown(fd, uid, gid):
            self.assertEqual((uid, gid), (self.runtime, -1))
            path = path_of(fd)
            self.changed.append(path)
            self.owners[path] = uid

        for p in (patch.object(guard, "VHOSTS", self.base),
                  patch.object(guard.pwd, "getpwall", side_effect=self.users.values),
                  patch.object(guard.pwd, "getpwnam", side_effect=self.users.__getitem__),
                  patch.object(guard, "status", side_effect=lambda u: "Enabled" if u=="runtime" else "Disabled"),
                  patch.object(guard.os, "fstat", side_effect=info),
                  patch.object(guard.os, "fchown", side_effect=chown)):
            p.start()
            self.addCleanup(p.stop)

    def inspect(self, apply=True):
        return guard.inspect_site(self.domain, "runtime", "deploy", apply)

    def test_report_only(self):
        self.assertEqual(self.inspect(False), 1)
        self.assertFalse(self.changed)

    def test_exact_scope_and_idempotence(self):
        self.assertEqual(self.inspect(), 0)
        self.assertEqual(self.inspect(), 0)
        self.assertEqual(self.inspect(False), 0)
        self.assertCountEqual(self.changed, [self.cage / name for name in guard.PATHS])
        self.assertEqual(len(self.changed), 14)

    def test_only_drifted(self):
        self.owners.update({self.cage / path: self.runtime for path in guard.PATHS})
        target = self.cage / "var/spool"
        self.owners[target] = self.deploy
        self.inspect()
        self.assertEqual(self.changed, [target])

    def test_symlink(self):
        target = self.cage / "var/php/apm/db"
        target.rmdir()
        target.symlink_to(self.home / "httpdocs")
        with self.assertRaises(OSError):
            self.inspect()
        self.assertFalse(self.changed)

    def test_submount(self):
        with patch.object(guard, "mount_id", side_effect=[1, 1, 1, 2]):
            with self.assertRaises(ValueError):
                self.inspect()
        self.assertFalse(self.changed)

    def test_unknown_owner(self):
        self.owners[self.cage / "var/php/apm/db"] = 0
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertFalse(self.changed)

    def test_missing_required(self):
        (self.cage / "var/spool/cron").rmdir()
        with self.assertRaises(FileNotFoundError):
            self.inspect()
        self.assertFalse(self.changed)

    def test_ambiguous_home(self):
        self.users["third"] = SimpleNamespace(pw_dir=str(self.home), pw_name="third", pw_uid=11003)
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertFalse(self.changed)

    def test_both_enabled(self):
        with patch.object(guard, "status", return_value="Enabled"):
            with self.assertRaises(ValueError):
                self.inspect()
        self.assertFalse(self.changed)

    def test_wrong_cage_owner(self):
        self.owners[self.cage] = self.deploy
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertFalse(self.changed)

    def inspect_top(self, apply=True, gid=None):
        if gid is None:
            gid = self.cage.stat().st_gid
        group = SimpleNamespace(gr_gid=gid)
        with patch.object(guard.grp, "getgrnam", return_value=group):
            return guard.inspect_site(self.domain, "runtime", "deploy", apply,
                                      include_cagefs=True)

    def test_opt_in_is_local_to_one_entry(self):
        entries = guard.parse(["one.example a b include-cagefs", "two.example x y"])
        self.assertEqual(entries["one.example"], ("a", "b", True))
        self.assertEqual(entries["two.example"], ("x", "y", False))
        with self.assertRaises(ValueError):
            guard.parse(["one.example a b include-all"])

    def test_top_last_and_idempotent(self):
        self.owners[self.cage] = self.deploy
        self.cage.chmod(0o771)
        self.assertEqual(self.inspect_top(False), 1)
        self.assertFalse(self.changed)
        self.assertEqual(self.inspect_top(), 0)
        self.assertEqual(self.inspect_top(), 0)
        self.assertEqual(self.changed[-1], self.cage)
        self.assertEqual(len(self.changed), 15)
        self.assertNotIn(self.home, self.changed)

    def test_top_reject_foreign_owner_mode_group_or_home(self):
        self.cage.chmod(0o771)
        self.owners[self.cage] = 0
        with self.assertRaises(ValueError):
            self.inspect_top()
        self.owners[self.cage] = self.deploy
        with self.assertRaises(ValueError):
            self.inspect_top(gid=self.cage.stat().st_gid + 1)
        self.owners[self.home] = self.runtime
        with self.assertRaises(ValueError):
            self.inspect_top()
        self.owners[self.home] = self.deploy
        self.cage.chmod(0o777)
        with self.assertRaises(ValueError):
            self.inspect_top()
        self.assertFalse(self.changed)

    def test_top_reject_mount_and_bad_child_before_writing(self):
        self.owners[self.cage] = self.deploy
        self.cage.chmod(0o771)
        with patch.object(guard, "mount_id", side_effect=[1, 2]):
            with self.assertRaises(ValueError):
                self.inspect_top()
        self.owners[self.cage / "var/php/apm/db"] = 0
        with self.assertRaises(ValueError):
            self.inspect_top()
        self.assertFalse(self.changed)

    def test_bad_config(self):
        for rules in ([], ["../test runtime deploy"], ["example.com x x"],
                      ["example.com a b"]*2, ["example.com -bad b"]):
            with self.assertRaises(ValueError):
                guard.parse(rules)

    def test_race(self):
        def change_owner(user):
            self.owners[self.cage / "var/php/apm/db"] = 0
            return "Enabled" if user == "runtime" else "Disabled"
        with patch.object(guard, "status", side_effect=change_owner):
            with self.assertRaises(ValueError):
                self.inspect()
        self.assertFalse(self.changed)


if __name__ == "__main__":
    unittest.main()
