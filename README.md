# testCodeHarness

겹치는 요청을 SQL 문장 단위로 섞어 데이터가 어긋나는 곳을 찾는다. 처음이면 `docs/프로젝트 설명서.md` 부터 읽는다. 계약은 `docs/구현 계획.md` 에 있다.

Docker 와 uv 가 필요하다. 대상 `testNewsFeed` 는 `../tset/testNewsFeed` 에서 찾고, 다른 곳이면 `.env` 의 `NEWSFEED_PATH` 에 적는다.

```bash
cp .env.example .env            # POSTGRES_PASSWORD 를 적는다
docker compose up -d --wait     # 127.0.0.1:55460, DB feed_harness
uv sync

export PYTHONUTF8=1             # Windows 콘솔
uv run python -m harness explore --target newsfeed --impl fanout --runs 200 --seed 1
uv run python -m harness replay targets/newsfeed/cases/create_post-approve-I1.json
```

사례마다 순서 3가지로 돌린다. 시드 200개(600번 실행)에 8 ~ 15분 걸린다. 사례 파일 이름은 `case-<시드>-<불변식>.json` 이고 찾는 즉시 쓴다.

종료 코드: 0 새 위반 없음, 1 새 위반 있음, 2 실행 실패. 알려진 위험은 `targets/newsfeed/known.json` 에 적는다.
`replay` 는 알려진 위험과 견주지 않는다. 위반이 재현되면 1 이다(결정 대기만 나오면 0).

실행할 때마다 `feed_harness` 를 비운다. 이름이 `_harness` 로 끝나지 않는 DB 는 비우지 않는다.
