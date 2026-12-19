# testCodeHarness

겹치는 요청을 SQL 문장 단위로 섞어 데이터가 어긋나는 곳을 찾는다. 처음이면 `docs/프로젝트 설명서.md` 부터 읽는다. 계약은 `docs/구현 계획.md` 에 있다.

Docker 와 uv 가 필요하다. `slo` 는 PATH 의 k6 도 쓴다. 대상 `testNewsFeed` 는 `../tset/testNewsFeed` 에서 찾고, 다른 곳이면 `.env` 의 `NEWSFEED_PATH` 에 적는다.

```bash
cp .env.example .env            # POSTGRES_PASSWORD 를 적는다
docker compose up -d --wait     # 127.0.0.1:55460, DB feed_harness
uv sync

export PYTHONUTF8=1             # Windows 콘솔
uv run python -m harness explore --target newsfeed --impl fanout --runs 200 --seed 1
uv run python -m harness replay targets/newsfeed/cases/create_post-approve-I1.json
uv run python -m harness slo --target newsfeed --impl fanout
uv run python -m harness flows --target newsfeed
```

## explore · replay

먼저 세계 `--pairs` 개(기본 2, 0 이면 끈다)마다 작업 종류의 순서 있는 쌍을 모두 「첫째를 커밋 직전에 세우고 → 둘째를 끝까지 → 첫째 커밋」으로 돌린다. 그다음 시드 `--runs` 개의 무작위 사례를 순서 3가지로 돌린다. 쌍 훑기가 약 500번, 시드 200개가 600번 실행이다.
사례 파일은 찾는 즉시 쓴다. 이름은 `case-<시드>-<불변식>.json`, 쌍에서 찾았으면 `case-<시드>-<첫째>-<둘째>-<불변식>.json` 이다. 처음 세계(`world`)가 들어 있어 세계를 만드는 코드가 바뀌어도 재생된다. `world` 가 없는 옛 사례는 실행 실패(2)다.

종료 코드: 0 새 위반 없음, 1 새 위반 있음, 2 실행 실패. 알려진 위험은 `targets/newsfeed/known.json` 에 적는다.
`replay` 는 알려진 위험과 견주지 않는다. 위반이 재현되면 1 이다(결정 대기만 나오면 0).

## slo

`slo --target newsfeed --impl fanout [--repeats 3] [--duration 20s]`. 앱을 띄우고 k6 로 부하를 준 뒤 피드 p95 · 오류율, DB 연결을 모두 끊은 뒤의 회복 시간을 중앙값으로 `targets/newsfeed/slo.json` 과 견준다. 부하가 끝나면 좋아요 수가 실제 행 수와 같은지 본다. `naive` 도 잴 수 있다.
종료 코드: 0 기준 안, 1 기준 밖이거나 좋아요 수가 어긋나거나 k6 가 못 보낸 요청이 있음, 2 실행 실패. 지금 기준은 예로 든 값이고 확정이 아니다. 다른 일이 도는 PC 에서는 숫자가 흔들린다.

## flows

`targets/newsfeed/flows.json` 이 대상의 라우트 · 주기 작업과 같은지 보고, 흐름마다 보내는 SQL 의 순서를 찍는다. 종료 코드: 0 같음, 1 빠지거나 없어진 흐름이 있음, 2 실행 실패.

## benchmark

```bash
uv run python -m benchmark run      # 결함을 심은 사본마다 기존 시험 · 단순 동시 실행 · 하네스로 잰다. 몇 시간 걸린다
uv run python -m benchmark report   # 원자료에서 docs/효과 측정.md 를 만든다
```

결과는 `benchmark/results/<날짜>.json` 에 하나씩 쓴다. 같은 명령을 다시 부르면 끝난 것은 건너뛰고 실패한 것만 다시 잰다. 날이 바뀌었으면 `--results` 로 앞의 파일을 준다. 실행 수 · `--jobs` · 재는 코드 · 대상이 앞과 다르면 멈춘다.
종료 코드: 0 모두 쟀다, 2 실행 실패가 있거나 기준판이 깨끗하지 않다. 기존 시험만으로 얼마나 놓치는지 보는 것이고 방법은 `docs/구현 계획.md` 2-5 에 있다. 2026-12-19 에 잰 결과를 읽는 법은 `docs/효과 측정 해설.md` 에 있다.

## DB

실행할 때마다 DB 를 비운다. 기본은 `feed_harness` 이고 `HARNESS_DB` 로 바꾼다(같이 돌릴 때. 대상의 `db/init` 을 넣어 미리 만들어 둔다). 이름이 `_harness` 로 끝나지 않는 DB 는 비우지 않는다.
DB 를 만든 뒤 대상의 `db/init` 이 바뀌면 실행 실패(2)로 멈춘다. `docker compose down -v` 로 지우고 다시 올린다.
