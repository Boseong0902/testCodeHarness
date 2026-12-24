# testCodeHarness

겹치는 요청을 SQL 문장 단위로 섞어 데이터가 어긋나는 곳을 찾는다. 처음이면 `docs/프로젝트 설명서.md` 부터 읽는다. 계약은 `docs/구현 계획.md` 에 있다.

Docker 와 uv 가 필요하다. 대상 `testNewsFeed` 는 `../tset/testNewsFeed` 에서 찾고, 다른 곳이면 `.env` 의 `NEWSFEED_PATH` 에 적는다.

```bash
cp .env.example .env            # POSTGRES_PASSWORD 를 적는다
docker compose up -d --wait     # 127.0.0.1:55460, DB feed_harness
uv sync

export PYTHONUTF8=1             # Windows 콘솔
uv run python -m harness explore --target newsfeed --impl fanout --runs 200 --seed 1
uv run python -m harness replay targets/newsfeed/cases/approve-create_post-I1.json
```

사례마다 순서 3가지로 돌린다. 시드 200개(600번 실행)에 8 ~ 15분 걸린다. 사례 파일 이름은 `case-<시드>-<불변식>.json` 이고 찾는 즉시 쓴다.

종료 코드: 0 새 위반 없음, 1 새 위반 있음, 2 실행 실패, 4 바뀐 코드에 닿는 작업이 하나도 없음(`changed` 만). 알려진 위험은 `targets/newsfeed/known.json` 에 적는다.
`replay` 는 알려진 위험과 견주지 않는다. 위반이 재현되면 1 이다(결정 대기만 나오면 0).

실행할 때마다 `feed_harness` 를 비운다. 이름이 `_harness` 로 끝나지 않는 DB 는 비우지 않는다.

## 바뀐 작업 보기

```bash
uv run python -m harness changed --target newsfeed --impl fanout --since HEAD --runs 50 --jobs 4
```

`changed` 는 바뀐 작업마다 같은 요청 두 번, 모든 문장에서 끊고 다시 보내기, 짝마다 모든 문장 사이에 끼어들기를 빠짐없이 돌린 뒤 무작위 탐색을 한다. `--jobs N` 은 시험 DB 를 N 개 복사해 나란히 돌린다. 위 명령은 바뀐 작업 하나에 1분쯤 걸린다(`approve` 64초).

사람이 적은 규칙이 없어도, DB 전체를 견주어 아래 셋을 의심으로 적는다.

| 이름 | 뜻 |
|---|---|
| `SERIAL` | 두 작업을 겹쳐 돌린 결과가, 어느 차례로 하나씩 돌린 결과와도 다르다 |
| `TWICE` | 같은 요청을 차례로 두 번 보내 둘 다 성공했고, 한 번 보낸 것과 다르다 |
| `RETRY` | 끊긴 뒤 다시 보낸 결과가, 한 번 성공한 것과 다르다 |

셋은 「결정 대기」라서 종료 코드에 들어가지 않는다. 종료 코드가 0 이어도 보고서의 「결정 대기」를 읽는다. 하나씩 차례로 돌려도 생기는 잘못은 이 셋으로 보이지 않으므로 사람이 규칙(불변식)을 적어야 한다.

## 언제 돌리나

| 언제 | 무엇 |
|---|---|
| 커밋 전(pre-commit) | 기준 파일 검사만 한다(몇 초). 탐색은 시드 50개에 2 ~ 4분이라 커밋마다 돌리기엔 길다 |
| 푸시 전 · CI | 대상의 시험에서 `check_changed(since=<머지 기준점>, runs=50)` |

CI 설정 파일은 두지 않는다. 하네스는 대상 저장소에 파일을 두지 않는다. 아래는 사람이 대상의 `tests/test_overlap.py` 로 넣어 쓰는 예시다.

```python
import os
import subprocess
from pathlib import Path

TARGET = Path(__file__).parents[1]
os.environ["NEWSFEED_PATH"] = str(TARGET)  # harness 를 import 하기 전에 정한다


def test_changed_code_has_no_new_violation():
    from harness.api import check_changed

    base = subprocess.check_output(["git", "-C", str(TARGET), "merge-base", "HEAD", "main"], text=True).strip()
    check_changed("newsfeed", "fanout", since=base, runs=50)
```

하네스 저장소 폴더에서 돌린다(하네스의 의존성과 DB 를 쓴다). 새 위반이 있으면 시험이 실패하고 사례 파일 경로가 나온다. 바뀐 코드가 있는데 닿는 작업이 하나도 없어도 실패한다(`NotSeen`). 그 코드를 부르는 작업을 대상에 더한다.

```bash
PYTHONUTF8=1 uv run python -m pytest ../tset/testNewsFeed/tests/test_overlap.py --noconftest
```

`main` 위에서 돌리면 머지 기준점이 `HEAD` 라 커밋하지 않은 변경만 본다.

## 기준 파일 보호

`targets/<대상>/invariants.md` · `known.json` · `cases/` 는 사람이 정한다.

- Claude Code 세션: `.claude/settings.json` 의 PreToolUse 훅이 AI 의 수정, `pin`, 커밋 훅 건너뛰기를 막는다. 따로 켤 것이 없다.
- 훅 자신과 배선(`.claude/hooks/` · `.claude/settings.json` · `.githooks/` · `.git/config`)도 AI 는 못 고친다. 훅을 고치는 일은 사람이 한다. `.git/config` 를 뺀 셋은 커밋 전 검사도 막으므로 커밋할 때 `BASELINE_OK=1` 이 든다.
- 커밋: 아래를 사람이 한 번 실행해 켠다. 사람이 기준 파일을 고쳐 커밋할 때는 `BASELINE_OK=1 git commit`.

```bash
git config core.hooksPath .githooks
```

셸의 모든 우회를 막지는 못한다(변수 · 글로브로 경로 만들기, `rm -rf targets/newsfeed` 처럼 상위 폴더를 통째로 지우기 등). 마지막 방어는 커밋 전 검사와 사람의 리뷰다.

## 스킬

이 저장소 폴더에서 연 Claude Code 세션에서 `/check-change` 를 치거나 「이 변경 겹침 장애 확인해 줘」라고 한다. 탐색하고, 새 위반을 재생해 원인을 설명하고, 불변식 초안을 `reports/<보고서 폴더>/` 에 쓴다. 판정은 스크립트가 하고, 기준에 넣을지는 사람이 정한다.
