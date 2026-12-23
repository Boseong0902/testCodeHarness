"""testNewsFeed 대상. 불변식의 뜻은 invariants.md 에 있다."""
import asyncio
import importlib
import os
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from random import Random

from sqlalchemy import text

from harness.db import load_env
from harness.explore import Violation

load_env()
REPO = Path(__file__).parents[2]
# 상대 경로는 compose 와 같이 이 저장소를 기준으로 읽는다
NEWSFEED_PATH = (REPO / (os.environ.get("NEWSFEED_PATH") or "../tset/testNewsFeed")).resolve()
# 앞에 넣으면 대상의 tests 패키지가 이 저장소의 tests 를 가린다
sys.path.append(str(NEWSFEED_PATH))

name = "newsfeed"
impls = ["fanout", "live_rank"]
report_only = ("I3",)
repo = NEWSFEED_PATH
# check 가 읽는 테이블. I1 은 naive 와 두 구현체의 피드가 읽는 것을 모두 넣는다. I4 는 테이블이 아니라 오류를 본다
watched = {
    "I1": ("club_members", "fanout_pull_clubs", "fanout_pull_users", "feed_items", "feed_rank_live",
           "feed_rank_live_clock", "follows", "likes", "post_counters", "posts", "users"),
    "I2": ("likes", "post_counters", "posts"),
    "I3": ("posts",),
}
not_checked = (
    "서로 다른 동호회에 걸친 겹침(드물게만 본다). 작업을 사례마다 동호회 하나로 모은다",
    "끌어오기로 분류된 동호회 · 사용자(fanout 의 하이브리드 경로). 작은 세계는 모두 우편함에 넣는다",
    "쓰기와 동시에 읽는 피드, 쪽 넘기기, 여러 앱 프로세스의 캐시",
    "문장 하나가 실행되는 도중의 끊김(문장 앞에서만 끊는다)",
)

_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # 대상 폴더에 __pycache__ 를 쓰지 않는다
writes = importlib.import_module("app.writes")
optimized = importlib.import_module("app.feed.optimized")
feeds = {n: importlib.import_module(f"app.feed.{n}") for n in ("naive", *impls)}
sys.dont_write_bytecode = _bytecode

# 작은 세계. 번호는 RESTART IDENTITY 라 늘 1부터다. 동호회 c 의 회장은 사용자 c 다
USERS, CLUBS, POSTS = range(1, 6), range(1, 3), range(1, 7)
PERIODIC = ("reconcile_like_counts", "tick")
VALID_RATIO = 0.9  # 처음 세계에서 성공할 인자를 고르는 비율. 나머지는 아무 값이다


@dataclass(frozen=True)
class Post:
    club: int
    sender: int
    visibility: str
    age_min: int = 0  # 몇 분 전 글인가
    likers: tuple[int, ...] = ()
    drift: int = 0  # post_counters 가 실제 좋아요 수와 처음부터 어긋난 값


@dataclass(frozen=True)
class World:
    members: dict[tuple[int, int], str]  # (동호회, 사용자) -> 상태
    follows: set[tuple[int, int]]  # (팔로우한 사람, 받은 사람)
    posts: dict[int, Post]


def make_world(seed: int) -> World:
    """처음 세계. gen_ops 와 reset 과 check 가 같은 세계를 보도록 시드만으로 정한다."""
    rng = Random(f"world-{seed}")
    members = {(c, u): "APPROVED" if u == c else status for c in CLUBS for u in USERS
               if (status := rng.choice([None, "PENDING", "APPROVED"])) or u == c}
    follows = {(a, b) for a in USERS for b in USERS if a != b and rng.random() < 0.5}
    posts = {}
    for p in POSTS:
        # 셋에 하나는 30분 전에 2일 경계(15번째는 30일 만료)를 넘은 글이다. 기준 시각이 1시간 전이라 tick 이 고칠 줄이 된다.
        # 나머지는 경계에서 30분 넘게 떨어뜨려, 실행하는 동안 시간이 흘러도 결과가 같다
        edge = rng.random() < 1 / 3
        age_min = rng.randint(1, 15) * 48 * 60 + 30 if edge else (rng.randrange(15) * 48 + rng.randint(2, 46)) * 60
        posts[p] = Post(rng.choice(CLUBS), rng.choice(USERS), rng.choice(["PUBLIC", "PRIVATE"]), age_min,
                        tuple(u for u in USERS if rng.random() < 0.5),
                        rng.choice([-1, 1]) if rng.random() < 1 / 3 else 0)
    return World(members, follows, posts)


def _candidates(world: World, posts: dict[int, Post]) -> dict[str, tuple[list[dict], Callable[[dict], bool]]]:
    """작업마다 (인자의 모든 값, 처음 세계에서 성공해 무언가를 바꾸는가)."""
    def member(club, user):
        return world.members.get((club, user)) == "APPROVED"

    def can_edit(a):
        p = posts[a["post_id"]]
        return a["me"] == p.club or (a["me"] == p.sender and member(p.club, a["me"]))

    def can_see(a):
        p = posts[a["post_id"]]
        return p.visibility == "PUBLIC" or member(p.club, a["me"])

    on_post = [{"me": u, "post_id": p} for u in USERS for p in posts]
    on_club = [{"me": u, "club_id": c} for u in USERS for c in CLUBS]
    on_user = [{"me": u, "user_id": v} for u in USERS for v in USERS]
    approvals = [{**a, "user_id": u} for a in on_club for u in USERS]
    return {
        "create_post": (on_club, lambda a: member(a["club_id"], a["me"])),
        "update_post": (on_post, can_edit),
        "delete_post": (on_post, can_edit),
        "like": (on_post, lambda a: can_see(a) and a["me"] not in posts[a["post_id"]].likers),
        "unlike": (on_post, lambda a: a["me"] in posts[a["post_id"]].likers),
        "request_join": (on_club, lambda a: (a["club_id"], a["me"]) not in world.members),
        "approve": (approvals, lambda a: a["me"] == a["club_id"]
                    and world.members.get((a["club_id"], a["user_id"])) == "PENDING"),
        "leave": (on_club, lambda a: a["me"] != a["club_id"] and (a["club_id"], a["me"]) in world.members),
        "follow": (on_user, lambda a: a["me"] != a["user_id"] and (a["me"], a["user_id"]) not in world.follows),
        "unfollow": (on_user, lambda a: (a["me"], a["user_id"]) in world.follows),
    }


def op_names(impl: str) -> list[str]:
    world = make_world(0)
    return [*_candidates(world, dict(world.posts)), "reconcile_like_counts", *(["tick"] if impl == "live_rank" else [])]


def op_function(op: str):
    # tick 은 앱 함수가 아니라 DB 함수 feed_rank_live_tick() 이다
    return None if op == "tick" else getattr(writes, op)


def gen_ops(rng: Random, impl: str, seed: int, only: set[str] | None = None) -> list[dict]:
    world = make_world(seed)
    posts = dict(world.posts)
    kinds = [k for k in op_names(impl) if only is None or k in only]
    if not kinds:
        return []
    # 동호회가 다르면 같은 행을 거의 건드리지 않아 겹쳐도 볼 것이 없다. 사례마다 하나를 골라 작업을 모은다
    club = rng.choice(CLUBS)

    def club_of(args: dict) -> int | None:
        return posts[args["post_id"]].club if "post_id" in args else args.get("club_id")

    ops = []
    for n in range(rng.randint(2, 6)):
        kind = rng.choice([*kinds, "resend"] if ops else kinds)
        if kind == "resend":
            op = dict(rng.choice(ops))
        elif kind in PERIODIC:
            op = {"op": kind}
        else:
            every, succeeds = _candidates(world, posts)[kind]
            good = [a for a in every if succeeds(a)] if rng.random() < VALID_RATIO else []
            near = [a for a in good if club_of(a) in (club, None)]
            op = {"op": kind, **rng.choice(near or good or every)}
            if kind in ("create_post", "update_post"):
                op |= {"visibility": rng.choice(["PUBLIC", "PRIVATE"]), "content": f"new{n}"}
        ops.append(op)
        if op["op"] == "create_post":  # 앞의 글 작성이 모두 성공하면 받을 번호다
            posts[len(posts) + 1] = Post(op["club_id"], op["me"], op["visibility"])
    return ops


async def reset(engine, impl: str, seed: int) -> None:
    world = make_world(seed)
    async with engine.connect() as conn:
        db = (await conn.execute(text("SELECT current_database()"))).scalar_one()
        if not db.endswith("_harness"):
            raise RuntimeError(f"시험용 DB 가 아니라서 비우지 않는다: {db}")

        async def insert(sql: str, rows: list[dict]) -> None:
            if rows:
                await conn.execute(text(sql), rows)

        # users 를 가리키는 표(clubs · posts · likes · feed_rank_live 등)는 CASCADE 로 같이 비운다
        await conn.execute(text("TRUNCATE users, feed_items, fanout_pull_clubs, fanout_pull_users"
                                " RESTART IDENTITY CASCADE"))
        await insert("INSERT INTO users (username) VALUES (:n)", [{"n": f"u{u}"} for u in USERS])
        await insert("INSERT INTO clubs (name, president_id) VALUES (:n, :p)", [{"n": f"c{c}", "p": c} for c in CLUBS])
        await insert("INSERT INTO club_members (club_id, user_id, status) VALUES (:c, :u, :s)",
                     [{"c": c, "u": u, "s": s} for (c, u), s in world.members.items()])
        await insert("INSERT INTO follows (follower_id, followee_id) VALUES (:a, :b)",
                     [{"a": a, "b": b} for a, b in sorted(world.follows)])
        await insert("INSERT INTO posts (club_id, sender_id, visibility, content, created_at)"
                     " VALUES (:c, :s, :v, :t, now() - :m * interval '1 minute')",
                     [{"c": p.club, "s": p.sender, "v": p.visibility, "t": f"old{n}", "m": p.age_min}
                      for n, p in world.posts.items()])
        await insert("INSERT INTO likes (post_id, user_id) VALUES (:p, :u)",
                     [{"p": n, "u": u} for n, p in world.posts.items() for u in p.likers])
        await insert("INSERT INTO post_counters (post_id, like_count) VALUES (:p, :n)",
                     [{"p": n, "n": len(p.likers)} for n, p in world.posts.items()])
        if impl == "fanout":
            await conn.execute(text("SELECT rebuild_feed_items(1000000000)"))
        else:
            # rebuild_feed_rank_live 와 같은 일을 1시간 전 기준 시각으로 한다
            await conn.execute(text("UPDATE feed_rank_live_clock SET snapshot_at = now() - interval '1 hour'"))
            await conn.execute(text("""
INSERT INTO feed_rank_live (post_id, club_id, sender_id, visibility, created_at, like_count, bucket)
SELECT p.id, p.club_id, p.sender_id, p.visibility, p.created_at, c.like_count,
       feed_rank_live_bucket(k.snapshot_at, p.created_at)
FROM posts p JOIN post_counters c ON c.post_id = p.id CROSS JOIN feed_rank_live_clock k
WHERE p.created_at >= k.snapshot_at - interval '30 days'"""))
        await insert("UPDATE post_counters SET like_count = like_count + :d WHERE post_id = :p",
                     [{"p": n, "d": p.drift} for n, p in world.posts.items() if p.drift])
        await conn.commit()


def bind(op: dict, impl: str):
    args = {k: v for k, v in op.items() if k != "op"}
    if op["op"] not in ("request_join", *PERIODIC):
        args["impl"] = impl

    async def run(conn):
        if op["op"] == "tick":  # app/main.py 의 tick_feed_rank_live 가 보내는 문장
            await conn.execute(text("SELECT feed_rank_live_tick()"))
            return await conn.commit()
        return await getattr(writes, op["op"])(conn, **args)
    return run


async def _feed(conn, impl: str, me: int, as_of) -> list[int]:
    ids, token = [], None
    for _ in range(50):
        page = await feeds[impl].feed(conn, me, token, as_of)
        ids += [item["id"] for item in page["items"]]
        token = page["next"]
        if token is None:
            return ids
    raise RuntimeError(f"{impl} 피드의 next 가 끝나지 않는다(사용자 {me})")


async def check(engine, impl: str, case, results) -> list[Violation]:
    found = []
    drift = {n: p.drift for n, p in make_world(case.seed).posts.items()}
    reconciled = any(op["op"] == "reconcile_like_counts" and result.status == "ok"
                     for op, result in zip(case.ops, results, strict=True))
    # 앱이 새로 뜬 것처럼 비운다. 사례마다 같은 번호를 다시 쓰므로 앞 사례의 글이 남으면 안 된다
    optimized.clear_caches()
    async with engine.connect() as conn:
        for r in (await conn.execute(text("""
SELECT p.id, c.like_count, (SELECT count(*) FROM likes l WHERE l.post_id = p.id) AS actual
FROM posts p LEFT JOIN post_counters c ON c.post_id = p.id ORDER BY p.id"""))).all():
            first = drift.get(r.id, 0)
            # 대조가 성공한 적이 없는데 0 이 됐으면 잃은 갱신이 처음 어긋남을 가린 것이다
            if r.like_count is None or r.like_count - r.actual not in ((0, first) if reconciled else (first,)):
                found.append(Violation("I2", f"글 {r.id}: like_count {r.like_count}, likes {r.actual}행,"
                                             f" 처음 어긋남 {first}"))
        # 일부러 어긋나게 둔 좋아요 수가 I1 의 순서를 바꾸지 않게 I2 를 잰 뒤 대조한다
        await writes.reconcile_like_counts(conn)
        if impl == "live_rank":
            # live_rank 는 as_of 를 받지 않고 순위표의 기준 시각을 쓴다. 주기 작업을 한 번 돌려 새 글 뒤로 옮긴다
            await conn.execute(text("SELECT feed_rank_live_tick()"))
            await conn.commit()
            as_of = (await conn.execute(text("SELECT snapshot_at FROM feed_rank_live_clock"))).scalar_one()
        else:
            as_of = (await conn.execute(text("SELECT clock_timestamp()"))).scalar_one()

        async def feeds_of(me: int) -> tuple[list[int], list[int]]:
            async with engine.connect() as own:
                return await _feed(own, "naive", me, as_of), await _feed(own, impl, me, as_of)

        for me, (expected, actual) in zip(USERS, await asyncio.gather(*map(feeds_of, USERS)), strict=True):
            if actual != expected:
                found.append(Violation("I1", f"사용자 {me}: naive {expected}, {impl} {actual}"))
        # 글 작성 작업마다 content 가 다르므로 같은 content 는 같은 요청을 다시 보낸 것이다
        sent = Counter(op["content"] for op in case.ops if op["op"] == "create_post")
        for r in await conn.execute(text("SELECT content, array_agg(id ORDER BY id) AS ids FROM posts"
                                         " GROUP BY content HAVING count(*) > 1 ORDER BY content")):
            if sent[r.content] > 1:
                found.append(Violation("I3", f"같은 글 작성 요청이 글 {r.ids} 로 남았다"))
    for op, result in zip(case.ops, results, strict=True):
        # 주기 작업은 요청이 아니고, 실패해도 다음 주기에 다시 한다(app/main.py)
        if result.status == "error" and op["op"] not in PERIODIC:
            found.append(Violation("I4", f"{op['op']}: {result.detail}"))
    return found
