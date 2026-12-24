"""pytest 에서 부르는 check_changed(구현 계획 5-1 harness/api.py)."""
import importlib.util
import json

import pytest

from harness.api import NewViolation, NotSeen, check_changed
from test_changes import git
from test_cli import since_repo, target  # noqa: F401  가짜 대상과, 그 함수가 든 git 저장소


@pytest.mark.parametrize("given", [{}, {"ops": ["bump"], "since": "HEAD"}])
def test_check_changed_needs_exactly_one_of_ops_and_since(target, tmp_path, given):
    with pytest.raises(ValueError):
        check_changed("fake", "racy", out=tmp_path, **given)


def test_new_violation_is_an_assertion_error():
    assert issubclass(NewViolation, AssertionError)


def test_new_violation_with_the_changed_op_raises(target, tmp_path):
    with pytest.raises(NewViolation) as e:
        check_changed("fake", "racy", ops=["bump"], runs=6, seed=1, out=tmp_path)
    assert "LOST" in str(e.value) and "bump" in str(e.value)  # 불변식과 작업


def test_new_violation_without_the_changed_op_does_not_raise(target, tmp_path):
    # noise 는 위반을 만들지 않는다. 짝인 bump 끼리 갱신을 잃어도 noise 를 넣은 변경 탓이 아니다
    report = check_changed("fake", "racy", ops=["noise"], runs=6, seed=1, out=tmp_path)
    new = [v for v in report["violations"] if v["status"] == "new"]
    assert new and not any(v["has_changed"] for v in new)


def test_since_without_changed_op_does_not_explore(target, since_repo, tmp_path):
    report = check_changed("fake", "racy", since="HEAD", out=tmp_path)
    assert report["ops_changed"] == []
    assert target.checks == 0  # 사례를 하나도 돌리지 않았다


def test_since_picks_the_op_from_the_diff(target, since_repo, tmp_path):
    since_repo.write_text(since_repo.read_text(encoding="utf-8").replace("return 1", "return 3"), encoding="utf-8")
    with pytest.raises(NewViolation):
        check_changed("fake", "racy", since="HEAD", runs=6, seed=1, out=tmp_path)
    [report] = tmp_path.glob("*/report.json")
    assert json.loads(report.read_text(encoding="utf-8"))["ops_changed"] == ["bump"]


@pytest.mark.parametrize("since", ["HEAD~1..HEAD", "HEAD..HEAD", "no-such-rev", "HEAD:sub/ops.py"])
def test_since_must_be_one_commit(target, since_repo, tmp_path, since):
    # 범위는 작업 트리가 아닌 커밋끼리 견줘 줄 번호가 어긋난다. 커밋이 아닌 값도 거절한다
    since_repo.write_text(since_repo.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    git(since_repo.parent.parent, "commit", "-q", "-am", "second")
    with pytest.raises(ValueError):
        check_changed("fake", "racy", since=since, out=tmp_path)
    assert target.checks == 0


def test_since_picks_an_op_moved_into_an_untracked_file(target, since_repo, tmp_path):
    moved = since_repo.parent / "moved.py"
    moved.write_text("def bump():\n    return 1\n", encoding="utf-8")  # git add 하지 않았다
    spec = importlib.util.spec_from_file_location(f"tch_moved_{id(tmp_path)}", moved)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target.functions = {**target.functions, "bump": mod.bump}
    with pytest.raises(NewViolation):
        check_changed("fake", "racy", since="HEAD", runs=6, seed=1, out=tmp_path)
    [report] = tmp_path.glob("*/report.json")
    assert json.loads(report.read_text(encoding="utf-8"))["ops_changed"] == ["bump"]


def test_changed_code_that_no_op_reaches_raises_not_seen(target, since_repo, tmp_path):
    (since_repo.parent / "other.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(NotSeen, match="other.py"):
        check_changed("fake", "atomic", since="HEAD", out=tmp_path)
    assert issubclass(NotSeen, AssertionError)


def test_changing_only_documents_does_not_raise(target, since_repo, tmp_path):
    (since_repo.parent / "notes.md").write_text("x\n", encoding="utf-8")
    assert check_changed("fake", "atomic", since="HEAD", out=tmp_path)["ops_changed"] == []
