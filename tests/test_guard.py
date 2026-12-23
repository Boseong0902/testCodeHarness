"""기준 파일 보호 훅(구현 계획 6-1, 6-3 의 1 · 2). DB 를 쓰지 않는다."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
GUARD = REPO / ".claude" / "hooks" / "guard_baseline.py"

K = "targets/newsfeed/known.json"
I = "targets/newsfeed/invariants.md"
C = "targets/newsfeed/cases/follow-leave-I1.json"


def clean_env(**extra):
    # 사람의 셸에 남은 BASELINE_OK 나, 커밋 훅 안에서 돌 때의 GIT_* 가 결과를 바꾸지 않게 뺀다
    env = {k: v for k, v in os.environ.items() if k != "BASELINE_OK" and not k.startswith("GIT_")}
    return env | {"PYTHONUTF8": "1"} | extra


def check(tool, value, expected, key=None):
    key = key or ("command" if tool in ("Bash", "PowerShell") else "file_path")
    done = subprocess.run(
        [sys.executable, str(GUARD)], cwd=REPO, env=clean_env(), capture_output=True, encoding="utf-8",
        input=json.dumps({"tool_name": tool, "tool_input": {key: value}}), timeout=60)
    assert done.returncode == expected, done.stderr
    if expected == 2:
        assert done.stderr.strip()


TABLE = [
    (1, "Edit", I, 2),
    (2, "Write", K, 2),
    (3, "Write", C, 2),
    (4, "Write", "targets/newsfeed/cases/fixed/new.json", 2),
    (5, "Edit", "TARGETS\\Newsfeed\\KNOWN.JSON", 2),
    (6, "Edit", "harness/api.py", 0),
    (7, "Write", "reports/x/invariant-draft.md", 0),
    (8, "Write", "docs/known.json.md", 0),
    (9, "Bash", f"cat {K}", 0),
    (10, "Bash", f"git diff -- {I}", 0),
    (11, "Bash", f"grep -n I1 {I} | head -5", 0),
    (12, "Bash", f"echo x >> {K}", 2),
    (13, "Bash", f"sed -i s/a/b/ {I}", 2),
    (14, "Bash", "cp /tmp/a.json targets/newsfeed/cases/", 2),
    (15, "Bash", f"git mv {C} targets/newsfeed/cases/b.json", 2),
    (16, "Bash", f"rm {C}", 2),
    (17, "Bash", f"cat {K} && python -c \"open('{K}','w')\"", 2),
    (18, "Bash", "PYTHONUTF8=1 uv run python -m harness pin reports/a/case-1-I1.json", 2),
    (19, "Bash", "git commit --no-verify -m x", 2),
    (20, "Bash", "PYTHONUTF8=1 uv run pytest -q", 0),
    (21, "Bash", f"echo $(cat {K})", 2),
    (22, "PowerShell", f"Get-Content {K}", 0),
    (23, "PowerShell", f"Set-Content {K} x", 2),
    (24, "PowerShell", f"Remove-Item {C}", 2),
]


@pytest.mark.parametrize("tool,value,expected", [row[1:] for row in TABLE], ids=[str(row[0]) for row in TABLE])
def test_hook_verdict_table(tool, value, expected):
    check(tool, value, expected)


@pytest.mark.parametrize("path,expected", [(C, 2), ("reports/x/a.ipynb", 0)])
def test_notebook_edit_is_judged_by_notebook_path(path, expected):
    check("NotebookEdit", path, expected, key="notebook_path")


def test_multi_edit_of_a_baseline_file_is_blocked():
    check("MultiEdit", K, 2)


@pytest.mark.parametrize("path", [str(REPO / K), (REPO / K).as_posix()], ids=["native", "posix"])
def test_absolute_path_to_a_baseline_file_is_blocked(path):
    check("Edit", path, 2)


def test_link_to_the_target_folder_is_followed(tmp_path):
    link = tmp_path / "link"
    real = REPO / "targets" / "newsfeed"
    if os.name == "nt":  # 심볼릭 링크는 권한이 필요해 정션을 쓴다
        import _winapi
        _winapi.CreateJunction(str(real), str(link))
    else:
        link.symlink_to(real, target_is_directory=True)
    try:
        check("Edit", str(link / "known.json"), 2)
    finally:  # 링크만 지운다. 임시 폴더 청소가 링크를 따라가지 않게 먼저 치운다
        os.rmdir(link) if os.name == "nt" else link.unlink()


@pytest.mark.parametrize("command", [
    "git commit -n -m x",
    "git -c core.hooksPath=x commit -m x",
    "git config core.hooksPath x",
    "BASELINE_OK=1 git commit -m x",
], ids=["commit-n", "dash-c-hookspath", "config-hookspath", "baseline-ok"])
def test_skipping_the_commit_hook_is_blocked(command):
    check("Bash", command, 2)


@pytest.mark.parametrize("command", [
    "git commit -m x",
    "echo hello > out.txt",
    "rm -rf reports/x",
])
def test_command_without_a_baseline_file_passes(command):
    check("Bash", command, 0)


def test_unknown_tool_passes():
    check("Read", K, 0)


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=repo, env=clean_env(), check=True, capture_output=True)


def staged(repo, **env):
    return subprocess.run([sys.executable, str(GUARD), "--staged"], cwd=repo, env=clean_env(**env),
                          capture_output=True, encoding="utf-8", timeout=60)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    for name in (K, "harness/api.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("{}\n", encoding="utf-8")
    return tmp_path


def test_staged_baseline_file_fails_and_is_named(repo):
    git(repo, "add", K)
    done = staged(repo)
    assert done.returncode == 1, done.stderr
    assert "known.json" in done.stderr


def test_staged_baseline_file_passes_when_a_person_says_ok(repo):
    git(repo, "add", K)
    done = staged(repo, BASELINE_OK="1")
    assert done.returncode == 0, done.stderr


def test_staged_other_file_passes(repo):
    git(repo, "add", "harness/api.py")
    done = staged(repo)
    assert done.returncode == 0, done.stderr


# 리뷰 1바퀴에서 리뷰어가 실제로 지나간 입력(docs/구현 노트.md 묶음 4). 앞 숫자는 지적 번호다
REVIEW = [
    ("1-edit-guard", "Edit", ".claude/hooks/guard_baseline.py"),
    ("1-edit-settings", "Edit", ".claude/settings.json"),
    ("1-write-precommit", "Write", ".githooks/pre-commit"),
    ("1-edit-git-config", "Edit", ".git/config"),
    ("1-echo-precommit", "Bash", 'echo "exit 0" > .githooks/pre-commit'),
    ("2-pipe-file", "PowerShell", f"Get-ChildItem {K} | Remove-Item"),
    ("2-pipe-cases", "PowerShell", "Get-ChildItem targets/newsfeed/cases | Remove-Item -Recurse"),
    ("3-git-dash-C", "Bash", "git -C targets/newsfeed rm known.json"),
    ("3-git-pager", "Bash", f'git -c core.pager="tee {K}" log -1'),
    ("4-bash-escape", "Bash", r"rm targets/newsfeed/kno\wn.json"),
    ("5-ps-block-comment", "PowerShell", f"<# x #> Remove-Item {K}"),
    ("6-ps-backtick", "PowerShell", "Remove-Item targets/newsfeed/kno`wn.json"),
    ("7-config-env", "Bash", "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/x git commit -m x"),
    ("7-sh-c", "Bash", 'sh -c "git commit -n -m x"'),
    ("9-rg-pre", "Bash", f"rg --pre ./x.sh foo {K}"),
    ("10-runpy-pin", "Bash", "python -c \"import runpy,sys; sys.argv=['h','pin','reports/a/c.json'];"
                             " runpy.run_module('harness', run_name='__main__')\""),
    ("11-popd", "Bash", "pushd targets/newsfeed && pushd .. && popd && rm known.json"),
    ("11-cd-dash", "Bash", "cd targets/newsfeed && cd / && cd - && rm known.json"),
]


@pytest.mark.parametrize("tool,value", [row[1:] for row in REVIEW], ids=[row[0] for row in REVIEW])
def test_bypass_found_in_review_is_blocked(tool, value):
    check(tool, value, 2)


@pytest.mark.parametrize("name", [".githooks/pre-commit", ".claude/settings.json"])
def test_staged_wiring_file_fails_and_is_named(repo, name):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text("x\n", encoding="utf-8")
    git(repo, "add", name)
    done = staged(repo)
    assert done.returncode == 1, done.stderr
    assert name in done.stderr
