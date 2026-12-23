---
name: check-change
description: 대상(testNewsFeed)의 코드를 바꾼 뒤, 새 코드가 기존 코드와 겹치거나 중간에 끊기거나 두 번 올 때 데이터가 어긋나는지 볼 때 쓴다. changed 탐색을 돌리고, 새 위반을 재생해 원인을 코드 문장으로 설명하고, 규칙 없는 테이블의 불변식 초안을 쓴다. 푸시 전 확인, "이 변경 괜찮은지 봐 줘", 탐색 보고서를 설명해 달라는 요청에도 쓴다.
---

# check-change

판정은 스크립트가 한다. 너는 결과를 읽고 설명하고 초안을 쓴다. 판정과 기준을 바꾸지 않는다.

- 고치지 않는 것: `targets/<대상>/invariants.md` · `known.json` · `cases/`. `pin` 도 하지 않는다. 훅 배선(`.claude/hooks/` · `.claude/settings.json` · `.githooks/` · `.git/config`)도 고치지 않는다. 훅이 막으면 돌아가지 말고 사람에게 말한다.
- 대상 저장소는 읽기만 한다. 쓰는 곳은 `reports/` 만이다.

## 준비

하네스 저장소 폴더에서 돌린다. DB 가 없으면 `docker compose up -d --wait`.
대상은 `../tset/testNewsFeed` 다. 다른 저장소(복사본 · 워크트리)를 보려면 명령 앞에 `NEWSFEED_PATH=<경로>` 를 붙인다.
구현체(`--impl`)는 `fanout` 또는 `live_rank` 다. 바꾼 코드가 어느 쪽인지에 맞추고, 둘 다 타면 둘 다 돌린다.

## 1. 탐색

```bash
PYTHONUTF8=1 uv run python -m harness changed --target newsfeed --impl fanout --since HEAD --runs 50
```

- `--since` 는 커밋 하나다(범위 `A..B` 는 안 된다). 그 커밋과 작업 트리의 diff 에서 바뀐 작업을 고른다. 커밋하지 않은 변경은 `HEAD`, 브랜치 전체면 대상 저장소의 `git merge-base HEAD main` 결과를 먼저 뽑아 그 값을 적는다.
- 빨리 볼 때 `--runs 50`(2 ~ 4분), 꼼꼼히 볼 때 `--runs 200`(약 13분). 10분을 넘길 수 있으면 백그라운드로 돌리고 끝나기를 기다린다. `--seed <수>` 로 시드를 정한다(기본 1).
- 종료 코드를 적는다: 0 바뀐 작업이 든 새 위반 없음, 1 있음, 2 실행 실패. 2 면 오류를 그대로 알리고 멈춘다.
- 출력 끝의 `보고서: <폴더>` 가 이번 보고서다. `reports/<시각>/` 에 `report.md` · `report.json` · 최소 사례 `case-<시드>-<불변식>.json` 이 있다.
- 「바뀐 작업이 없어 탐색하지 않았다」면 `unmapped` · `no_source` 를 알리고 끝낸다. 검사해서 통과한 것이 아니다.

`report.json` 의 필드:

| 필드 | 뜻 |
|---|---|
| `ops_changed` | diff 로 고른 작업 |
| `unmapped` / `no_source` | 작업을 고르지 못한 변경 파일 / diff 로 고를 수 없는 작업 |
| `violations[]` | `invariant`, `ops`, `fault`(끊기 필요), `count`, `case`(보고서 폴더 안 파일 이름), `status`(`new` · `known` · `undecided`), `known_id`, `has_changed`, `detail`, `first_seed`, `minimize_error` |
| `no_rules` | `{작업: [테이블]}`. 빈 목록은 없음, 값이 `null` 이면 그 작업의 발자국을 다 보지 못함, 전체가 `null` 이면 대상에 `watched` 가 없음. 바뀐 작업이 없으면 필드가 없다 |
| `not_checked` | 검사하지 못한 것(바뀐 작업이 없으면 없다) |

## 2. 새 위반마다 재생하고 원인을 적는다

대상은 `status` 가 `new` 이고 `has_changed` 인 것(`report.md` 의 「바뀐 작업이 든 새 위반」)이다.

```bash
PYTHONUTF8=1 uv run python -m harness replay reports/<보고서 폴더>/<case 파일>
```

`NEWSFEED_PATH` 를 붙였으면 재생에도 똑같이 붙인다.

사례 파일: `ops`(작업과 인자), `schedule`(작업 번호의 차례, 0부터), `faults`(`[작업 번호, n]` 은 그 작업의 n번째 문장 앞에서 연결을 끊는다, n 은 1부터).

재생 출력: `순서: [...]`, 작업마다 `{작업} -> ok | rejected | killed | error`, 끝에 `위반 <불변식>: <내용>` 또는 `위반 없음`.

`순서` 읽는 법: 숫자는 `ops` 의 번호다. 번호 i 가 k번째 나오면 작업 i 의 k번째 `execute` · `commit` · `rollback` 이 그때 실행됐다. 대상의 `app/writes.py`(와 거기서 부르는 함수)를 읽고, 인자에 따라 실제로 타는 갈래의 문장을 차례로 세어 맞춘다. `tick` 은 `SELECT feed_rank_live_tick()` 과 커밋이다. 개수가 맞지 않으면 잘못 맞춘 것이니 다시 센다.

원인은 사건 순서(재생 순서 그대로) → 깨진 불변식 → 코드 근거(파일 이름과 문장을 그대로 인용) 순서로 적는다. 기억으로 인용하지 말고 읽은 문장을 옮긴다.

재생이 종료 코드 1 이고 같은 불변식이면 「재현됨」, 아니면 「재현 안 됨」이라고 종료 코드와 함께 적는다. 재현되지 않은 것은 원인이 밝혀졌다고 쓰지 않는다. 추정이면 추정이라고 쓴다.

## 3. 「규칙 없음」 테이블마다 불변식 초안

`no_rules` 의 테이블마다 적는다. 대상의 스키마(`db/`)와 쓰는 코드를 읽고 쓴다.

- 테이블 이름
- 말로 쓴 조건
- 어긋난 행을 돌려주는 `SELECT` 한 문장(정상이면 0행)
- 근거가 된 코드(파일과 문장 인용)

`초안` 이라고 적는다. 테이블이 없으면 이 단계는 건너뛰고 그렇다고 말한다. 값이 `null` 인 작업은 「확인하지 못했다」로 알린다.

## 4. 적는 곳

- `reports/<보고서 폴더>/explain.md`: 실행한 명령과 종료 코드, 위반마다 작업 · 재현 여부 · 재생 출력 · 원인.
- `reports/<보고서 폴더>/invariant-draft.md`: 3단계의 초안.

셸이 아니라 파일 도구로 쓴다(본문에 기준 파일 경로가 있으면 셸 명령은 훅이 막는다). 기준 파일은 고치지 않는다.

## 5. 사람에게 묻는다

끝에 정할 것을 묻고 멈춘다.

- 결함을 고칠지
- `known.json` 에 알려진 위험으로 받을지
- 사례를 `pin` 할지(`cases/` 에 넣는 것은 사람이 정한다)
- 초안을 `invariants.md` 에 넣을지
