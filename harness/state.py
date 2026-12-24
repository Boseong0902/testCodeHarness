"""DB 전체를 읽어 견준다. 사람이 불변식을 적지 않은 어긋남을 찾는 데 쓴다(구현 계획 7-1)."""
import json
import re
from collections import Counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# SERIAL: 겹쳐 돌린 결과가 어느 차례로 하나씩 돌린 결과와도 다르다. TWICE: 같은 요청을 차례로 두 번 보내면 한 번과 다르다.
# RETRY: 끊긴 뒤 다시 보낸 결과가 한 번 성공한 것과 다르다
BUILT_IN = ("SERIAL", "TWICE", "RETRY")

TABLES_SQL = text("""
SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'
ORDER BY 1""")
# 번호를 DB 가 매기는 칸
SERIAL_SQL = text("""
SELECT a.attrelid::regclass::text AS tbl, a.attname AS col
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p')
  AND (a.attidentity <> '' OR pg_get_expr(d.adbin, d.adrelid) LIKE 'nextval(%')""")
# 외래 키 칸마다 가리키는 칸. 여러 칸짜리 키도 자리마다 하나씩
LINKS_SQL = text("""
SELECT k.conrelid::regclass::text AS tbl, a.attname AS col, k.confrelid::regclass::text AS ref_tbl, b.attname AS ref_col
FROM pg_constraint k CROSS JOIN LATERAL unnest(k.conkey, k.confkey) AS p(mine, theirs)
JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = p.mine
JOIN pg_attribute b ON b.attrelid = k.confrelid AND b.attnum = p.theirs
WHERE k.contype = 'f'""")
COLUMNS_SQL = text("""
SELECT a.attrelid::regclass::text AS tbl, a.attname AS col FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p') AND a.atttypid IN ('int4'::regtype, 'int8'::regtype)""")
TIMES_SQL = text("""
SELECT attrelid::regclass::text AS tbl, attname AS col FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p')
  AND a.atttypid IN ('timestamp'::regtype, 'timestamptz'::regtype)""")

KEYS_SQL = text("""
SELECT i.indrelid::regclass::text AS tbl, a.attname AS col
FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) WHERE i.indisprimary""")

NUMBER = re.compile(r"(?<=/)\d+(?![\w-])|^\d+$")  # 링크 속의 번호와 번호만 든 글. 다른 수는 우연히 같을 수 있어 두고 본다


async def read_state(engine: AsyncEngine) -> dict[str, list[dict]]:
    async with engine.connect() as conn:
        names = (await conn.execute(TABLES_SQL)).scalars().all()
        if not names:
            return {}
        # 이름은 pg_catalog 의 regclass::text 라 이미 따옴표가 붙어 있다
        rows = await conn.execute(text(" UNION ALL ".join(
            f"SELECT {i} AS n, to_jsonb(x)::text AS row FROM {name} x" for i, name in enumerate(names))))
        state: dict[str, list[dict]] = {}
        for n, row in rows:
            state.setdefault(names[n], []).append(json.loads(row))
    return state


class Compare:
    """두 상태가 같은지 본다. 돌릴 때마다 달라지는 것(시각, DB 가 새로 매긴 번호, 난수)은 빼고 본다."""

    def __init__(self, ids: dict, times: set, ignored: set, keys: dict[str, list[str]]):
        self.ids, self.times, self.noise, self.keys = ids, times, set(ignored), keys

    @classmethod
    async def create(cls, target, engine: AsyncEngine) -> "Compare":
        async with engine.connect() as conn:
            ids = {(r.tbl, r.col): (r.tbl, r.col) for r in await conn.execute(SERIAL_SQL)}
            links = [((r.tbl, r.col), (r.ref_tbl, r.ref_col)) for r in await conn.execute(LINKS_SQL)]
            numbers = [(r.tbl, r.col) for r in await conn.execute(COLUMNS_SQL)]
            times = {(r.tbl, r.col) for r in await conn.execute(TIMES_SQL)}
            keys: dict[str, list[str]] = {}
            for r in await conn.execute(KEYS_SQL):
                keys.setdefault(r.tbl, []).append(r.col)
        grown = True
        while grown:  # 외래 키가 외래 키를 가리키는 것까지 따라간다
            new = {mine: ids[theirs] for mine, theirs in links if theirs in ids and mine not in ids}
            ids |= new
            grown = bool(new)
        # 외래 키를 걸지 않은 칸도, 같은 이름의 "…_id" 칸이 모두 한 번호를 가리키면 그 번호로 본다
        names: dict[str, set] = {}
        for (_, col), ref in ids.items():
            if col.endswith("_id"):
                names.setdefault(col, set()).add(ref)
        ids |= {n: next(iter(names[n[1]])) for n in numbers if n not in ids and len(names.get(n[1], ())) == 1}
        # 대상이 정하는 것: 끼어든 차례에 따라 달라지는 것이 정상인 칸, 예: 감사 로그의 순번
        return cls(ids, times, {tuple(c.rsplit(".", 1)) for c in getattr(target, "order_columns", ())}, keys)

    def view(self, state: dict, base: dict) -> dict[str, Counter]:
        refs = set(self.ids.values())
        top = {ref: max((r[ref[1]] for r in base.get(ref[0], ()) if r[ref[1]] is not None), default=0) for ref in refs}
        # 되돌린 작업도 번호를 하나 쓰므로, 새 번호는 값이 달라도 같은 것으로 본다. 글 속의 번호(링크 등)도 같다
        fresh = {str(r[ref[1]]) for ref in refs for r in state.get(ref[0], ()) if (r[ref[1]] or 0) > top[ref]}

        # 작업 전부터 있던 글에는 새 번호가 있을 수 없다. 새 글 3번 때문에 예전의 「문서 3」 기록이 바뀌어 보이면 안 된다
        def name(table, row):
            return json.dumps([row.get(c) for c in self.keys.get(table) or sorted(row)])
        old = {t: {name(t, r): r for r in rows} for t, rows in base.items()}

        def words(value, key=""):
            if type(value) is int and key.lower().endswith("id") and str(value) in fresh:
                return "새 번호"
            if isinstance(value, str):
                return NUMBER.sub(lambda m: "새 번호" if m[0] in fresh else m[0], value)
            if isinstance(value, dict):
                return {k: words(v, k) for k, v in value.items()}
            return [words(v, key) for v in value] if isinstance(value, list) else value

        def cell(table, col, value, was):
            if value is None:
                return None
            if (table, col) in self.times:
                return "시각"
            ref = self.ids.get((table, col))
            return ("새 번호" if value > top[ref] else value) if ref else value if was else words(value)

        def line(table, row):
            was = old.get(table, {}).get(name(table, row), {})
            return json.dumps({c: cell(table, c, v, c in was and was[c] == v) for c, v in row.items() if (table, c) not in self.noise},
                              ensure_ascii=False, sort_keys=True)
        return {t: Counter(line(t, r) for r in rows) for t, rows in state.items()}

    def learn(self, a: dict, b: dict, base: dict) -> None:
        """같은 것을 두 번 돌린 두 상태에서 서로 다른 칸은 난수로 보고 뺀다."""
        va, vb = self.view(a, base), self.view(b, base)
        for table in va.keys() & vb.keys():
            if va[table] != vb[table]:
                rows_a, rows_b = ([json.loads(r) for r in v[table].elements()] for v in (va, vb))
                for col in rows_a[0]:
                    if Counter(json.dumps(r[col]) for r in rows_a) != Counter(json.dumps(r[col]) for r in rows_b):
                        self.noise.add((table, col))

    def diff(self, got: dict, want: dict, base: dict) -> list[str]:
        """got 에만 있는 줄은 +, want 에만 있는 줄은 - 로 적는다. 같으면 빈 목록."""
        a, b = self.view(got, base), self.view(want, base)
        lines = []
        for t in sorted(a.keys() | b.keys()):
            more, less = a.get(t, Counter()) - b.get(t, Counter()), b.get(t, Counter()) - a.get(t, Counter())
            lines += [f"+ {t} {r}" for r in more.elements()] + [f"- {t} {r}" for r in less.elements()]
        return lines


def tables(lines: list[str]) -> frozenset[str]:
    return frozenset(line.split(" ", 2)[1] for line in lines)


def short(lines: list[str]) -> str:
    """표마다 는 줄과 준 줄의 수, 그리고 줄 몇 개."""
    counts = Counter(tuple(line.split(" ", 2)[:2]) for line in lines)
    head = ", ".join(f"{t} {sign}{n}" for (sign, t), n in sorted(counts.items(), key=lambda x: (x[0][1], x[0][0])))
    return "\n".join([head, *(line if len(line) <= 300 else line[:300] + "…" for line in lines[:4])])
