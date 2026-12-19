"""변이마다 사본과 DB 를 만들어 세 방법(T · G · H)으로 재고, 하나가 끝날 때마다 원자료에 쓴다."""
import asyncio
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path

import asyncpg

from benchmark.variants import BASELINES, MUTANTS, Variant, make_copy
from harness.db import load_env

REPO = Path(__file__).parents[1]
SEEDS = (700001, 710001, 720001)
REPLAYS = 10
TIMEOUT = 3600  # 초. 넘으면 멈춘 것으로 보고 실행 실패로 남긴다
# 재는 코드가 바뀌면 앞의 결과와 섞지 않는다
MEASURING = ("harness/*.py", "targets/newsfeed/*.py", "targets/newsfeed/known.json",
             "benchmark/variants.py", "benchmark/gather.py", "benchmark/run.py")


def _dsn(db: str, scheme: str = "postgresql") -> str:
    return (f"{scheme}://{os.environ.get('POSTGRES_USER') or 'feed'}:{os.environ['POSTGRES_PASSWORD']}"
            f"@127.0.0.1:55460/{db}")


def _digest() -> str:
    files = sorted(p for pattern in MEASURING for p in REPO.glob(pattern))
    return hashlib.sha256(b"".join(p.read_bytes() for p in files)).hexdigest()[:12]


def _out(*cmd: str) -> str:
    return subprocess.run(cmd, cwd=REPO, capture_output=True, encoding="utf-8", check=True).stdout.strip()


def _cpu() -> str:
    if sys.platform == "darwin":
        return _out("sysctl", "-n", "machdep.cpu.brand_string")
    return platform.processor() or platform.machine()


async def _admin(*statements: str) -> None:
    conn = await asyncpg.connect(_dsn("postgres"))
    try:
        for sql in statements:
            await conn.execute(sql)
    finally:
        await conn.close()


async def _create_db(db: str, init: Path) -> None:
    await _admin(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)", f"CREATE DATABASE {db}")
    conn = await asyncpg.connect(_dsn(db))
    try:
        for path in sorted(init.glob("*.sql")):
            await conn.execute(path.read_text(encoding="utf-8"))
    finally:
        await conn.close()


async def _call(cmd: list[str], cwd: Path, env: dict, log: Path) -> tuple[int, float, str]:
    """(종료 코드, 걸린 초, 출력). 출력에는 절대 경로가 있어 원자료가 아니라 reports/ 의 로그에만 남긴다."""
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", **env},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        output = (await asyncio.wait_for(proc.communicate(), TIMEOUT))[0].decode("utf-8", "replace")
        code = proc.returncode
    except TimeoutError:
        output, code = f"{TIMEOUT}초 안에 끝나지 않았다", -1
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(output, encoding="utf-8")
    return code, round(time.monotonic() - start, 1), output


async def _tests(copy: Path, db: str, log: Path) -> dict:
    xml = copy / "junit.xml"
    code, seconds, _ = await _call([sys.executable, "-m", "pytest", "-q", f"--junitxml={xml}"], copy,
                                   {"DATABASE_URL": _dsn(db, "postgresql+asyncpg")}, log)
    record = {"exit": code, "seconds": seconds}
    if code in (0, 1):
        suite = ET.parse(xml).getroot().find("testsuite")
        n = {k: int(suite.get(k)) for k in ("tests", "failures", "errors", "skipped")}
        record |= {**n, "passed": n["tests"] - n["failures"] - n["errors"] - n["skipped"]}
    # 준비하다 난 오류가 하나라도 있으면 실행 실패다. DB 가 도중에 죽으면 시험 실패도 같이 나와 결함을 찾은 것처럼 보인다
    done = code == 0 or (code == 1 and record["failures"] > 0 and record["errors"] == 0)
    return {"status": "done", "found": code == 1, **record} if done else {"status": "failed", **record}


async def _explore(variant: Variant, module: str, seed: int, meta: dict, copy: Path, db: str, log: Path) -> dict:
    out = copy / "out" / f"{module}-{seed}"
    env = {"NEWSFEED_PATH": str(copy), "HARNESS_DB": db}
    code, seconds, _ = await _call(
        [sys.executable, "-m", module, "explore", "--target", "newsfeed", "--impl", variant.impl,
         "--runs", str(meta["runs"]), "--pairs", str(meta["pairs"]), "--seed", str(seed), "--out", str(out)],
        REPO, env, log)
    reports = list(out.glob("*/report.json"))
    if code not in (0, 1) or len(reports) != 1:
        return {"status": "failed", "exit": code, "seconds": seconds}
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    if report["target_version"] == meta["target_version"]:
        raise RuntimeError(f"{variant.id}: 사본이 아니라 원래 대상을 시험했다")
    keep = ("invariant", "ops", "fault", "status", "known_id", "count", "first_seed", "first_execution", "case")
    broken = [v for v in report["violations"] if v["status"] != "undecided"]  # 강제 불변식만
    record = {"status": "done", "found": bool(broken), "exit": code, "seconds": seconds,
              "target_version": report["target_version"], "executions": report["executions"],
              "violations": [{**{k: v[k] for k in keep}, "minimized": not v["minimize_error"]} for v in broken]}
    if broken:
        record["first_execution"] = min(v["first_execution"] for v in broken)
    small = next((v for v in broken if not v["minimize_error"]), None)
    if module == "harness" and small:
        case = reports[0].parent / small["case"]
        codes, again = [], 0
        for n in range(REPLAYS):
            replayed, _, output = await _call([sys.executable, "-m", "harness", "replay", str(case)], REPO, env,
                                              log.with_suffix(f".replay{n}.log"))
            codes.append(replayed)
            again += replayed == 1 and f"위반 {small['invariant']}:" in output
        record["replay"] = {"invariant": small["invariant"], "case": json.loads(case.read_text(encoding="utf-8")),
                            "runs": REPLAYS, "reproduced": again, "failed": sum(c not in (0, 1) for c in codes)}
    return record


def _crashed(log: Path) -> dict:
    """처리 중인 예외를 실패 기록으로 바꾼다. 내용에는 절대 경로가 있어 로그에만 남긴다."""
    log.parent.mkdir(parents=True, exist_ok=True)
    log.with_suffix(".error.log").write_text(traceback.format_exc(), encoding="utf-8")
    return {"status": "failed", "error": type(sys.exception()).__name__, "seconds": 0}


async def _meta(target: Path, runs: int, pairs: int, jobs: int) -> dict:
    from targets.newsfeed import target_version  # 대상을 import 하므로 load_env 뒤에 읽는다
    conn = await asyncpg.connect(_dsn("postgres"))
    try:
        db = await conn.fetchval("SHOW server_version")
    finally:
        await conn.close()
    return {"runs": runs, "pairs": pairs, "seeds": list(SEEDS), "target_version": target_version(),
            "measuring_code": _digest(), "db_version": db, "cpu": _cpu(), "cpus": os.cpu_count(), "jobs": jobs,
            "python": platform.python_version(), "harness_commit": _out("git", "rev-parse", "HEAD"),
            "uncommitted": bool(_out("git", "status", "--porcelain", "--", *MEASURING))}


async def measure(results: Path, jobs: int, runs: int, pairs: int, only: set[str] | None) -> int:
    load_env()
    target = (REPO / (os.environ.get("NEWSFEED_PATH") or "../tset/testNewsFeed")).resolve()
    meta = await _meta(target, runs, pairs, jobs)
    data = {"meta": meta, "results": {}}
    if results.exists():
        data = json.loads(results.read_text(encoding="utf-8"))
        # 커밋만 하면 바뀌는 값은 견주지 않는다. 재는 코드는 measuring_code 로 본다
        same = [k for k in meta if k not in ("harness_commit", "uncommitted")]
        if changed := [k for k in same if data["meta"][k] != meta[k]]:
            raise RuntimeError(f"앞의 결과와 조건이 다르다({', '.join(changed)}). 다른 --results 로 새로 잰다: {results.name}")
    logs = REPO / "reports" / "benchmark" / results.stem
    variants = [*BASELINES, *MUTANTS]

    def save(key: str, record: dict) -> None:
        # 실패한 것만 다시 잰다. 몇 번 실패했는지는 남긴다
        before = data["results"].get(key, {}).get("failures", 0)
        data["results"][key] = {**record, "failures": before + (record["status"] == "failed")}
        results.parent.mkdir(parents=True, exist_ok=True)
        part = results.with_suffix(".tmp")
        part.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        part.replace(results)
        print(f"{time.strftime('%H:%M:%S')} {key} {record['status']} 찾음={record.get('found')}"
              f" {record['seconds']}초", flush=True)

    slots = asyncio.Semaphore(jobs)

    async def one(variant: Variant) -> None:
        steps = [(f"{variant.id}/T", None, None)]
        steps += [(f"{variant.id}/{m}/{s}", module, s) for s in SEEDS
                  for m, module in (("G", "benchmark.gather"), ("H", "harness"))]
        steps = [s for s in steps if data["results"].get(s[0], {}).get("status") != "done"]
        if not steps:
            return
        db = f"b{variants.index(variant):02d}_harness"
        async with slots:
            try:
                with tempfile.TemporaryDirectory(prefix="tch-") as tmp:
                    copy = Path(tmp).resolve()
                    make_copy(target, copy, variant)
                    try:
                        await _create_db(db, copy / "db" / "init")
                        while steps:
                            key, module, seed = steps[0]
                            log = logs / (key.replace("/", "-") + ".log")
                            try:
                                record = await (_tests(copy, db, log) if module is None
                                                else _explore(variant, module, seed, meta, copy, db, log))
                            except Exception:
                                record = _crashed(log)
                            save(key, record)
                            steps.pop(0)
                    finally:
                        await _admin(f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")
            except Exception:  # 사본 · DB 를 못 만든 변이 때문에 나란히 도는 측정까지 취소하지 않는다
                record = _crashed(logs / f"{variant.id}.log")
                print(f"{variant.id}: {record['error']}. reports/benchmark/{results.stem}/{variant.id}.error.log 를 본다",
                      file=sys.stderr, flush=True)
                for key, _, _ in steps:
                    save(key, record)

    for group in (BASELINES, [v for v in MUTANTS if only is None or v.id in only]):
        async with asyncio.TaskGroup() as tasks:
            for variant in group:
                tasks.create_task(one(variant))
        if group is BASELINES:  # 기준판이 깨지면 변이에서 무엇을 찾았는지 가를 수 없다
            ids = {b.id for b in BASELINES}
            broken = [k for k, r in data["results"].items()
                      if k.split("/")[0] in ids and (r["status"] == "failed" or r["found"])]
            if broken:
                print(f"기준판이 깨끗하지 않아 측정하지 않는다: {', '.join(broken)}", file=sys.stderr)
                return 2
    if bad := [k for k, r in data["results"].items() if r["status"] == "failed"]:
        print(f"실행 실패가 있다. 같은 명령을 다시 부르면 실패한 것만 다시 잰다: {', '.join(bad)}", file=sys.stderr)
    return 2 if bad else 0
