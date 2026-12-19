"""부하를 재서 기준(targets/<이름>/slo.json)과 견준다."""
import importlib
import json
import os
from math import inf
from pathlib import Path
from statistics import median

from sqlalchemy import text

from harness.known import TARGETS

LIMITS = {"p95_ms": "피드 p95(ms)", "error_rate": "오류율", "recovery_s": "DB 연결이 끊긴 뒤 회복(초)"}


def judge(slo: dict, runs: list[dict], i2: int | None) -> dict:
    """반복의 중앙값을 기준과 견준다. 회복하지 않은 반복은 무한대로 센다. i2 가 None 이면 검사하지 않은 것이다."""
    medians = {k: median(inf if r[k] is None else r[k] for r in runs) for k in LIMITS}
    failed = [k for k in LIMITS if not medians[k] <= slo[k]] + (["I2"] if i2 else [])
    if any(r["dropped"] or r["dropped_after_cut"] for r in runs):  # 부하가 덜 걸린 측정이다
        failed.append("dropped")
    return {"medians": {k: None if v == inf else v for k, v in medians.items()}, "failed": failed}


async def run_slo(target, engine, name: str, impl: str, repeats: int, seconds: int, out: Path) -> dict:
    slo = json.loads((TARGETS / name / "slo.json").read_text(encoding="utf-8"))
    async with engine.connect() as conn:
        db_version = (await conn.execute(text("SHOW server_version"))).scalar_one()
    measured = await importlib.import_module(f"targets.{name}.load").measure(engine, impl, slo, repeats, seconds, out)
    return {"target": name, "target_version": target.target_version(), "impl": impl, "slo": slo, "repeats": repeats,
            "duration_s": seconds, "cpus": os.cpu_count(), "db_version": db_version, **measured,
            **judge(slo, measured["runs"], measured["i2"])}


def _show(value: float | None) -> str:
    return "회복 안 함" if value is None else f"{value:.4g}"


def markdown(r: dict) -> str:
    slo = r["slo"]
    i2 = {None: "검사하지 않음(이 구현체는 좋아요 수를 따로 두지 않는다)", 0: "어긋난 글 0개"}.get(
        r["i2"], f"위반, 어긋난 글 {r['i2']}개")
    return "\n".join([
        f"# 비기능 판정: {r['target']} / {r['impl']}", "",
        f"판정: {'기준 밖 (' + ', '.join(r['failed']) + ')' if r['failed'] else '기준 안'}", "",
        *([] if slo["confirmed"] else ["이 기준은 예로 든 값이고 사용자가 확정하지 않았다.", ""]),
        "| 항목 | 기준 | 중앙값 | 반복마다 |", "|---|---|---|---|",
        *(f"| {title} | {slo[k]} 이하 | {_show(r['medians'][k])} | {', '.join(_show(x[k]) for x in r['runs'])} |"
          for k, title in LIMITS.items()), "",
        f"부하 뒤 I2(좋아요 수 = likes 행 수): {i2}", "",
        f"- 동시 사용자 {slo['vus']}, {r['duration_s']}초씩 {r['repeats']}번. 피드 요청 {', '.join(str(x['feed_requests']) for x in r['runs'])}건",
        f"- k6 가 못 보낸 요청: 방해 없는 부하 {', '.join(str(x['dropped']) for x in r['runs'])}건,"
        f" 연결을 끊은 부하 {', '.join(str(x['dropped_after_cut']) for x in r['runs'])}건. 1건이라도 있으면 기준 안으로 치지 않는다(dropped)",
        f"- 끊은 연결 {', '.join(str(x['killed']) for x in r['runs'])}개, 끊은 부하에서 실패한 요청 {', '.join(str(x['errors_after_cut']) for x in r['runs'])}건",
        f"- 데이터 `{r['data']}`, 대상 판본 {r['target_version']}",
        f"- CPU {r['cpus']}개, PostgreSQL {r['db_version']}. 앱 · DB · k6 가 한 PC 를 나눠 쓴다", "",
    ])
