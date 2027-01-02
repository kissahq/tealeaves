"""The clean-up of the pictures' repository (#597), on a repository on this disk, with a stand-in for GitHub's answers."""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "screenshots-cleanup.yml"
SCREENSHOTS = (ROOT / ".github" / "workflows" / "screenshots.yml").read_text()
PICTURES = yaml.safe_load(SCREENSHOTS)["env"]["PICTURES_REPOSITORY"]
TOOL = ROOT / "app" / "tools" / "screenshots_cleanup.py"
NOW = datetime.now(timezone.utc)

GH = f"""#!{sys.executable}
import json, pathlib, sys
at, path = pathlib.Path(__file__).parent, sys.argv[3]
assert sys.argv[1:3] == ["api", "--paginate"] and sys.argv[4] == "--jq", sys.argv
with open(at / "asked", "a") as f:
    print(json.dumps([path, sys.argv[5]]), file=f)
answers = json.loads((at / "answers").read_text())
[key] = [k for k in answers if path == k or k[-1] in "/?&" and path.startswith(k)]
if answers[key] is None:
    print("12 closed 2026-01-01T00:00:00Z")   # a first page, before it failed
    sys.exit("gh: HTTP 502")
for line in answers[key]:
    print(line)
"""


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


class Repo:
    def __init__(self, tmp: Path):
        self.tmp, self.bare = tmp, tmp / "owner" / f"{PICTURES}.git"
        self.pulls, self.branches, self.kilobytes = {}, ["main"], 60_000
        self.git("init", "-q", "--bare", "-b", "main", str(self.bare))
        for allowed in ("allowFilter", "allowAnySHA1InWant"):  # as on GitHub
            self.git("-C", str(self.bare), "config", f"uploadpack.{allowed}", "true")
        self.work = tmp / "work"
        self.git("clone", "-q", str(self.bare), str(self.work))
        self.tools = tmp / "tools"
        self.tools.mkdir()
        self.tool("gh", GH)
        self.tool("sleep", "#!/bin/bash\n")
        self.push("keep.txt", "# always\ndesign-631/   # the drawings of an issue\n")
        for folder in ("main", "design-631", "pr-1", "pr-2"):
            self.push(f"{folder}/people.webp", folder, 90)
        self.pulls = {1: None, 2: 3}

    def git(self, *args, **env) -> str:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, env={**os.environ, **env}).stdout.strip()

    def tool(self, name: str, text: str) -> None:
        (self.tools / name).write_text(text)
        (self.tools / name).chmod(0o755)

    def push(self, file: str, what: str, days: float = 0) -> None:
        (self.work / file).parent.mkdir(exist_ok=True)
        (self.work / file).write_text(what)
        when = ago(days).isoformat()
        self.git("-C", str(self.work), "add", ".")
        self.git("-C", str(self.work), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", file,
                 GIT_COMMITTER_DATE=when, GIT_AUTHOR_DATE=when)
        self.git("-C", str(self.work), "push", "-q", "origin", "HEAD:main")

    def folders(self) -> list[str]:
        return [f for f in self.git("-C", str(self.bare), "ls-tree", "-z", "--name-only", "main").split("\0") if f]

    def head(self) -> str:
        return self.git("-C", str(self.bare), "rev-parse", "main")

    def run(self, really: str = "on", **env) -> tuple[int, str]:
        """Runs the clean-up as the workflow does, and returns how it ended and what its summary says."""
        pulls = self.pulls and [f"{n} open null" if days is None else f"{n} closed {ago(days):%Y-%m-%dT%H:%M:%SZ}" for n, days in self.pulls.items()]
        (self.tools / "answers").write_text(json.dumps({
            "repos/owner/tealeaves/pulls?state=all&": pulls, "repos/owner/tealeaves/branches?": self.branches,
            f"repos/owner/{PICTURES}/git/trees/": [1_000_000, 500_000],
            **({} if self.kilobytes is None else {f"repos/owner/{PICTURES}": [self.kilobytes]})}))
        summary = Path(tempfile.mkdtemp(dir=self.tmp)) / "summary.md"
        done = subprocess.run([sys.executable, str(TOOL)], capture_output=True, text=True, cwd=self.tmp, env={
            **os.environ, "PATH": f"{self.tools}:{os.environ['PATH']}", "GITHUB_REPOSITORY": "owner/tealeaves",
            "GITHUB_STEP_SUMMARY": str(summary), "REALLY": really, "PAST_HALF": "false", "DEPLOY_KEY": "the key",
            "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": f"url.file://{self.tmp}/.insteadOf", "GIT_CONFIG_VALUE_0": "git@github.com:",
            "GIT_CONFIG_KEY_1": f"url.file://{self.tmp}/.insteadOf", "GIT_CONFIG_VALUE_1": "https://github.com/", **env})
        assert "Traceback" not in done.stderr and "the key" not in done.stdout + done.stderr, done.stderr
        self.log = done.stdout + done.stderr
        return done.returncode, summary.read_text()


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_a_pull_requests_folder_goes_30_days_after_it_was_closed(repo):
    for number, days in ((3, 29), (4, 31)):
        repo.push(f"pr-{number}/people.webp", "x", 90)
        repo.pulls[number] = days
    was = repo.head()
    code, said = repo.run()
    assert code == 0 and repo.folders() == ["design-631", "keep.txt", "main", "pr-1", "pr-2", "pr-3"]
    assert "### 1 of 6 folders went" in said and "| pr-4 | 1.5 | its pull request was closed 31 days ago |" in said
    assert "| pr-1 | its pull request is open |" in said and "| pr-3 | its pull request was closed 29 days ago |" in said
    at = ["-C", str(repo.bare)]
    assert repo.git(*at, "show", f"{was}:pr-4/people.webp") == "x" and repo.git(*at, "rev-parse", "main^") == was  # old links
    assert repo.git(*at, "show", "main:main/people.webp") == "main"
    before = repo.head()
    assert "### 0 of 5 folders went" in repo.run()[1] and repo.head() == before


def test_other_folders_go_30_days_after_their_last_commit_unless_a_branch_has_the_name(repo):
    for name, days in (("pr-190", 31), ("pr-198", 29), ("screens-old", 31), ("screens-new", 29), ("screens-there-", 31), ("a b", 31)):
        repo.push(f"{name}/people.webp", "x", days)
    repo.push("screens-again/a.webp", "x", 40)
    repo.push("screens-again/b.webp", "x", 2)
    repo.branches = ["main", "screens/there+"]
    code, said = repo.run()
    assert code == 0 and repo.folders() == ["a b", "design-631", "keep.txt", "main", "pr-1", "pr-198", "pr-2", "screens-again", "screens-new", "screens-there-"]
    assert "| screens-there- | its branch is there |" in said and "a b" not in said


def test_main_and_what_keep_txt_names_always_stay(repo):
    repo.push("pr-5/people.webp", "x", 90)
    repo.push("keep.txt", "design-631\npr-5\nnot-there\n")
    repo.pulls[5] = 400
    code, said = repo.run()
    assert code == 0 and "pr-5" in repo.folders() and "### 0 of 5" in said and "| pr-5 | keep.txt names it |" in said
    assert "keep.txt names not-there, but there is no such folder" in said


@pytest.mark.parametrize("variable", ["", "off", "true", "ON"])
def test_it_is_a_dry_run_unless_turned_on(repo, variable):
    repo.pulls[2] = 31
    before = repo.head()
    code, said = repo.run(variable, DEPLOY_KEY="")
    assert code == 0 and repo.head() == before
    assert "### 1 of 4 folders would go" in said and "dry run" in said and "| pr-2 | 1.5 |" in said


def _full(repo):
    repo.pulls.update({1: 31, 2: 31, 3: 31})
    repo.push("pr-3/people.webp", "x")


@pytest.mark.parametrize("break_it, why", [
    (lambda r: r.pulls.clear(), "list of pull requests is empty"),
    (lambda r: setattr(r, "pulls", None), "gh failed"),
    (lambda r: r.branches.clear(), "doesn't have main"),
    (lambda r: setattr(r, "branches", None), "gh failed"),
    (lambda r: (r.git("-C", str(r.work), "rm", "-q", "keep.txt"), r.push("main/a.webp", "x")), "has no keep.txt"),
    (_full, "more than half of the folders")])
def test_it_stops_and_changes_nothing_when_something_is_wrong(repo, break_it, why):
    repo.pulls[2] = 31  # would go
    break_it(repo)
    before = repo.head()
    code, said = repo.run()
    assert code == 1 and repo.head() == before and "**Stopped: " in said and why in said and "::error::" in repo.log


def test_more_than_half_goes_only_when_started_by_hand_for_it(repo):
    _full(repo)
    code, said = repo.run("")
    assert code == 0 and "A real run would stop here" in said and "pr-1" in repo.folders()
    code, said = repo.run(PAST_HALF="true")
    assert code == 0 and "### 3 of 5 folders went" in said and repo.folders() == ["design-631", "keep.txt", "main"]


def test_it_says_so_when_it_is_on_without_a_key(repo):
    code, said = repo.run(DEPLOY_KEY="")
    assert code == 1 and "there is no key" in said


def test_a_push_meanwhile_makes_it_look_again(repo):
    """A folder that keep.txt names since a moment ago stays, and the new pictures do too."""
    repo.pulls[2] = 31
    repo.push("pr-3/people.webp", "x", 90)
    repo.pulls[3] = 31
    (repo.work / "main/new.webp").write_text("new")
    (repo.work / "keep.txt").write_text("design-631\npr-2\n")
    repo.git("-C", str(repo.work), "add", ".")
    repo.git("-C", str(repo.work), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "meanwhile")
    real = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout.strip()
    repo.tool("git", f"""#!/bin/bash
if [[ " $* " = *" push "* ]] && [ ! -e "{repo.tmp}/done" ]; then
  touch "{repo.tmp}/done"; "{real}" -C "{repo.work}" push -q origin HEAD:main
fi
exec "{real}" "$@"
""")
    code, said = repo.run()
    assert code == 0 and "### 1 of 5 folders went" in said and (repo.tmp / "done").exists()
    assert repo.folders() == ["design-631", "keep.txt", "main", "pr-1", "pr-2"]
    assert repo.git("-C", str(repo.bare), "show", "main:main/new.webp") == "new"


@pytest.mark.parametrize("gb, code, says", [(1.9, 0, "is 1.9 GB"), (2.1, 0, "Over 2 GB"), (4.9, 0, "Over 2 GB"), (5.1, 1, "time for a new one")])
def test_it_says_when_the_repository_has_grown_too_big(repo, gb, code, says):
    repo.pulls[2], repo.kilobytes = 31, int(gb * 1024 ** 2)
    assert repo.run()[0] == code and "pr-2" not in repo.folders()  # the folders go all the same
    assert says in repo.log and ("::warning::" in repo.log) == (2 < gb < 5)


def test_of_a_pull_request_only_the_number_the_state_and_the_date_are_read(repo):
    repo.run()
    asked = [json.loads(line) for line in (repo.tools / "asked").read_text().splitlines()]
    [pick] = [pick for path, pick in asked if "/pulls" in path]
    assert set(re.findall(r"\.(\w+)", pick)) == {"number", "state", "closed_at"}
    assert "shell=True" not in TOOL.read_text()


def test_the_workflow_has_the_least_rights_and_gives_the_key_only_when_on():
    flow = yaml.safe_load(WORKFLOW.read_text())
    assert flow["permissions"] == {} and set(flow[True]) == {"schedule", "workflow_dispatch"}  # YAML reads "on" as True
    [job] = flow["jobs"].values()
    assert job["permissions"] == {"contents": "read", "pull-requests": "read"}
    checkout, step = job["steps"]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"]) and checkout["with"]["persist-credentials"] is False
    assert step["run"] == "python3 app/tools/screenshots_cleanup.py" and "${{" not in step["run"]
    assert step["env"]["DEPLOY_KEY"] == "${{ vars.PICTURES_CLEANUP == 'on' && secrets.PICTURES_DEPLOY_KEY || '' }}"
    host = re.search(r'^HOST = "(.+)"$', TOOL.read_text(), re.M)[1]
    assert f'echo "{host}"' in SCREENSHOTS  # the same host key in both
