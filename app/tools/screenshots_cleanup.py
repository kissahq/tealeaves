"""Takes the folders of finished pull requests out of the pictures' repository, and says when that has grown too big (#597).

    python3 app/tools/screenshots_cleanup.py     # a dry run: .github/workflows/screenshots-cleanup.yml runs it every day

A folder pr-<N> goes once its pull request has been closed for 30 days. Any other folder goes 30 days after its last commit,
unless a branch still has its name. The folder main, the folders of open pull requests and those that keep.txt in that
repository names always stay. Only the newest commit loses the folders: a link to a picture by commit goes on working, and the
repository doesn't get smaller. So its size is checked too, as a new one has to take its place now and then.

It is a dry run, which changes nothing, unless REALLY is "on". It installs nothing and runs no shell, as it holds the key that
writes to that repository, and of a pull request it reads only the number, whether it is open and when it was closed.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "screenshots.yml"  # the repository's name is there alone
DAYS = 30
WARN, FAIL = 2, 5  # GB. GitHub recommends 10 at most
PLAIN = re.compile(r"[A-Za-z0-9._-]+")
# GitHub's published host key: https://api.github.com/meta
HOST = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
BY = ("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com")


class Stop(Exception):
    """Something isn't as it should be, so nothing may be taken out."""


def _run(*args: str, given: str | None = None, env: dict | None = None) -> str:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, input=given,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}).stdout


def github(path: str, pick: str) -> list[str]:
    """What the jq expression picks from every page of GitHub's answer, a line each."""
    return _run("gh", "api", "--paginate", path, "--jq", pick).splitlines()


def pull_requests(repo: str) -> dict[int, datetime | None]:
    """Number -> when it was closed, or None while it is open."""
    found = {}
    for line in github(f"repos/{repo}/pulls?state=all&per_page=100", '.[] | "\\(.number) \\(.state) \\(.closed_at)"'):
        number, state, closed = line.split(" ")
        found[int(number)] = None if state == "open" else datetime.fromisoformat(closed)
    if not found:
        raise Stop("GitHub's list of pull requests is empty")
    return found


def branch_folders(repo: str) -> set[str]:
    """The folder each branch's pictures would be in: the Screenshots workflow writes its name this way."""
    found = {re.sub(rb"[^A-Za-z0-9._-]", b"-", name.encode()).decode() for name in github(f"repos/{repo}/branches?per_page=100", ".[].name")}
    if "main" not in found:
        raise Stop("GitHub's list of branches doesn't have main")
    return found


def fate(name: str, pulls: dict[int, datetime | None], branches: set[str], keep: set[str], last_commit: Callable[[str], datetime],
         now: datetime) -> tuple[bool, str]:
    """Whether the folder goes, and why."""
    if name == "main":
        return False, "main's pictures"
    if name in keep:
        return False, "keep.txt names it"
    if not PLAIN.fullmatch(name):
        return False, "not a name that the workflow gives"
    number = re.fullmatch(r"pr-([1-9][0-9]*)", name)
    if number and int(number[1]) in pulls:
        since = pulls[int(number[1])]
        if since is None:
            return False, "its pull request is open"
        what = "its pull request was closed"
    elif name in branches:
        return False, "its branch is there"
    else:
        since, what = last_commit(name), "no such pull request or branch, and its last commit was"
    return now - since >= timedelta(days=DAYS), f"{what} {(now - since).days} days ago"


class Pictures:
    """A clone of the pictures' repository, with its history and without its pictures."""

    def __init__(self, repo: str, at: str):
        self.repo, self.at = repo, at
        _run("git", "clone", "-q", "--filter=blob:none", "--no-checkout", "--branch", "main", f"https://github.com/{repo}.git", at)
        self.entries = {}  # name -> how git lists it
        for line in self.git("ls-tree", "-z", "HEAD").split("\0")[:-1]:
            self.entries[line.partition("\t")[2]] = line
        self.folders = [name for name, line in self.entries.items() if line.split(" ")[1] == "tree"]

    def git(self, *args: str, **kw) -> str:
        return _run("git", "--literal-pathspecs", "-C", self.at, *args, **kw)

    def keep(self) -> set[str]:
        """The folders that always stay. Without the file nobody can say which, so then nothing goes."""
        if "keep.txt" not in self.entries:
            raise Stop(f"{self.repo} has no keep.txt, which names the folders that always stay")
        lines = (line.partition("#")[0].strip().strip("/") for line in self.git("show", "HEAD:keep.txt").splitlines())
        return {line for line in lines if line}

    def last_commit(self, name: str) -> datetime:
        return datetime.fromtimestamp(int(self.git("log", "-1", "--format=%ct", "HEAD", "--", name)), timezone.utc)

    def megabytes(self, name: str) -> float:
        """Asked of GitHub, as the clone doesn't have the files."""
        tree = self.entries[name].split("\t")[0].split(" ")[2]
        return sum(map(int, github(f"repos/{self.repo}/git/trees/{tree}?recursive=1", ".tree[].size // 0"))) / 1e6

    def take_out(self, names: list[str], key: str) -> bool:
        """Pushes a commit without these folders. False when somebody else pushed meanwhile, or GitHub didn't take it."""
        left = "".join(f"{line}\0" for name, line in self.entries.items() if name not in names)
        tree = self.git("mktree", "-z", "--missing", given=left).strip()
        commit = self.git(*BY, "commit-tree", tree, "-p", "HEAD", "-m", f"Clean-up: {len(names)} folders of finished work").strip()
        with tempfile.TemporaryDirectory() as ssh:
            (Path(ssh) / "hosts").write_text(HOST + "\n")
            (Path(ssh) / "key").touch(mode=0o600)
            (Path(ssh) / "key").write_text(key + "\n")
            try:
                self.git("push", "-q", f"git@github.com:{self.repo}.git", f"{commit}:refs/heads/main", env={
                    "GIT_SSH_COMMAND": f"ssh -i {ssh}/key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={ssh}/hosts"})
            except subprocess.CalledProcessError:
                return False
        return True


def clean_up(repo: str, pictures: str, say: Callable[[str], None], really: bool, past_half: bool, key: str) -> None:
    if really and not key:
        raise Stop("the clean-up is on, but there is no key for the pictures' repository")
    pulls, branches, now = pull_requests(repo), branch_folders(repo), datetime.now(timezone.utc)
    for again in range(1, 6):
        with tempfile.TemporaryDirectory() as at:
            there = Pictures(pictures, at)
            keep = there.keep()
            fates = {name: fate(name, pulls, branches, keep, there.last_commit, now) for name in there.folders}
            going = [name for name, (goes, _) in fates.items() if goes]
            sizes = {name: there.megabytes(name) for name in going}  # before anything is taken out, as it may fail
            too_many = 2 * len(going) > len(fates) and not past_half
            if really and going and not too_many and not there.take_out(going, key):
                time.sleep(again * 3)  # a run of the Screenshots workflow pushed meanwhile: look again
                continue
            done = really and not too_many
            say(f"### {len(going)} of {len(fates)} folders {'went' if done else 'would go'}\n")
            if not really:
                say("This was a dry run, so nothing was changed.\n")
            if going:
                say("| Folder | MB | Why |\n|---|---|---|")
                for name in going:
                    say(f"| {name} | {sizes[name]:.1f} | {fates[name][1]} |")
                say("")
            say("<details><summary>The folders that stay</summary>\n\n| Folder | Why |\n|---|---|")
            for name, (goes, why) in fates.items():
                if not goes:
                    say(f"| {name if PLAIN.fullmatch(name) else '(another name)'} | {why} |")
            say("\n</details>\n")
            for name in sorted(keep - set(fates)):
                say(f"keep.txt names {name if PLAIN.fullmatch(name) else 'something'}, but there is no such folder.\n")
            if too_many:
                half = "that is more than half of the folders. If the list is right, start the workflow by hand with past_half"
                if really:
                    raise Stop(half)
                say(f"A real run would stop here: {half}.\n")
            return
    raise Stop("GitHub didn't take the commit in five tries")


def check_size(pictures: str, say: Callable[[str], None]) -> None:
    [kilobytes] = github(f"repos/{pictures}", ".size")
    size = int(kilobytes) / 1024 ** 2
    say(f"### The pictures' repository is {size:.1f} GB\n")
    steps = "docs/developer/releasing.md has the steps for a new one"
    if size > FAIL:
        raise Stop(f"the pictures' repository is {size:.1f} GB, over {FAIL}. It is time for a new one: {steps}")
    if size > WARN:
        say(f"Over {WARN} GB. At {FAIL} GB this check fails, and it is time for a new one: {steps}.\n")
        print(f"::warning::The pictures' repository is {size:.1f} GB")


def main() -> int:
    repo, failed = os.environ["GITHUB_REPOSITORY"], 0
    pictures = f"{repo.split('/')[0]}/{re.search(r'^  PICTURES_REPOSITORY: ([\w.-]+)', WORKFLOW.read_text(), re.M)[1]}"
    key = os.environ.pop("DEPLOY_KEY", "")  # so that no program this starts gets it
    with open(os.environ.get("GITHUB_STEP_SUMMARY") or os.devnull, "a") as summary:
        def say(text: str) -> None:
            print(text)
            print(text, file=summary)

        for check in (lambda: check_size(pictures, say),  # first, so that it is said whatever happens to the folders
                      lambda: clean_up(repo, pictures, say, os.environ.get("REALLY") == "on", os.environ.get("PAST_HALF") == "true", key)):
            try:
                check()
            except (Stop, subprocess.CalledProcessError) as e:
                why = str(e) if isinstance(e, Stop) else f"{e.cmd[0]} failed, and its message is in the log"
                say(f"**Stopped: {why}.**\n")
                print(f"::error::{why}")
                failed = 1
    return failed


if __name__ == "__main__":
    sys.exit(main())
