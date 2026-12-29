#!/usr/bin/env python3
"""Determine whether this workflow run should deploy."""

import os
import subprocess


def should_deploy(event, before, after):
    if event == "workflow_dispatch":
        return True
    if event != "push":
        return False
    if not before or set(before) == {"0"}:
        command = ["git", "ls-tree", "-r", "--name-only", "-z", after]
    else:
        command = ["git", "diff", "--name-only", "--no-renames", "-z", before, after, "--"]
    paths = subprocess.check_output(command).split(b"\0")
    return any(path and not path.startswith(b"data/") for path in paths)


if __name__ == "__main__":
    deploy = should_deploy(os.environ["EVENT_NAME"], os.environ.get("BEFORE", ""), os.environ["AFTER"])
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"deploy={str(deploy).lower()}", file=output)
