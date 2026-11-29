#!/usr/bin/env python3
"""Release-channel helpers for the Forgejo workflows (deploy/README.md §Release flow).

    channel.py key [REV]                      the image input key of REV (default HEAD)
    channel.py pin COMPONENT TAG DIGEST       pin a channel's image component

`key` hashes the files the image is built from: every tracked file except those the
build never reads (.dockerignore's tests, docs, workflows and VERSION, plus deploy/).
Two commits with the same key build the same image, so build.yml retags instead of
rebuilding when only deploy/, tests or docs changed. Printed as 16 hex characters.

`pin` rewrites `newTag:` and `digest:` of the one image in
deploy/k8s/components/image-<channel>/kustomization.yaml, leaving its comments alone.
TAG is v<semver> or sha-<7 hex>; DIGEST is sha256:<64 hex>.
"""
import hashlib
import re
import subprocess
import sys
from pathlib import Path

IMAGE = "git.apj.dev/lordmuffin/agentbox"
TAG = re.compile(r"^(v\d+\.\d+\.\d+|sha-[0-9a-f]{7})$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# Not image inputs: never COPYed (.dockerignore drops tests/, workflows, *.md, VERSION
# and __init__.py) or not in the image at all (deploy/).
NOT_INPUTS = re.compile(r"^(tests/|deploy/|\.forgejo/|\.github/)|(^|/)VERSION$|\.md$|(^|/)__init__\.py$")


def key(rev="HEAD"):
    out = subprocess.run(["git", "ls-tree", "-r", "--full-tree", rev],
                         capture_output=True, text=True, check=True).stdout
    h = hashlib.sha256()
    for line in sorted(out.splitlines(), key=lambda l: l.split("\t", 1)[1]):
        meta, path = line.split("\t", 1)
        if NOT_INPUTS.search(path):
            continue
        mode, _, blob = meta.split()
        h.update(f"{mode} {blob} {path}\n".encode())
    return h.hexdigest()[:16]


def pin(component, tag, digest):
    if not TAG.match(tag):
        raise SystemExit(f"channel.py: tag {tag!r} is not v<semver> or sha-<7 hex>")
    if not DIGEST.match(digest):
        raise SystemExit(f"channel.py: digest {digest!r} is not sha256:<64 hex>")
    path = Path(component) / "kustomization.yaml"
    text = path.read_text()
    if text.count(f"- name: {IMAGE}\n") != 1:
        raise SystemExit(f"channel.py: {path} must list {IMAGE} exactly once")
    new, n_tag = re.subn(r"(?m)^(\s+newTag: ).*$", lambda m: m.group(1) + tag, text)
    new, n_dig = re.subn(r"(?m)^(\s+digest: ).*$", lambda m: m.group(1) + digest, new)
    if (n_tag, n_dig) != (1, 1):
        raise SystemExit(f"channel.py: {path} needs exactly one newTag and one digest")
    path.write_text(new)


def main(argv):
    if argv[:1] == ["key"] and len(argv) <= 2:
        print(key(*argv[1:]))
    elif argv[:1] == ["pin"] and len(argv) == 4:
        pin(*argv[1:])
    else:
        print(__doc__.split("\n\n", 2)[1], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
