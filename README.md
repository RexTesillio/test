# mktdata

미국 주식 시세(OHLCV) 수집기. 투자 지표 모니터링과 백테스트에 쓸 **믿을 수 있는 데이터 저장소**를 만든다.
전체 계획(수집 → 모니터링 → 백테스트) 중 1단계인 수집 부분이다.

- 대상: 나스닥 100, SPY/QQQ/SOXX와 레버리지·인버스 ETF, SPDR 섹터 ETF 11개, 자산군 ETF(TLT, IEF, GLD, SHY), 섹터 ETF별 상위 10개 종목 (약 220종목)
- 주기: 일봉(상장 이후 전부), 1시간봉(최근 약 2년부터), 5분봉(최근 약 60일부터) → 이후 매일 쌓음
- 저장: SQLite 파일 하나 (`data/market.db`, WAL 모드). 서버 없음.
- 실행: n8n이 매일 CLI를 부르고 결과를 텔레그램으로 보냄.

## 빠른 시작

필요: macOS(또는 Linux), [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run mktdata universe refresh   # 종목 목록 채우기 (먼저 꼭 실행)
uv run mktdata backfill           # 과거 데이터 받기 (약 1시간 30분)
uv run mktdata validate           # 품질 검사
```

이후는 매일 `uv run mktdata daily`(= update + validate)를 돌리면 된다. n8n 설정은 [docs/operations.md](docs/operations.md) 참고.

## 명령

| 명령 | 하는 일 |
|---|---|
| `universe refresh` | 나스닥 100·섹터 ETF 구성 종목을 받아 날짜별 스냅샷 저장, 새 종목 추가 |
| `backfill [--symbols A,B]` | 받을 수 있는 가장 옛날부터 전부 받기 |
| `update [--symbols A,B]` | 마지막 저장 시점부터 겹쳐서(일봉 10일, 1시간봉 5일, 5분봉 3일) 받기 |
| `validate` | 품질 검사 (전체 이력) |
| `daily` | `update` + `validate`(빠진 날은 최근 30세션만) |

공통 옵션: `--db PATH`(기본 `data/market.db`, 환경변수 `MKTDATA_DB` 우선), `--config PATH`(기본 `config/universe.toml`).

모든 명령은 stdout에 **JSON 한 줄** 요약을 내고(로그는 stderr), 종료 코드로 상태를 알린다: `0` ok, `1` error, `3` 다른 실행이 돌고 있어 건너뜀.

## 데이터를 믿을 수 있게 하는 장치

- **원본 보존**: 다시 받은 값이 바뀌면 덮어쓰기 전 값을 `bar_revisions`에 남긴다. 출처에서 사라진 과거 데이터(60일 지난 5분봉 등)는 절대 지우지 않는다.
- **분할 처리**: 저장값은 고치지 않는다. 분할 기록(`corporate_actions`)을 보고 읽을 때 같은 기준으로 맞춘다.
- **품질 검사**: 이상한 OHLC, 빠진 거래일, 빠진 분봉, 오래된 종목, 주기 간 불일치를 `quality_issues`에 남긴다.
- **락 충돌 없음**: 쓰기는 수집기 하나만, 짧은 트랜잭션으로. 대시보드·노트북은 읽기 전용으로 열어 수집 중에도 막히지 않는다.
- **차단 방지**: Yahoo 요청마다 3~5초 쉬고, 100번마다 2분 더 쉰다. 막히면 5/10/20분 기다렸다 다시 시도한다.

## 데이터 읽기 (대시보드, 분석)

```python
from mktdata.db import connect_readonly
from mktdata.reader import read_bars

conn = connect_readonly("data/market.db")
df = read_bars(conn, "SPY", "5m")   # ts(UTC epoch), open, high, low, close, volume, adj_close
```

쓰기 연결(`connect_writer`)은 수집기 전용이다.

## 종목 바꾸기

`config/universe.toml`에서 ETF 목록, 섹터별 상위 종목 수(`top_n`), 티커 변경 별칭(`[aliases]`)을 고친다.
나스닥 100이나 섹터 상위에서 빠진 종목도 계속 수집한다.

## 구조

```
config/universe.toml   종목 설정
src/mktdata/           db, source(yfinance), store, universe, holdings, collect, reader, quality, cli
n8n/                   daily-update.json, weekly-universe.json
docs/operations.md     운영 가이드 (n8n, 잠자기 방지, 백업)
docs/superpowers/      설계 문서와 구현 계획
tests/                 uv run pytest
```

## 한계

- 무료 출처(yfinance)라 1시간봉·5분봉 과거는 짧다. 지금부터 쌓아야 긴 기록이 생긴다. **수집이 60일 넘게 멈추면 5분봉에 영구 구멍이 생긴다.**
- 나스닥 100에서 예전에 빠진 종목의 과거 시세는 없다(생존 편향). 구성 스냅샷은 지금부터 쌓는다.
