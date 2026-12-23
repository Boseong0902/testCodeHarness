"""git diff 에서 바뀐 작업을 고른다(구현 계획 5-1)."""
import ast
import inspect
import os
import re
from dataclasses import dataclass
from pathlib import Path

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Changes:
    ops: list[str]
    unmapped: list[str]
    no_source: list[str]


def hunks(diff: str) -> dict[str, set[int]]:
    """git diff --unified=0 출력에서 파일(새 쪽 경로)마다 바뀐 새 쪽 줄 번호."""
    found: dict[str, set[int]] = {}
    lines, before = None, ""
    for line in diff.splitlines():
        # 더한 내용이 "++ " 로 시작하면 "+++ " 로 나오므로 "--- " 바로 뒤만 파일 머리로 본다
        header, before = line.startswith("+++ ") and before.startswith("--- "), line
        if header:
            # shortcut: git 이 따옴표로 감싼 경로는 따옴표만 뗀다. 특수 문자 경로가 생기면 C 이스케이프를 푼다
            path = line[4:].strip().strip('"')
            lines = None if path == "/dev/null" else found.setdefault(path.removeprefix("b/"), set())
        elif lines is not None and (m := HUNK.match(line)):
            start, count = int(m[1]), 1 if m[2] is None else int(m[2])
            # 지우기만 한 덩어리는 지운 자리의 앞뒤 줄을 넣어 그 둘레 노드가 걸리게 한다
            lines.update((start, start + 1) if count == 0 else range(start, start + count))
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


def changed_ops(target, impl: str, diff: str, repo: Path) -> Changes:
    """repo 는 diff 의 경로가 기준으로 삼는 폴더(git 저장소의 맨 위)다."""
    touched = {_key(Path(repo) / p): (p, lines) for p, lines in hunks(diff).items()}
    op_function = getattr(target, "op_function", None)
    parsed: dict[str, list] = {}
    ops, no_source, mapped = [], [], set()
    for name in target.op_names(impl):
        fn = op_function(name) if op_function else None
        source = fn and inspect.getsourcefile(inspect.unwrap(fn))
        if not source:
            no_source.append(name)
            continue
        key = _key(Path(source))
        mapped.add(key)
        if key not in parsed:
            parsed[key] = _nodes(Path(source))
        nodes = parsed[key]
        seen = {i for i, n in enumerate(nodes) if fn.__name__ in n[2]}
        if not seen:  # 모듈 맨 위에 정의되지 않은 함수(메서드 등)는 따라갈 수 없다
            no_source.append(name)
            continue
        todo = list(seen)
        while todo:
            uses = nodes[todo.pop()][3]
            for j, n in enumerate(nodes):
                if j not in seen and n[2] & uses:
                    seen.add(j)
                    todo.append(j)
        lines = touched.get(key, ("", set()))[1]
        if any(nodes[i][0] <= line <= nodes[i][1] for i in seen for line in lines):
            ops.append(name)
    unmapped = sorted(p for key, (p, _) in touched.items() if key not in mapped)
    return Changes(sorted(ops), unmapped, sorted(no_source))
