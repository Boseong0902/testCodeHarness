"""pytest 와 CLI 가 같이 쓰는 changed 몸통과 보고서(구현 계획 5-1)."""
import asyncio
import json
import subprocess
from datetime import datetime
from pathlib import Path

from harness.changes import changed_ops
from harness.db import make_engine
from harness.explore import summary
from harness.footprint import partners, record_all
from harness.parallel import plan, run_all
from harness.target import load_target

STATUS = {"new": "새 위반", "known": "알려진 위험", "undecided": "결정 대기"}


class NotSeen(AssertionError):
    pass


class NewViolation(AssertionError):
    pass


def _violation_lines(found: list[dict]) -> list[str]:
    lines = []
    for v in found:
        lines.append(f"- {v['invariant']} [{', '.join(v['ops'])}]{' 끊기 필요' if v['fault'] else ''} {v['count']}회, 최소 사례 `{v['case']}`"
                     + (f", {v['known_id']}" if v["known_id"] else ""))
        if v["minimize_error"]:
            lines.append(f"  - 최소화 실패: {v['minimize_error']}")
        lines.append(f"  - 처음 찾은 사례(시드 {v['first_seed']}): {' '.join(v['detail'].split())}")
    return lines


def markdown(report: dict) -> str:
    lines = [
        f"# 탐색 보고서: {report['target']} / {report['impl']}", "",
        f"시드 {report['seed']} 부터 시드 {report['runs']}개를 모두 {report['executions']}번 실행했다."
        + (f" 바뀐 작업이 든 사례를 만들지 못해 건너뛴 시드는 {report['skipped']}개다." if report.get("must") else ""), "",
        *([f"쓴 작업: {', '.join(report['only'])}", ""] if report.get("only") else []),
        "## 작업", "", "| 작업 | 실행 | 성공 | 거절 | 끊김 | 오류 |", "|---|---|---|---|---|---|",
        *(f"| {name} | {c['run']} | {c['ok']} | {c['rejected']} | {c['killed']} | {c['error']} |"
          for name, c in report["ops"].items()),
    ]
    lines += ["", "## 겹쳐 본 쌍", "", "| 쌍 | 둘 다 성공하며 겹친 실행 |", "|---|---|",
              *(f"| {pair} | {n} |" for pair, n in report["overlaps"].items())]
    sections = [(STATUS["new"], [v for v in report["violations"] if v["status"] == "new"])]
    if report.get("must"):  # changed 는 바뀐 작업이 든 것만 실패로 세므로 나눠 보인다
        sections = [(f"바뀐 작업이 {'든' if has else '빠진'} {STATUS['new']}",
                     [v for v in sections[0][1] if v["has_changed"] == has]) for has in (True, False)]
    sections += [(STATUS[s], [v for v in report["violations"] if v["status"] == s]) for s in ("known", "undecided")]
    for title, found in sections:
        lines += ["", f"## {title} {len(found)}건", "", *_violation_lines(found)]
    lines += ["", "## 검사하지 못한 것", "", *(f"- {x}" for x in report["not_checked"]), ""]
    return "\n".join(lines)


def footprint_lines(fps: dict, changed: set[str] = frozenset()) -> list[str]:
    lines = ["| 작업 | 읽기 | 쓰기 | 보이지 않은 문장 | 기록한 성공 실행 |", "|---|---|---|---|---|"]
    lines += [f"| {f.op} | {', '.join(f.reads)} | {', '.join(f.writes)} | {f.opaque} | {f.runs} |" for f in fps.values()]
    for c in sorted(changed):
        lines += ["", f"### {c} 의 짝", ""]
        for name in partners(fps, {c}):
            if name == c:
                lines.append(f"- {name}: 자신(두 번 보내기)")
                continue
            a, b = fps[c], fps[name]
            why = sorted(set(a.writes) & (set(b.reads) | set(b.writes)) | set(b.writes) & set(a.reads))
            lines.append(f"- {name}: {', '.join(why) if why else '테이블이 보이지 않은 문장이 있다'}")
    return lines


def load(target_name: str, impl: str):
    target = load_target(target_name)
    if impl not in target.impls:
        raise ValueError(f"{target_name} 의 구현체가 아니다: {impl} (있는 것: {', '.join(target.impls)})")
    return target


def out_dir(out: str | Path) -> Path:
    return Path(out) / datetime.now().strftime("%Y%m%d-%H%M%S-%f")


DOCS = (".md", ".txt", ".rst")


def unseen(report: dict) -> list[str]:
    """바뀌었는데 어느 작업도 닿지 않아 보지 못한 코드. 문서는 뺀다."""
    return [*(p for p in report.get("unmapped", ()) if not p.lower().endswith(DOCS)), *report.get("uncovered", ())]


def _git(cwd: Path, *args: str) -> str:
    # quotepath 를 끄면 한글 경로가 8진 이스케이프 없이 나온다
    done = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(cwd), *args],
                          check=False, capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} 실패: {done.stderr.strip()}")
    return done.stdout


def _diff(target, since: str) -> tuple[str, Path]:
    if not since or since.startswith("-"):  # git 옵션으로 읽히지 않게 한다
        raise ValueError(f"리비전이 아니다: {since!r}")
    repo = getattr(target, "repo", None)
    if repo is None:
        raise ValueError("대상에 repo 가 없어 diff 를 뽑을 수 없다")
    top = Path(_git(Path(repo), "rev-parse", "--show-toplevel").strip())
    try:
        # 범위(A..B)를 받으면 diff 의 줄 번호가 작업 트리의 파일과 어긋나므로 커밋 하나만 받는다
        commit = _git(top, "rev-parse", "--verify", "--end-of-options", f"{since}^{{commit}}").strip()
    except RuntimeError as exc:
        raise ValueError(f"커밋 하나가 아니다: {since!r}") from exc
    diff = _git(top, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
                commit, "--")
    # git diff 는 추적하지 않는 새 파일을 보지 않는다. 작업 함수를 새 파일로 옮겨도 고르도록 모든 줄을 바뀐 것으로 넣는다
    for path in filter(None, _git(top, "ls-files", "--others", "--exclude-standard", "-z").split("\0")):
        if n := len((top / path).read_bytes().splitlines()):
            diff += f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{n} @@\n"
    return diff, top


def _no_rules(target, fps: dict, must: set[str]) -> dict[str, list[str] | None] | None:
    watched = getattr(target, "watched", None)
    if watched is None:
        return None
    seen = {t for tables in watched.values() for t in tables}
    # 한 번도 성공하지 못했거나 테이블이 보이지 않은 문장이 있으면 writes 가 다 보인 것이 아니다
    return {op: None if fps[op].runs == 0 or fps[op].opaque else sorted(set(fps[op].writes) - seen)
            for op in sorted(must)}


async def run_changed(target_name: str, impl: str, *, ops=None, since=None, runs: int = 50, seed: int = 100001,
                      out: str | Path = "reports", jobs: int = 1) -> tuple[dict, str, Path]:
    """보고서 dict, 마크다운, 보고서 폴더. CLI changed 와 check_changed 가 같이 쓴다."""
    if (ops is None) == (since is None):
        raise ValueError("ops 와 since 중 정확히 하나를 준다")
    target = load(target_name, impl)
    path = out_dir(out)
    head: list[str] = []
    picked = {}
    fps = None
    engine = make_engine(target)
    try:
        async def footprints() -> dict:
            return fps or await record_all(target, engine, impl)

        if since is not None:
            diff, top = _diff(target, since)
            if diff:
                fps = await footprints()
            changes = changed_ops(target, impl, diff, top, {name: f.code for name, f in (fps or {}).items()})
            must = set(changes.ops)
            picked = {"since": since, "unmapped": changes.unmapped, "no_source": changes.no_source,
                      "uncovered": changes.uncovered}
            head = [f"# diff 로 고른 작업 ({since} 기준)", "",
                    f"- 고른 작업: {', '.join(changes.ops) or '없음'}",
                    f"- 작업 함수가 없는 파일이라 작업을 고르지 않은 변경(unmapped): {', '.join(changes.unmapped) or '없음'}",
                    f"- diff 로 고를 수 없는 작업(no_source): {', '.join(changes.no_source) or '없음'}",
                    f"- 어느 작업도 닿지 않는 바뀐 코드(uncovered): {', '.join(changes.uncovered) or '없음'}", ""]
            if missed := unseen(picked):
                head += [f"주의: 바뀐 코드 {len(missed)}곳은 이번 탐색이 보지 않는다. 보려면 대상에 그 코드를 부르는 작업을 더한다.", ""]
        else:
            must = {name.strip() for name in ops if name.strip()}
            if not must:
                raise ValueError("ops 에 바뀐 작업 이름이 없다")
        unknown = must - set(target.op_names(impl))
        if unknown:
            raise ValueError(f"{target_name} / {impl} 의 작업이 아니다: {', '.join(sorted(unknown))}")
        if not must:  # diff 가 어느 작업도 지나가지 않았다. 실패가 아니다
            report = {"target": target_name, "impl": impl, "ops_changed": [], **picked, "violations": []}
            text = "\n".join([*head, "바뀐 작업이 없어 탐색하지 않았다.", ""])
        else:
            fps = await footprints()
            names = set(partners(fps, must))
            finds = await run_all(target_name, target, engine, impl, path, plan(must, names, seed, runs), names, must,
                                  {name: f.steps for name, f in fps.items()}, jobs)
            report = {**summary(target, impl, seed, runs, finds, names, must), "sweep_runs": finds.sweep_runs}
            no_rules = _no_rules(target, fps, must)
            for v in report["violations"]:
                v["has_changed"] = bool(must & set(v["ops"]))
            report = {**report, "ops_changed": sorted(must), **picked, "no_rules": no_rules}
            rules = (["대상에 watched 가 없어 확인하지 못했다."] if no_rules is None else
                     [f"- {op}: " + ("발자국을 다 보지 못해 확인하지 못했다" if tables is None else ', '.join(tables) or '없음')
                      for op, tables in no_rules.items()])
            head += [f"# 바뀐 작업: {', '.join(sorted(must))}", "", *footprint_lines(fps, must), "",
                     "## 규칙 없음", "", "바뀐 작업이 쓰는데 어느 불변식도 보지 않는 테이블이다.", "", *rules, ""]
            text = "\n".join([*head, markdown(report)])
    finally:
        await engine.dispose()
    path.mkdir(parents=True, exist_ok=True)
    (path / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (path / "report.md").write_text(text, encoding="utf-8")
    return report, text, path


def failing(report: dict) -> list[dict]:
    """바뀐 작업이 든 새 위반. 바뀐 작업이 빠진 새 위반은 실패로 세지 않는다(구현 계획 5-1)."""
    return [v for v in report["violations"] if v["status"] == "new" and v["has_changed"]]


def check_changed(target_name: str, impl: str, *, ops=None, since=None, runs: int = 50, seed: int = 100001,
                  out: str | Path = "reports", jobs: int = 1) -> dict:
    report, _, path = asyncio.run(run_changed(target_name, impl, ops=ops, since=since, runs=runs, seed=seed, out=out,
                                         jobs=jobs))
    if not report["ops_changed"] and (missed := unseen(report)):  # CLI 의 종료 코드 4
        raise NotSeen("바뀐 코드가 있는데 닿는 작업이 하나도 없어 아무것도 보지 못했다:\n" + "\n".join(f"- {m}" for m in missed))
    if bad := failing(report):
        raise NewViolation("바뀐 작업이 든 새 위반:\n" + "\n".join(
            f"- {v['invariant']} [{', '.join(v['ops'])}] {path / v['case']}" for v in bad))
    return report
