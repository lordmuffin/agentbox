"""entrypoint.sh's start_cache_trim, run against a temporary folder.

The folder is /var/cache/agentbox in the pod (Go's build cache, Go's modules, npm's cache),
on a claim that enforces no size. Rules: a small cache is left alone without a word; a big one
loses its oldest build entries until it fits, and only when that is not enough all of npm, then all
of go-mod, each moved aside before it is deleted; it never leaves its folder; and it never delays,
fails or holds up the harness.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(os.environ.get("AGENTBOX_TEST_ROOT", Path(__file__).resolve().parents[1]))
ENTRYPOINT = ROOT / "entrypoint.sh"
KIB = 1024
PATH = f"{Path(sys.executable).parent}:/usr/bin:/bin"  # CI's python is not in /usr/bin
MAX = 1000 * KIB  # what the tests set as the limit, in bytes


class CacheTrim(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cache = self.tmp / "cache"
        self.cache.mkdir()
        self.outside = self.tmp / "outside"
        self.entry("ab/old-d", 900, age_days=9, root=self.outside)

    def entry(self, name, kib, age_days, root=None):
        path = (root or self.cache / "go-build") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * (kib * KIB))
        t = time.time() - age_days * 86400
        os.utime(path, (t, t))
        return path

    def run_trim(self, folder=None, steps='start_cache_trim "$2"; wait $cache_trim_pid', path=PATH, **env):
        folder = self.cache if folder is None else folder
        p = subprocess.run(
            ["bash", "-c", f'source "$1"; {steps}; echo started', "bash", str(ENTRYPOINT), str(folder)],
            env={"PATH": path, "HOME": str(self.tmp / "home"), "AGENTBOX_LIB": str(ROOT),
                 "AGENTBOX_CACHE_MAX_GB": str(MAX / KIB**3), **env},
            capture_output=True, text=True, timeout=60, cwd=self.tmp)
        self.assertEqual((p.returncode, p.stderr), (0, ""))  # `set -e` is on: nothing here may stop the start
        *lines, last = p.stdout.splitlines()
        self.assertEqual(last, "started")
        self.assertTrue((self.outside / "ab/old-d").exists(), "it left its folder")
        for line in lines:
            self.assertRegex(line, r"^agentbox: cache: ")
        self.assertLessEqual(len(lines), 1)
        return "".join(lines)

    def files(self):
        return {str(p.relative_to(self.cache)) for p in self.cache.rglob("*") if p.is_file()}

    def tops(self):
        return {p.name for p in self.cache.iterdir()}

    # -- size --------------------------------------------------------------------------------
    def test_small_or_empty_does_nothing_and_says_nothing(self):
        self.assertEqual(self.run_trim(), "")
        self.entry("ab/1-d", 400, 30)
        self.entry("cd/2-d", 400, 1)
        before = self.files()
        self.assertEqual(self.run_trim(), "")
        self.assertEqual(self.files(), before)

    def test_the_default_limit_is_20(self):
        self.entry("ab/1-d", 2000, 30)
        self.assertEqual(self.run_trim(AGENTBOX_CACHE_MAX_GB=""), "")
        self.assertEqual(len(self.files()), 1)
        self.assertIn("AGENTBOX_CACHE_MAX_GB=${AGENTBOX_CACHE_MAX_GB:-20}", ENTRYPOINT.read_text())

    def test_too_big_goes_oldest_first_and_stops_under_the_limit(self):
        for name, age in (("ff/1-d", 1), ("aa/4-d", 4), ("0b/3-a", 3), ("cd/2-d", 2)):
            self.entry(name, 400, age)
        out = self.run_trim()
        self.assertEqual(self.files(), {"go-build/ff/1-d", "go-build/cd/2-d"})
        self.assertIn("removed 2 ", out)

    def test_a_directory_entry_counts_and_goes_as_one(self):
        # Go keeps an executable as <hash>-d/<name> and touches the directory when it uses it.
        old = self.entry("aa/1-d/tool", 700, 9)
        os.utime(old.parent, (0, 0))
        self.entry("bb/2-d", 700, 1)
        self.run_trim()
        self.assertEqual(self.files(), {"go-build/bb/2-d"})
        self.assertFalse((self.cache / "go-build/aa/1-d").exists())

    def test_build_entries_alone_are_enough(self):
        self.entry("go-mod/x@v1/a.go", 400, 90, self.cache)
        self.entry("npm/_cacache/b", 400, 90, self.cache)
        self.entry("aa/1-d", 400, 1)
        out = self.run_trim()
        self.assertEqual(self.files(), {"go-mod/x@v1/a.go", "npm/_cacache/b"})
        self.assertIn("removed 1 ", out)
        self.assertNotIn("emptied", out)

    def test_npm_goes_next_and_modules_stay(self):
        self.entry("go-mod/x@v1/a.go", 600, 90, self.cache)
        self.entry("npm/_cacache/b", 600, 1, self.cache)
        self.entry("aa/1-d", 100, 1)
        out = self.run_trim()
        self.assertEqual(self.files(), {"go-mod/x@v1/a.go"})
        self.assertRegex(out, r"removed 1 .*emptied npm,")
        self.assertNotIn("still over", out)
        self.assertEqual(self.tops(), {"go-build", "go-mod"})
        self.assertEqual(self.run_trim(), "")  # it fits now: the next start has nothing to do

    def test_modules_go_last(self):
        self.entry("go-mod/x@v1/a.go", 1200, 1, self.cache)
        self.entry("npm/_cacache/b", 100, 90, self.cache)
        out = self.run_trim()
        self.assertEqual(self.tops(), set())
        self.assertIn("emptied npm and go-mod,", out)
        self.assertNotIn("build entries", out)  # there were none

    def test_gos_own_files_and_unknown_folders_count_but_stay(self):
        keep = [self.entry("fuzz/pkg/c", 10, 90), self.entry("trim.txt", 1, 90), self.entry("other/x", 1200, 90, self.cache)]
        self.entry("npm/b", 10, 1, self.cache)
        out = self.run_trim()
        self.assertEqual(self.files(), {str(p.relative_to(self.cache)) for p in keep})
        self.assertIn("still over", out)

    # -- emptying as a whole -------------------------------------------------------------------
    def read_only_modules(self, top="go-mod"):
        """Like Go's: files and directories without write permission, here the top one too."""
        self.entry(f"{top}/ex.org/x@v1/sub/a.go", 700, 1, self.cache)
        self.entry(f"{top}/ex.org/x@v1/b.go", 700, 1, self.cache)
        for path in [*(self.cache / top).rglob("*"), self.cache / top]:
            path.chmod(0o555 if path.is_dir() else 0o444)

    def test_read_only_modules(self):
        self.read_only_modules()
        self.assertIn("emptied go-mod,", self.run_trim())
        self.assertEqual(self.tops(), set())

    def test_a_cut_off_run_leaves_no_partial_cache_and_the_next_start_finishes_it(self):
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "cut.py").write_text(
            "import os, signal, sys\nreal, sys.argv = os.unlink, sys.argv[1:]\n"
            "def unlink(*a, **k):\n    real(*a, **k)\n    os.kill(os.getpid(), signal.SIGTERM)\n"
            "os.unlink = unlink\nexec(sys.stdin.read())\n")
        (fake / "python3").write_text(f'#!/bin/bash\nexec {sys.executable} {fake}/cut.py "$@"\n')
        (fake / "python3").chmod(0o755)
        self.read_only_modules()
        steps = 'start_cache_trim "$2"; wait "$cache_trim_pid" || echo "agentbox: cache: exit $?"'
        self.assertIn("exit 143", self.run_trim(steps=steps, path=f"{fake}:{PATH}"))
        (left,) = self.tops()  # half of it is still there, but not where Go looks
        self.assertEqual(len(self.files()), 1)
        self.assertNotIn(left, ("go-build", "go-mod", "npm"))
        self.assertFalse(left.startswith("."), "README's rm -rf /var/cache/agentbox/* would miss it")
        self.entry("go-mod/y@v1/a.go", 100, 1, self.cache)  # Go filled a new one meanwhile
        self.assertIn("cut off", self.run_trim())  # under the limit
        self.assertEqual(self.files(), {"go-mod/y@v1/a.go"})
        self.assertEqual(self.tops(), {"go-mod"})
        self.assertEqual(self.run_trim(), "")

    def test_a_leftover_goes_before_anything_is_measured(self):
        self.entry("removing-x/npm/a", 1200, 1, self.cache)
        self.entry("aa/1-d", 400, 9)
        self.run_trim()
        self.assertEqual(self.files(), {"go-build/aa/1-d"})

    def test_a_limit_that_is_no_number_changes_nothing(self):
        self.entry("aa/1-d", 2000, 9)
        for bad in ("lots", "0", "-1", "nan"):
            self.assertIn("AGENTBOX_CACHE_MAX_GB", self.run_trim(AGENTBOX_CACHE_MAX_GB=bad))
            self.assertEqual(len(self.files()), 1)

    # -- never outside -------------------------------------------------------------------------
    def test_refuses_an_empty_relative_or_linked_path(self):
        (self.tmp / "go-build").symlink_to(self.outside)  # what "" and "." would find, from this cwd
        link, parent = self.tmp / "link", self.tmp / "parent"
        real = self.tmp / "real/go-build"
        real.mkdir(parents=True)
        self.entry("aa/1-d", 2000, 9, real)
        link.symlink_to(real.parent)
        parent.symlink_to(self.tmp)
        for folder in ("", ".", "real", link, f"{link}/", parent / "real", f"{self.tmp}/cache/../real"):
            with self.subTest(folder=str(folder)):
                self.assertIn("refused", self.run_trim(folder))
                self.assertTrue((real / "aa/1-d").exists())

    def test_a_missing_folder_is_no_error(self):
        self.assertEqual(self.run_trim(self.tmp / "none"), "")

    def test_links_inside_are_not_followed(self):
        self.entry("aa/1-d", 1200, 9)
        (self.cache / "go-build/ab").symlink_to(self.outside / "ab")
        (self.cache / "go-build/aa/0-d").symlink_to(self.outside / "ab/old-d")
        (self.cache / "go-build/aa/2-d").symlink_to(self.outside)
        self.run_trim()  # checks the outside file itself
        shutil.rmtree(self.cache / "go-build")
        (self.cache / "go-build").symlink_to(self.outside)
        self.entry("go-mod/big", 2000, 9, self.cache)
        self.run_trim()

    def test_links_in_npm_and_modules_are_not_followed(self):
        (self.outside / "ab").chmod(0o555)
        self.addCleanup((self.outside / "ab").chmod, 0o755)
        for top in ("npm", "go-mod", "removing-x"):
            self.entry(f"{top}/big", 1200, 1, self.cache)
            (self.cache / top / "dir").symlink_to(self.outside / "ab")
            (self.cache / top / "file").symlink_to(self.outside / "ab/old-d")
        self.run_trim()  # checks the outside file itself
        self.assertEqual(self.tops(), set())
        self.assertEqual((self.outside / "ab").stat().st_mode & 0o777, 0o555)
        # Nor when a cache, or what looks like a leftover, is itself a link.
        for top in ("npm", "go-mod", "removing-y"):
            (self.cache / top).symlink_to(self.outside)
        self.entry("other/x", 1200, 1, self.cache)
        self.assertIn("still over", self.run_trim())
        self.assertEqual((self.outside / "ab").stat().st_mode & 0o777, 0o555)

    def test_main_names_the_pods_folder_and_the_base_puts_the_caches_there(self):
        main = ENTRYPOINT.read_text().split("\nmain() {", 1)[1]
        calls = [l.strip() for l in main.splitlines() if "start_cache_trim" in l]
        self.assertEqual(calls, ["start_cache_trim /var/cache/agentbox || true"])
        self.assertLess(main.index("  install_lifeos || true\n"), main.index("start_cache_trim"))
        base = (ROOT / "deploy/k8s/base/statefulset.yaml").read_text()
        self.assertIn("- name: GOCACHE\n              value: /var/cache/agentbox/go-build\n", base)

    # -- never in the way ------------------------------------------------------------------------
    def slow_python(self):
        """A PATH whose python3 hangs as the clean-up and is the real one for anything else."""
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "python3").write_text(f'#!/bin/bash\n[[ $1 == - ]] && exec sleep 30\nexec {sys.executable} "$@"\n')
        (fake / "python3").chmod(0o755)
        return f"{fake}:{PATH}"

    def test_it_does_not_delay_the_start(self):
        t0 = time.monotonic()
        self.run_trim(steps='start_cache_trim "$2"; kill "$cache_trim_pid"', path=self.slow_python())
        self.assertLess(time.monotonic() - t0, 10)

    def test_shutdown_ends_it(self):
        t0 = time.monotonic()
        pid = self.tmp / "pid"
        steps = f'start_cache_trim "$2"; echo "$cache_trim_pid" >{pid}; (shutdown 0) >/dev/null; wait "$cache_trim_pid" || echo "$?" >>{pid}'
        self.run_trim(steps=steps, path=self.slow_python(), AGENTBOX_RUNTIME_DIR=str(self.tmp))
        self.assertLess(time.monotonic() - t0, 10)
        number, code = pid.read_text().split()
        self.assertEqual(code, "143")  # SIGTERM reached the clean-up itself, no child is left
        self.assertFalse(Path(f"/proc/{number}").exists())

    def test_a_failure_is_one_line(self):
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "python3").write_text("#!/bin/bash\nexit 3\n")
        (fake / "python3").chmod(0o755)
        self.run_trim(steps='start_cache_trim "$2"; wait "$cache_trim_pid" || true', path=f"{fake}:{PATH}")


if __name__ == "__main__":
    unittest.main()
