#!/usr/bin/env python3
"""Write a source archive for independent staging review.

The archive contains the Cockpit source and synthetic fixtures only. It does
not include secrets, live data.json, state.json, or command stores.
"""
import os
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".git", "__pycache__", "var", "backups", "scratch"}
SKIP_NAMES = {
    "data.json",
    "state.json",
    "commands.json",
    "command_audit.jsonl",
    "command_pending.json",
    "commands.lock",
    "commands.frozen",
    ".session_secret",
    ".secret",
}
OUT = os.environ.get("COCKPIT_EXPORT") or os.path.join(ROOT, "var", "cockpit-staging-source.tar.gz")


def keep(path):
    rel = os.path.relpath(path, ROOT).replace("\\", "/")
    name = os.path.basename(path)
    if rel.startswith("sample/"):
        return True
    if name in SKIP_NAMES or name.endswith(".prev"):
        return False
    return True


def main():
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    included = []
    with tarfile.open(OUT, "w:gz") as archive:
        for dirpath, dirs, files in os.walk(ROOT):
            dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
            for name in files:
                path = os.path.join(dirpath, name)
                if not keep(path):
                    continue
                rel = os.path.relpath(path, ROOT)
                archive.add(path, arcname=rel)
                included.append(rel.replace("\\", "/"))
    included.sort()
    digest = __import__("hashlib").sha256(open(OUT, "rb").read()).hexdigest()
    print(OUT)
    print("sha256 " + digest)
    print("files " + str(len(included)))
    for name in included:
        print(name)


if __name__ == "__main__":
    main()
