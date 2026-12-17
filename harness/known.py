import json
from pathlib import Path

TARGETS = Path(__file__).parents[1] / "targets"


def load_known(target: str) -> list[dict]:
    path = TARGETS / target / "known.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def find_known(known: list[dict], case, invariant: str) -> dict | None:
    """최소화한 사례만 넘긴다. 최소화 전 사례로 맞추면 다른 결함을 알려진 것으로 가린다."""
    names = {op["op"] for op in case.ops}
    for k in known:
        if (k["invariant"] == invariant and k["impl"] == case.impl and set(k["ops"]) == names
                and k.get("fault", False) == bool(case.faults)):  # 끊겨야만 나는 결함은 다른 결함이다
            return k
    return None
