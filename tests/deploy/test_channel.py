"""deploy/channel.py: the image input key build.yml retags by, and the channel pin.

- `key` changes when anything the image is built from changes, and only then: a
  deploy/-, tests-, docs-, workflow- or VERSION-only commit keeps the key, so build.yml
  retags the image it already has instead of rebuilding.
- `pin` rewrites one channel component's newTag and digest and nothing else, and refuses
  a tag or digest that would leave a moving or unpinned image on a deploy branch.
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHANNEL = ROOT / "deploy/channel.py"
COMPONENTS = ROOT / "deploy/k8s/components"
DIGEST = "sha256:" + "ab" * 32


def run(*args, cwd=None):
    return subprocess.run(["python3", str(CHANNEL), *args], cwd=cwd, capture_output=True, text=True)


class Key(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        for rel, text in {"Dockerfile": "FROM x\n", "entrypoint.sh": "#!/bin/sh\n", "VERSION": "0.1.0\n",
                          "README.md": "r\n", "tests/test_x.py": "", "deploy/k8s/base/a.yaml": "a: 1\n",
                          ".forgejo/workflows/b.yml": "on: push\n", ".github/workflows/b.yml": "on: push\n"}.items():
            self.write(rel, text)
        self.commit()
        self.first = self.key()

    def git(self, *args):
        subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(self.repo), *args], check=True, capture_output=True,
                       env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin", "HOME": str(self.repo)})

    def write(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")

    def key(self, rev="HEAD"):
        r = run("key", rev, cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_is_sixteen_hex(self):
        self.assertRegex(self.first, r"^[0-9a-f]{16}$")

    def test_unchanged_by_what_the_image_never_reads(self):
        for rel in ("VERSION", "README.md", "tests/test_x.py", "deploy/k8s/base/a.yaml",
                    ".forgejo/workflows/b.yml", ".github/workflows/b.yml", "docs/new.md", "tests/__init__.py"):
            with self.subTest(rel=rel):
                self.write(rel, "changed\n")
                self.commit()
                self.assertEqual(self.key(), self.first)

    def test_changed_by_an_image_input(self):
        for rel in ("Dockerfile", "entrypoint.sh", "new-script.sh"):
            with self.subTest(rel=rel):
                self.write(rel, f"{rel} changed\n")
                self.commit()
                self.assertNotEqual(self.key(), self.first)

    def test_changed_by_a_mode_change(self):
        (self.repo / "entrypoint.sh").chmod(0o755)
        self.commit()
        self.assertNotEqual(self.key(), self.first)

    def test_reads_the_named_commit_not_the_worktree(self):
        self.write("Dockerfile", "FROM y\n")
        self.assertEqual(self.key(), self.first)
        self.commit()
        self.assertEqual(self.key("HEAD~1"), self.first)


class Pin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "image-lab"
        shutil.copytree(COMPONENTS / "image-lab", self.dir)
        self.before = (self.dir / "kustomization.yaml").read_text()

    def text(self):
        return (self.dir / "kustomization.yaml").read_text()

    def test_rewrites_tag_and_digest_only(self):
        r = run("pin", str(self.dir), "sha-0123abc", DIGEST)
        self.assertEqual(r.returncode, 0, r.stderr)
        after = self.text()
        self.assertIn("    newTag: sha-0123abc\n", after)
        self.assertIn(f"    digest: {DIGEST}\n", after)
        changed = [(a, b) for a, b in zip(self.before.splitlines(), after.splitlines()) if a != b]
        self.assertEqual(len(changed), 2, changed)
        self.assertEqual(len(self.before.splitlines()), len(after.splitlines()))

    def test_takes_a_release_tag(self):
        self.assertEqual(run("pin", str(self.dir), "v1.2.3", DIGEST).returncode, 0)
        self.assertIn("newTag: v1.2.3\n", self.text())

    def test_refuses_moving_tags_and_bad_digests(self):
        for tag, digest in (("latest", DIGEST), ("v1", DIGEST), ("sha-0123ab", DIGEST),
                            ("${TAG}", DIGEST), ("v1.2.3", "sha256:abc"), ("v1.2.3", "")):
            with self.subTest(tag=tag, digest=digest):
                r = run("pin", str(self.dir), tag, digest)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(self.text(), self.before)

    def test_refuses_a_component_without_exactly_one_image(self):
        (self.dir / "kustomization.yaml").write_text(self.before + self.before.split("images:\n", 1)[1])
        self.assertNotEqual(run("pin", str(self.dir), "v1.2.3", DIGEST).returncode, 0)

    def test_usage(self):
        self.assertEqual(run().returncode, 2)
        self.assertEqual(run("pin", "x").returncode, 2)

    def test_both_channel_components_are_pinnable(self):
        for channel in ("live", "lab"):
            text = (COMPONENTS / f"image-{channel}/kustomization.yaml").read_text()
            self.assertEqual(text.count("- name: git.apj.dev/lordmuffin/agentbox\n"), 1)
            self.assertEqual(text.count("    newTag: "), 1)
            self.assertEqual(text.count("    digest: "), 1)


if __name__ == "__main__":
    unittest.main()
