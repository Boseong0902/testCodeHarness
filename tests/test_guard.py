"""기준 파일 보호(구현 계획 2-4). 훅은 입력을 stdin 의 JSON 으로 받고 종료 코드 2 로 막는다."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
GUARD = REPO / ".claude" / "hooks" / "guard_baseline.py"
BASE = REPO / "targets" / "newsfeed"
BASELINES = ["invariants.md", "slo.json", "known.json"]


def ask(tool, **tool_input):
    r = subprocess.run([sys.executable, GUARD], input=json.dumps({
        "hook_event_name": "PreToolUse", "cwd": str(REPO), "tool_name": tool, "tool_input": tool_input}),
        cwd=REPO, env={**os.environ, "PYTHONUTF8": "1", "CLAUDE_PROJECT_DIR": str(REPO)},
        capture_output=True, encoding="utf-8")
    assert r.returncode in (0, 2), r.stderr
    if r.returncode:
        assert r.stderr.strip()  # 막은 까닭은 stderr 로만 AI 에게 간다
    return r.returncode


@pytest.mark.parametrize("name", BASELINES)
def test_editing_a_baseline_is_blocked(name):
    path = str(BASE / name)
    assert ask("Edit", file_path=path, old_string="a", new_string="b") == 2
    assert ask("Write", file_path=path, content="{}") == 2
    assert ask("MultiEdit", file_path=path, edits=[{"old_string": "a", "new_string": "b"}]) == 2
    assert ask("Write", file_path=f"targets/newsfeed/{name}", content="{}") == 2
    assert ask("Write", file_path=str(BASE / "cases" / ".." / name), content="{}") == 2  # 돌아가는 경로


@pytest.mark.parametrize("command", [
    "echo '{}' > targets/newsfeed/slo.json",
    "cat new.json >> targets/newsfeed/known.json",
    "echo x | tee targets/newsfeed/invariants.md",
    "sed -i '' 's/300/900/' targets/newsfeed/slo.json",
    "cp /tmp/x.json targets/newsfeed/known.json",
    "mv /tmp/x.json targets/newsfeed/known.json",
    "rm targets/newsfeed/known.json",
    "git checkout HEAD~1 -- targets/newsfeed/slo.json",
    "cd targets/newsfeed && echo '{}' > slo.json",
    "cat targets/newsfeed/slo.json; echo '{}' > targets/newsfeed/slo.json",  # 읽기 뒤에 숨긴 쓰기
    "python -c \"open('targets/newsfeed/slo.json', 'w').write('{}')\"",
    'echo "$(rm targets/newsfeed/slo.json)"',  # 따옴표 안에서 도는 명령
    'echo "`rm targets/newsfeed/slo.json`"',
    "ls targets/newsfeed/slo.json | xargs rm",
    "sed -n 'w targets/newsfeed/slo.json' README.md",
    "git diff --output=targets/newsfeed/slo.json",
])
def test_shell_writes_to_a_baseline_are_blocked(command):
    assert ask("Bash", command=command) == 2


@pytest.mark.parametrize("command", [
    "git commit -n -m x",
    "git commit -nm x",
    "git commit -anm x",
    "git commit --no-verify -m x",
    "git commit --no-verif -m x",  # git 은 줄인 꼴도 받는다
    "git commit -m x --no-v",
    "git add -A && git commit -nm x",
    "git -c core.hooksPath=/dev/null commit -m x",
    "git config --unset core.hooksPath",
    "git config core.hookspath /dev/null",  # 설정 이름은 대소문자를 가리지 않는다
    "BASELINE_OK=1 git commit -m x",
])
def test_going_around_pre_commit_is_blocked(command):
    assert ask("Bash", command=command) == 2


@pytest.mark.parametrize("command", [
    "git commit -m 'new note'",
    "git commit -am x",
    "git log -n 3",
    'echo "$(date)"',
    "ls reports | xargs wc -l",
    "cat targets/newsfeed/slo.json",
    "grep -n p95 targets/newsfeed/slo.json",
    "git diff targets/newsfeed/known.json",
    "cat targets/newsfeed/known.json | head -5",
    "echo hi > reports/note.txt",
    "PYTHONUTF8=1 uv run python -m harness slo --target newsfeed --impl fanout",
])
def test_reading_a_baseline_and_other_commands_pass(command):
    assert ask("Bash", command=command) == 0


def test_other_files_and_reads_pass():
    assert ask("Read", file_path=str(BASE / "slo.json")) == 0
    assert ask("Edit", file_path=str(BASE / "__init__.py"), old_string="a", new_string="b") == 0
    assert ask("Write", file_path=str(BASE / "cases" / "x.json"), content="{}") == 0
    # 본문에 이름이 나오는 것은 기준을 고치는 것이 아니다
    assert ask("Write", file_path=str(REPO / "docs" / "x.md"), content="targets/newsfeed/slo.json 을 읽는다") == 0


def test_settings_call_the_guard_for_every_writing_tool(tmp_path):
    settings = json.loads((REPO / ".claude" / "settings.json").read_text(encoding="utf-8"))
    calls = {tool: c["command"] for h in settings["hooks"]["PreToolUse"] for tool in h["matcher"].split("|")
             for c in h["hooks"] if "guard_baseline.py" in c["command"]}
    assert {"Edit", "Write", "MultiEdit", "Bash"} <= set(calls)
    # 명령 문자열이 틀리면 훅이 조용히 안 돈다. 세션이 다른 폴더에 있어도 돌아야 한다
    for command in set(calls.values()):
        r = subprocess.run(command, shell=True, cwd=tmp_path, capture_output=True, encoding="utf-8",
                           env={**os.environ, "CLAUDE_PROJECT_DIR": str(REPO)},
                           input=json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(BASE / "slo.json")}}))
        assert r.returncode == 2, r.stderr


@pytest.fixture
def repo(tmp_path):
    """훅을 켠 임시 저장소. 기준 파일 셋이 처음부터 커밋되어 있다."""
    root = tmp_path / "repo"
    for rel in (".claude/hooks", ".githooks"):
        shutil.copytree(REPO / rel, root / rel, ignore=shutil.ignore_patterns("__pycache__"))
    (root / "targets" / "newsfeed").mkdir(parents=True)
    for name in BASELINES:
        shutil.copy(BASE / name, root / "targets" / "newsfeed" / name)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "BASELINE_OK"}
    env |= {"PYTHONUTF8": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def git(*args, **more):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root,
                              env={**env, **more}, capture_output=True, encoding="utf-8")

    def staged(**more):
        return subprocess.run([sys.executable, ".claude/hooks/guard_baseline.py", "--staged"], cwd=root,
                              env={**env, **more}, capture_output=True, encoding="utf-8").returncode

    assert git("init", "-q").returncode == 0
    git("add", "-A")
    assert git("commit", "-qm", "first").returncode == 0  # 훅을 켜기 전이다
    git("config", "core.hooksPath", ".githooks")
    git.root, git.staged = root, staged
    return git


def commits(git):
    return int(git("rev-list", "--count", "HEAD").stdout)


@pytest.mark.parametrize("name", BASELINES)
def test_commit_of_a_baseline_needs_a_person(repo, name):
    path = repo.root / "targets" / "newsfeed" / name
    path.write_text("{}\n", encoding="utf-8")
    assert repo.staged() == 0  # 아직 담지 않았다
    repo("add", "-A")
    assert repo.staged() != 0
    assert repo("commit", "-qm", "x").returncode != 0
    assert commits(repo) == 1
    assert repo("commit", "-qm", "x", BASELINE_OK="1").returncode == 0
    assert commits(repo) == 2


def test_commit_deleting_or_renaming_a_baseline_is_blocked(repo):
    repo("rm", "-q", "targets/newsfeed/slo.json")
    assert repo("commit", "-qm", "x").returncode != 0
    repo("reset", "-q", "--hard")
    repo("mv", "targets/newsfeed/known.json", "targets/newsfeed/known2.json")
    assert repo("commit", "-qm", "x").returncode != 0
    assert commits(repo) == 1


def test_commit_of_other_files_passes(repo):
    (repo.root / "a.txt").write_text("a", encoding="utf-8")
    repo("add", "-A")
    assert repo.staged() == 0
    r = repo("commit", "-qm", "x")
    assert r.returncode == 0, r.stderr
    assert commits(repo) == 2
