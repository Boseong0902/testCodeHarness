"""git diff 에서 바뀐 작업을 고른다(구현 계획 5-1)."""
import ast
import inspect
import os
import re
from dataclasses import dataclass
from pathlib import Path

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
REMOVED = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+),0 @@")


@dataclass
class Changes:
    ops: list[str]
    unmapped: list[str]
    no_source: list[str]
    uncovered: list[str]  # 작업이 있는 파일에서 바뀌었지만 어느 작업도 닿지 않는 이름


def hunks(diff: str) -> dict[str, set[int]]:
    """git diff --unified=0 출력에서 파일(새 쪽 경로)마다 바뀐 새 쪽 줄 번호."""
    found: dict[str, set[int]] = {}
    lines, before = None, ""
    for line in diff.splitlines():
        # 더한 내용이 "++ " 로 시작하면 "+++ " 로 나오므로 "--- " 바로 뒤만 파일 머리로 본다
        header, old, before = line.startswith("+++ ") and before.startswith("--- "), before, line
        if header:
            # shortcut: git 이 따옴표로 감싼 경로는 따옴표만 뗀다. 특수 문자 경로가 생기면 C 이스케이프를 푼다
            path = line[4:].strip().strip('"')
            if gone := path == "/dev/null":  # 지운 파일도 바뀐 것이다. 볼 줄은 없다
                path = old[4:].strip().strip('"').removeprefix("a/")
            lines = found.setdefault(path.removeprefix("b/"), set())
            lines = None if gone else lines
        elif lines is not None and (m := HUNK.match(line)):
            start, count = int(m[1]), 1 if m[2] is None else int(m[2])
            lines.update(range(start, start + count))
    for path, places in removed(diff).items():
        if path in found:  # 코드를 지우기만 한 덩어리는 지운 자리의 앞뒤 줄을 넣어 그 둘레 노드가 걸리게 한다
            found[path].update(n for at in places for n in (at, at + 1))
    return found


def removed(diff: str) -> dict[str, set[int]]:
    """지우기만 한 덩어리 가운데 코드(빈 줄 · 주석이 아닌 것)를 지운 자리의 새 쪽 줄 번호."""
    found: dict[str, set[int]] = {}
    path, left, at = "", 0, 0
    for line in diff.splitlines():
        if left:  # 덩어리 머리가 말한 수만큼은 지운 줄이다. 내용이 "-- " 로 시작해도 파일 머리로 보지 않는다
            left -= 1
            if (body := line[1:].strip()) and not body.startswith("#"):
                found.setdefault(path, set()).add(at)
        elif line.startswith("+++ "):
            path = line[4:].strip().strip('"').removeprefix("b/")
        elif m := REMOVED.match(line):
            left, at = 1 if m[1] is None else int(m[1]), int(m[2])
    return found


def _key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _nodes(path: Path) -> list[tuple[int, int, set[str], set[str]]]:
    """모듈 맨 위 노드마다 (첫 줄, 끝 줄, 정의하는 이름, 쓰는 이름)."""
    out = []
    for node in ast.parse(path.read_text(encoding="utf-8-sig")).body:
        start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", ()))])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defines = {node.name}
        else:
            defines = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            defines |= {a.asname or a.name.split(".")[0] for n in ast.walk(node)
                        if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        uses = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        out.append((start, node.end_lineno, defines, uses))
    return out


def changed_ops(target, impl: str, diff: str, repo: Path, code: dict[str, list] | None = None) -> Changes:
    """repo 는 diff 의 경로가 기준으로 삼는 폴더(git 저장소의 맨 위)다.

    code 는 작업마다 실제로 지나간 함수의 (파일, 첫 줄)이다(발자국). 있으면 작업 함수가 든 파일 밖의 변경도 잇는다."""
    touched = {_key(Path(repo) / p): (p, lines) for p, lines in hunks(diff).items()}
    op_function = getattr(target, "op_function", None)
    parsed: dict[str, list] = {}
    ops, no_source, covered = [], [], {}  # covered: 파일마다 어느 작업이든 닿는 노드

    def nodes_of(path: str) -> tuple[str, list]:
        key = _key(Path(path))
        if key not in parsed:
            parsed[key] = _nodes(Path(path))
        return key, parsed[key]

    for name in target.op_names(impl):
        seeds: dict[str, set[int]] = {}
        fn = op_function(name) if op_function else None
        source = fn and inspect.getsourcefile(inspect.unwrap(fn))
        if source:
            key, nodes = nodes_of(source)
            covered.setdefault(key, set())
            if own := {i for i, n in enumerate(nodes) if fn.__name__ in n[2]}:
                seeds[key] = own
        for path, line in (code or {}).get(name, ()):
            if not path.endswith(".py") or not Path(path).is_file():
                continue
            key, nodes = nodes_of(path)
            if inside := {i for i, n in enumerate(nodes) if n[0] <= line <= n[1]}:
                seeds.setdefault(key, set()).update(inside)
        if not seeds:  # 모듈 맨 위에 정의되지 않은 함수(메서드 등)는 따라갈 수 없다
            no_source.append(name)
            continue
        hit = False
        for key, seen in seeds.items():
            nodes, todo = parsed[key], list(seen)
            while todo:
                uses = nodes[todo.pop()][3]
                for j, n in enumerate(nodes):
                    if j not in seen and n[2] & uses:
                        seen.add(j)
                        todo.append(j)
            covered.setdefault(key, set()).update(seen)
            lines = touched.get(key, ("", set()))[1]
            hit |= any(nodes[i][0] <= line <= nodes[i][1] for i in seen for line in lines)
        if hit:
            ops.append(name)
    unmapped = sorted(p for key, (p, _) in touched.items() if key not in covered)
    uncovered = sorted(f"{p}: {name}" for key, (p, lines) in touched.items() if key in covered
                       for i, (a, b, defines, _) in enumerate(parsed[key]) if i not in covered[key]
                       and any(a <= line <= b for line in lines) for name in defines or [f"{a}번째 줄"])
    # 통째로 지운 함수는 새 코드에 자리가 없다. 앞뒤 줄이 아무 노드에도 들지 않으면 본 것이 아니다
    gone = {_key(Path(repo) / p): (p, lines) for p, lines in removed(diff).items()}
    uncovered += sorted(f"{p}: {line}번째 줄 뒤에서 지운 코드" for key, (p, lines) in gone.items() if key in covered
                        for line in lines if not any(a <= n <= b for a, b, *_ in parsed[key] for n in (line, line + 1)))
    return Changes(sorted(ops), unmapped, sorted(no_source), uncovered)
