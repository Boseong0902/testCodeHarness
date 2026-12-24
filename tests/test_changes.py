"""diff 에서 바뀐 작업 고르기(구현 계획 5-1 harness/changes.py, 5-3 의 1)."""
import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.changes import changed_ops, hunks

REPO = Path(__file__).parents[1]
NEWSFEED = (REPO / "../tset/testNewsFeed").resolve()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false",
                           *args], check=True, capture_output=True, encoding="utf-8").stdout


def commit_all(repo):
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")


def file_diff(path, *hunk_lines, old=None, new=None):
    """git diff --unified=0 한 파일 몫."""
    old = f"a/{path}" if old is None else old
    new = f"b/{path}" if new is None else new
    return "\n".join([f"diff --git a/{path} b/{path}", "index 1111111..2222222 100644", f"--- {old}", f"+++ {new}",
                      *hunk_lines, ""])


def test_hunks_take_added_lines_on_the_new_side():
    assert hunks(file_diff("app/x.py", "@@ -3,0 +4,2 @@ def f():", "+a", "+b")) == {"app/x.py": {4, 5}}


def test_hunks_take_a_changed_line_without_count():
    assert hunks(file_diff("app/x.py", "@@ -10 +12 @@", "-c", "+d")) == {"app/x.py": {12}}


def test_hunks_take_both_sides_of_a_deletion_only_hunk():
    # 지운 자리의 앞뒤 노드가 걸리게 a 와 a + 1 을 넣는다
    assert hunks(file_diff("app/x.py", "@@ -20,2 +19,0 @@", "-e", "-f")) == {"app/x.py": {19, 20}}


def test_hunks_ignore_a_deleted_file():
    # 지운 것도 바뀐 것이다. 옛 경로에 볼 줄 없이 남는다
    assert hunks(file_diff("gone.py", "@@ -1,2 +0,0 @@", "-x", "-y", new="/dev/null")) == {"gone.py": set()}


def test_hunks_do_not_read_an_added_plus_plus_line_as_a_file_header():
    # 더한 내용 줄이 "++ x" 이면 diff 에 "+++ x" 로 나온다. 같은 파일의 뒤 덩어리를 잃지 않아야 한다
    diff = file_diff("app/x.py", "@@ -1,0 +2,2 @@", "+++ x", "+y", "@@ -5 +7 @@", "-c", "+d")
    assert hunks(diff) == {"app/x.py": {2, 3, 7}}


def test_hunks_keep_files_apart():
    diff = (file_diff("app/x.py", "@@ -1 +1 @@", "-a", "+b", "@@ -7,0 +8 @@", "+c")
            + file_diff("new.py", "@@ -0,0 +1,2 @@", "+z", "+w", old="/dev/null"))
    assert hunks(diff) == {"app/x.py": {1, 8}, "new.py": {1, 2}}


MODULE = '''\
import functools

LIMIT = 3
SQL = f"SELECT {LIMIT}"
QUERY = SQL + " FROM t"
TABLE = "t"


def helper():
    return QUERY


def op_a():
    return helper()


def op_b():
    return TABLE


def op_c():
    x = 1
    return x


# 노드 밖 주석

@functools.cache
def op_d():
    return 1
'''


@pytest.fixture
def ops_repo(tmp_path, request):
    """작은 모듈 하나가 든 임시 git 저장소와, 그 함수를 작업으로 내는 가짜 대상."""
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "ops.py").write_text(MODULE, encoding=getattr(request, "param", "utf-8"), newline="\n")
    (tmp_path / "other.py").write_text("X = 1\n", encoding="utf-8")
    commit_all(tmp_path)
    spec = importlib.util.spec_from_file_location(f"tch_ops_{id(tmp_path)}", tmp_path / "app" / "ops.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    functions = {n: getattr(mod, n) for n in ["op_a", "op_b", "op_c", "op_d"]}
    target = SimpleNamespace(op_names=lambda impl: [*functions, "op_x"], op_function=functions.get)
    return tmp_path, target


def edit(repo, path, old, new):
    """한 곳을 고치고 그 diff 를 돌려준다. BOM 은 그대로 둔다."""
    f = repo / path
    body = f.read_bytes().decode("utf-8")
    assert body.count(old) == 1
    f.write_bytes(body.replace(old, new).encode("utf-8"))
    return git(repo, "diff", "--unified=0")


def ops_after(ops_repo, old, new, path="app/ops.py"):
    repo, target = ops_repo
    return changed_ops(target, "x", edit(repo, path, old, new), repo)


def test_function_body_change_picks_that_op(ops_repo):
    assert ops_after(ops_repo, "    x = 1\n", "    x = 2\n").ops == ["op_c"]


def test_constant_change_picks_only_ops_that_use_it(ops_repo):
    assert ops_after(ops_repo, 'TABLE = "t"', 'TABLE = "u"').ops == ["op_b"]


def test_change_follows_names_transitively(ops_repo):
    # LIMIT -> SQL -> QUERY -> helper -> op_a
    assert ops_after(ops_repo, "LIMIT = 3", "LIMIT = 4").ops == ["op_a"]


def test_decorator_line_belongs_to_the_function(ops_repo):
    assert ops_after(ops_repo, "@functools.cache\n", "@functools.lru_cache\n").ops == ["op_d"]


def test_deletion_only_change_picks_the_node_around_it(ops_repo):
    assert ops_after(ops_repo, "    x = 1\n    return x\n", "    return 1\n").ops == ["op_c"]


@pytest.mark.parametrize("ops_repo", ["utf-8-sig"], indirect=True)
def test_file_with_bom_is_read(ops_repo):
    assert (ops_repo[0] / "app" / "ops.py").read_bytes().startswith(b"\xef\xbb\xbf")
    assert ops_after(ops_repo, 'TABLE = "t"', 'TABLE = "u"').ops == ["op_b"]


def test_comment_outside_any_node_picks_nothing(ops_repo):
    assert ops_after(ops_repo, "# 노드 밖 주석", "# 노드 밖 주석 고침").ops == []


def test_change_in_another_file_is_unmapped_not_picked(ops_repo):
    got = ops_after(ops_repo, "X = 1", "X = 2", path="other.py")
    assert (got.ops, got.unmapped) == ([], ["other.py"])


def test_op_without_function_is_no_source(ops_repo):
    repo, target = ops_repo
    got = changed_ops(target, "x", "", repo)
    assert (got.ops, got.no_source) == ([], ["op_x"])


# 5-3 의 1: 뉴스피드 fanout 의 정답표. 대상 app/writes.py 를 읽어 미리 정했다
ANSWERS = {
    **{op: [op] for op in ["create_post", "update_post", "delete_post", "like", "unlike", "request_join", "approve",
                           "leave", "follow", "unfollow", "reconcile_like_counts"]},
    "EDIT_PERMISSION_SQL": ["delete_post", "update_post"],
    "LIKE_PERMISSION_SQL": ["like"],
    "RECONCILE_SQL": ["reconcile_like_counts"],
    "_mailbox_sql": ["approve", "create_post", "delete_post", "follow", "leave", "like", "unfollow", "unlike",
                     "update_post"],
    "_exists": ["create_post", "follow", "leave", "like", "unfollow", "unlike"],
    "comment above _mailbox_sql": [],
}
WRITES = "app/writes.py"
OPTIMIZED = "app/feed/optimized.py"

# 대상 모듈은 이 프로세스에서 이미 원본 경로로 import 되어 있다. 복사본의 함수를 보게 새 프로세스에서 NEWSFEED_PATH 로 연다
SCRIPT = """
import inspect, json, sys
from dataclasses import asdict
from pathlib import Path
from harness.changes import changed_ops
from harness.target import load_target
target = load_target("newsfeed")
repo, diffs = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
print(json.dumps({"source": inspect.getsourcefile(target.op_function("approve")),
                  "got": {k: asdict(changed_ops(target, "fanout", d, repo)) for k, d in diffs.items()}}))
"""


def add_comment(path: Path, line: int):
    """그 줄 끝에 주석을 단다. 줄바꿈은 그대로 둔다."""
    lines = path.read_bytes().splitlines(keepends=True)
    body = lines[line - 1].rstrip(b"\r\n")
    lines[line - 1] = body + b"  # x" + lines[line - 1][len(body):]
    path.write_bytes(b"".join(lines))


@pytest.fixture(scope="module")
def newsfeed_changes(tmp_path_factory):
    """원본을 고치지 않게 app/ 만 복사해 git 기준점을 만들고, 정답표의 diff 를 모두 한 번에 고른다."""
    copy = tmp_path_factory.mktemp("newsfeed")
    shutil.copytree(NEWSFEED / "app", copy / "app", ignore=shutil.ignore_patterns("__pycache__"))
    commit_all(copy)
    tree = ast.parse((copy / WRITES).read_text(encoding="utf-8"))
    ends = {}
    for node in tree.body:
        names = [node.name] if hasattr(node, "name") else [t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)]
        ends |= {n: (node.lineno, node.end_lineno) for n in names}
    above = ends["_mailbox_sql"][0] - 1
    assert (copy / WRITES).read_text(encoding="utf-8").splitlines()[above - 1].startswith("#")

    def diff_of(*edits):
        for path, line in edits:
            add_comment(copy / path, line)
        d = git(copy, "diff", "--unified=0")
        git(copy, "checkout", "--", ".")
        return d

    # 노드의 끝 줄은 문자열 안이 아니라서 주석을 달아도 동작이 같다
    diffs = {k: diff_of((WRITES, ends[k][1])) for k in ANSWERS if k in ends}
    diffs["comment above _mailbox_sql"] = diff_of((WRITES, above))
    diffs["unmapped"] = diff_of((WRITES, above), (OPTIMIZED, 1))
    with open(copy.parent / "diffs.json", "w", encoding="utf-8") as f:
        json.dump(diffs, f)
    r = subprocess.run([sys.executable, "-c", SCRIPT, str(copy), str(copy.parent / "diffs.json")], cwd=REPO,
                       env={**os.environ, "PYTHONUTF8": "1", "NEWSFEED_PATH": str(copy)}, capture_output=True,
                       encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.splitlines()[-1])
    return copy, out


def test_newsfeed_ops_come_from_the_copy(newsfeed_changes):
    copy, out = newsfeed_changes
    assert Path(out["source"]).resolve() == (copy / WRITES).resolve()


@pytest.mark.parametrize("node", ANSWERS)
def test_newsfeed_answer_table(newsfeed_changes, node):
    _, out = newsfeed_changes
    assert out["got"][node]["ops"] == ANSWERS[node]


def test_newsfeed_change_in_optimized_is_unmapped(newsfeed_changes):
    _, out = newsfeed_changes
    got = out["got"]["unmapped"]
    assert (got["ops"], got["unmapped"]) == ([], [OPTIMIZED])


def test_code_links_a_change_in_another_file_to_the_op(ops_repo):
    repo, target = ops_repo
    other = repo / "other.py"
    other.write_text("def far():\n    return 1\n", encoding="utf-8")
    diff = file_diff("other.py", "@@ -2 +2 @@", "-    return 0", "+    return 1")
    name = target.op_names("x")[0]
    got = changed_ops(target, "x", diff, repo, {name: [(str(other), 1)]})
    assert (got.ops, got.unmapped) == ([name], [])


def test_changed_code_no_op_reaches_is_uncovered(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text("def used():\n    return 1\n\n\ndef lonely():\n    return 2\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"tch_uncovered_{id(tmp_path)}", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = SimpleNamespace(op_names=lambda impl: ["used"], op_function=lambda name: mod.used)
    got = changed_ops(target, "x", file_diff("mod.py", "@@ -6 +6 @@", "-    return 0", "+    return 2"), tmp_path)
    assert (got.ops, got.uncovered, got.unmapped) == ([], ["mod.py: lonely"], [])


USED = "def used():\n    return 1\n"


def changed_in_git(tmp_path, before, after, gone_file=None):
    """used 작업 하나가 든 mod.py 를 before 에서 after 로 바꾼 진짜 diff 의 changed_ops."""
    src = tmp_path / "mod.py"
    src.write_text(before, encoding="utf-8")
    if gone_file:
        (tmp_path / gone_file).write_text("x = 1\n", encoding="utf-8")
    commit_all(tmp_path)
    src.write_text(after, encoding="utf-8")
    if gone_file:
        (tmp_path / gone_file).unlink()
    spec = importlib.util.spec_from_file_location(f"tch_git_{id(tmp_path)}", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = SimpleNamespace(op_names=lambda impl: ["used"], op_function=lambda name: mod.used)
    return changed_ops(target, "x", git(tmp_path, "diff", "--unified=0"), tmp_path)


def test_changed_unnamed_statement_is_uncovered(tmp_path):
    before = USED + '\n\nCONFIG = {}\nCONFIG["a"] = 4\n'
    got = changed_in_git(tmp_path, before, before.replace("= 4", "= 5"))
    assert (got.ops, got.uncovered) == ([], ["mod.py: 6번째 줄"])


def test_deleted_function_away_from_any_node_is_uncovered(tmp_path):
    other = "\n\n\ndef other():\n    return 3\n"
    got = changed_in_git(tmp_path, USED + "\n\ndef gone():\n    return 2\n" + other, USED + "\n\n" + other)
    assert (got.ops, got.uncovered) == ([], ["mod.py: 4번째 줄 뒤에서 지운 코드"])


def test_deleted_file_is_unmapped(tmp_path):
    got = changed_in_git(tmp_path, USED, USED, gone_file="helper.py")
    assert (got.ops, got.unmapped) == ([], ["helper.py"])


@pytest.mark.parametrize("removed_line", ["\n", "# 설명\n"])
def test_deleting_only_a_blank_or_comment_line_is_not_uncovered(tmp_path, removed_line):
    before = USED + "\n\n" + removed_line + "LONELY = 1\n"
    got = changed_in_git(tmp_path, before, before.replace(removed_line + "LONELY", "LONELY"))
    assert got.uncovered == []
