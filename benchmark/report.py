"""원자료에서 표를 만든다. 집계와 통계는 DB 없이 되는 순수 함수다."""
import json
from math import comb, sqrt
from pathlib import Path
from statistics import median

from benchmark.variants import BASELINES, EQUIVALENT, MUTANTS, Variant

DOC = Path(__file__).parents[1] / "docs" / "효과 측정.md"
METHODS = {"T": "미사용(기존 시험만)", "G": "단순 동시 실행(스케줄러 · 끊기 없음)", "H": "하네스"}
GROUPS = {"R": "원래 있던 결함", "C": "심은 동시성", "A": "중간 커밋(원자성)", "S": "차례로도 틀림",
          "P": "불변식 밖(권한)", "N": "무해한 변경"}


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """비율 k/n 의 윌슨 95% 구간."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    mid, half = p + z * z / (2 * n), z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (mid - half) / (1 + z * z / n)), min(1.0, (mid + half) / (1 + z * z / n))


def mcnemar_exact(b: int, c: int) -> float:
    """한쪽만 찾은 수 b, c 의 정확 맥니마 검정(양쪽) p 값."""
    n = b + c
    return min(1.0, 2 * sum(comb(n, i) for i in range(min(b, c) + 1)) / 2 ** n)


def verdict(records: list[dict | None]) -> bool | None:
    """과반(T 는 한 번)이 찾았으면 True, 과반이 못 찾았으면 False. 실패나 빈칸 때문에 정할 수 없으면 None."""
    found = [r["found"] for r in records if r and r["status"] == "done"]
    need = len(records) // 2 + 1
    if sum(found) >= need:
        return True
    return False if len(found) - sum(found) >= need else None


def runs_of(data: dict, vid: str, method: str) -> list[dict | None]:
    keys = [f"{vid}/T"] if method == "T" else [f"{vid}/{method}/{s}" for s in data["meta"]["seeds"]]
    return [data["results"].get(k) for k in keys]


def rate(verdicts: list[bool | None]) -> str:
    """찾은 비율과 구간. 정하지 못한 것은 분모에서 빼고 따로 적는다."""
    known = [v for v in verdicts if v is not None]
    if not known:
        return "잰 것 없음"
    k, n = sum(known), len(known)
    low, high = wilson(k, n)
    lost = f", 실패 · 빈칸 {len(verdicts) - n}" if len(verdicts) > n else ""
    return f"{k}/{n} = {k / n:.0%} ({low:.0%} ~ {high:.0%}{lost})"


def seed_mean(data: dict, variants: list[Variant], method: str) -> str:
    """시드마다 찾은 비율을 내고 평균한다."""
    rates = []
    for runs in zip(*(runs_of(data, v.id, method) for v in variants)):
        done = [r["found"] for r in runs if r and r["status"] == "done"]
        if done:
            rates.append(sum(done) / len(done))
    return f"{sum(rates) / len(rates):.0%}" if rates else "잰 것 없음"


def _cell(runs: list[dict | None]) -> str:
    """표 한 칸. 시드가 여럿이면 찾은 횟수를 같이 적는다."""
    text = {True: "찾음", False: "못 찾음", None: "정하지 못함"}[verdict(runs)]
    if len(runs) > 1:
        text += f" {sum(bool(r and r.get('found')) for r in runs)}/{len(runs)}"
    failed = sum(bool(r and r["status"] == "failed") for r in runs)
    missing = sum(r is None for r in runs)
    return text + (f", 실패 {failed}" if failed else "") + (f", 빈칸 {missing}" if missing else "")


def _median(values: list) -> str:
    return f"{median(values):g} (가장 작은 값 {min(values):g}, 가장 큰 값 {max(values):g})" if values else "없음"


def markdown(data: dict) -> str:
    meta = data["meta"]
    defects = [v for v in MUTANTS if v.group != "N" and v.id not in EQUIVALENT]
    listed = [v for v in MUTANTS if v.group != "N"]
    without_r = [v for v in defects if v.group != "R"]
    harmless = [*BASELINES, *(v for v in MUTANTS if v.group == "N")]
    found = {m: {v.id: verdict(runs_of(data, v.id, m)) for v in [*BASELINES, *MUTANTS]} for m in METHODS}
    either = {i: True if True in (t, found["H"][i]) else None if None in (t, found["H"][i]) else False
              for i, t in found["T"].items()}

    def row(*cells) -> str:
        return f"| {' | '.join(map(str, cells))} |"

    def rates(title: str, variants: list[Variant]) -> str:
        return row(title, *(rate([found[m][v.id] for v in variants]) for m in METHODS),
                   rate([either[v.id] for v in variants]))

    both = [v.id for v in defects if None not in (found["T"][v.id], found["H"][v.id])]
    only_t = sum(found["T"][i] and not found["H"][i] for i in both)
    only_h = sum(found["H"][i] and not found["T"][i] for i in both)
    all_runs = {m: [r for v in [*BASELINES, *MUTANTS] for r in runs_of(data, v.id, m) if r] for m in METHODS}
    done = {m: [r for r in rs if r["status"] == "done"] for m, rs in all_runs.items()}
    replays = [r["replay"] for r in done["H"] if "replay" in r]
    first = [r["first_execution"] for v in defects for r in runs_of(data, v.id, "H") if r and "first_execution" in r]
    three = ["---"] * 3
    lines = [
        "# 효과 측정", "",
        "`python -m benchmark report` 가 원자료에서 만든 문서다. 손으로 고치지 않는다.", "",
        "질문: 하네스를 쓰면, 대상의 기존 시험만 돌릴 때 놓치는 결함을 얼마나 더 찾는가.", "",
        f"대상의 사본에서 원래 있던 동시성 결함을 먼저 고쳐 「기준판」을 만들고, 거기에 결함을 하나씩 심은 변이 {len(listed)}개와"
        f" 무해한 변경 {len(MUTANTS) - len(listed)}개를 세 방법으로 검사했다. 변이 목록은 결과를 보기 전에 정했다(`docs/구현 계획.md` 2-5).", "",
        "## 찾은 비율", "",
        f"G 와 H 는 시작 시드 {len(meta['seeds'])}개 중 과반에서 찾으면 「찾음」이다. 괄호는 윌슨 95% 구간이다."
        " 실행 실패는 「못 찾음」으로 세지 않고 분모에서 뺀다.", "",
        row("무엇", *(f"{m} {name}" for m, name in METHODS.items()), "T ∪ H"), row(*["---"] * 5),
        rates(f"결함 {len(defects)}개(동치 제외)", defects),
        rates(f"R 을 뺀 결함 {len(without_r)}개(동치 제외)", without_r),
        *([rates(f"미리 정한 목록 {len(listed)}개(동치 포함)", listed)] if len(listed) > len(defects) else []),
        row("시드별 비율의 평균(동치 제외)", *(seed_mean(data, defects, m) for m in METHODS), ""),
        *(rates(f"{g} {name}", [v for v in defects if v.group == g]) for g, name in GROUPS.items() if g != "N"), "",
        "## T 와 H 의 차이", "",
        f"같은 결함 {len(both)}개에서 H 만 찾은 것 {only_h}개, T 만 찾은 것 {only_t}개다."
        f" 정확 맥니마 검정(양쪽) p = {mcnemar_exact(only_t, only_h):.4g}.", "",
        f"같은 사례에서 스케줄러와 끊기를 뺀 G 와 견주면, H 만 찾은 것 {sum(found['H'][v.id] is True and found['G'][v.id] is False for v in defects)}개,"
        f" G 만 찾은 것 {sum(found['G'][v.id] is True and found['H'][v.id] is False for v in defects)}개다."
        " A 무리의 차이에는 끊기의 몫이 섞여 있다. 스케줄러의 몫은 R · C 무리로 읽는다.", "",
        "## 오탐", "",
        "결함이 없는 기준판(구현체 둘)과 무해한 변경에서 위반을 낸 실행의 수다.", "",
        row("무엇", *METHODS), row("---", *three),
        *(row(title, *(f"{sum(r['found'] for r in rs if r['status'] == 'done')}/{sum(r['status'] == 'done' for r in rs)}"
                       for rs in ([r for v in vs for r in runs_of(data, v.id, m) if r] for m in METHODS)))
          for title, vs in (("기준판", harmless[:len(BASELINES)]), ("무해한 변경", harmless[len(BASELINES):]))), "",
        "## 비용과 재현", "", row("무엇", *METHODS), row("---", *three),
        row("한 번 도는 시간(초, 중앙값)", *(_median([r["seconds"] for r in done[m]]) for m in METHODS)),
        row("한 번에 하는 실행 수(중앙값)", _median([r["tests"] for r in done["T"]]) + " 시험",
            *(_median([r["executions"] for r in done[m]]) for m in ("G", "H"))),
        row("실행 실패", *(f"{sum(r['status'] == 'failed' for r in all_runs[m])}건"
                         f"(다시 잰 것까지 모두 {sum(r['failures'] for r in all_runs[m])}번)" for m in METHODS)), "",
        f"- H 가 처음 위반을 낼 때까지의 실행 수(결함에서 찾은 실행 {len(first)}개, 중앙값): {_median(first)}",
        f"- H 가 줄인 사례를 다시 돌려 같은 위반이 난 것: {sum(r['reproduced'] for r in replays)}/{sum(r['runs'] for r in replays)}"
        f"(사례 {len(replays)}개, 재생 실패 {sum(r['failed'] for r in replays)}번)",
        "- H 의 시간에는 찾은 사례를 줄이는 시간이 들어 있고 G 에는 없다. 재생 시간은 넣지 않았다.", "",
        "## 변이마다", "", row("번호", "구현체", "내용", *METHODS, "H 가 깬 불변식"), row(*["---"] * 7),
        *(row(v.id + (" (동치)" if v.id in EQUIVALENT else ""), v.impl, v.what,
              *(_cell(runs_of(data, v.id, m)) for m in METHODS),
              ", ".join(sorted({x["invariant"] for r in runs_of(data, v.id, "H") if r for x in r.get("violations", [])})) or "-")
          for v in [*BASELINES, *MUTANTS]), "",
        "## 조건", "",
        f"- 하네스: `explore --runs {meta['runs']} --pairs {meta['pairs']}`, 시작 시드 {', '.join(map(str, meta['seeds']))}",
        f"- 하네스 커밋 {meta['harness_commit'][:12]}{'(커밋하지 않은 변경 있음)' if meta['uncommitted'] else ''},"
        f" 재는 코드 {meta['measuring_code']}, 대상 판본 {meta['target_version']}",
        f"- PostgreSQL {meta['db_version']}, Python {meta['python']}, {meta['cpu']} {meta['cpus']}코어, 변이 {meta['jobs']}개씩 나란히", "",
        "## 읽을 때 조심할 것", "",
        "- 변이는 사람이 고른 목록이라 실제 결함의 비율을 대표하지 않는다. 구간과 p 값도 이 목록 안의 이야기다.",
        "- 하네스를 만든 쪽이 변이도 골랐다. P 무리(권한)와 A8 · S5(순위표에 틀린 줄이 남지만 피드에는 안 보인다)처럼"
        " 불변식이 없는 결함은 하네스가 못 찾는다.",
        "- R 무리는 원래 코드에 있던 결함이고 T 는 원래 코드가 모두 통과하는 시험이다. 그래서 R 의 T 는 짜임 때문에 0 이다."
        " R 을 뺀 비율을 같이 본다. 맥니마 검정에는 R 도 들어 있다.",
        "- 기준판에서 위반이 하나라도 나오면 측정을 멈추므로, 기준판의 오탐도 짜임 때문에 늘 0 이다.",
        "- T 는 쓰기 시험 말고도 피드 · 시드 시험을 모두 돌린 것이다. G 와 H 는 쓰기 함수와 피드의 겹침만 본다.",
        "- G 의 겹침은 우연이라 CPU 와 동시 실행 수에 따라 달라진다.", "",
    ]
    return "\n".join(lines)


def write_report(results: Path) -> str:
    DOC.write_text(markdown(json.loads(results.read_text(encoding="utf-8"))), encoding="utf-8")
    return f"{results.name} -> docs/{DOC.name}"


if __name__ == "__main__":  # 통계의 자기 점검: 값은 손으로 계산한 것이다
    assert mcnemar_exact(0, 5) == 2 / 32 and mcnemar_exact(3, 3) == 1 and mcnemar_exact(0, 0) == 1
    low, high = wilson(8, 10)
    assert abs(low - 0.4902) < 1e-4 and abs(high - 0.9433) < 1e-4 and wilson(0, 0) == (0.0, 1.0)
    done = [{"status": "done", "found": f} for f in (True, False)]
    assert verdict([done[0], done[0], None]) is True and verdict([done[1], done[0], None]) is None
    assert verdict([{"status": "failed"}]) is None and verdict([done[1]]) is False
