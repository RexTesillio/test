# 시세 수집기 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 약 200개 미국 종목의 OHLCV(1d/1h/5m)를 SQLite 파일 하나에 쌓고, 품질을 검사하고, n8n이 호출해 텔레그램으로 결과를 알릴 수 있는 CLI를 만든다.

**Architecture:** `mktdata` 파이썬 패키지. 출처(yfinance)와 구성 종목 출처는 Protocol 뒤에 숨겨 테스트에서 가짜로 바꾼다. 쓰기는 CLI 프로세스 하나만, 종목×주기 단위 짧은 트랜잭션. 읽기 프로그램은 `connect_readonly`만 쓴다. 각 명령은 JSON 요약을 stdout에 찍고 종료 코드로 상태를 알린다.

**Tech Stack:** Python 3.12, uv, pandas, yfinance, exchange_calendars, openpyxl(SSGA 보유종목 xlsx), lxml(위키 표), pytest. 설정은 TOML(stdlib `tomllib`), CLI는 `argparse`, 파일 락은 `fcntl`.

**Spec:** `docs/superpowers/specs/2026-12-03-market-data-collector-design.md`

## Global Constraints

- 실행 환경: macOS Mac mini 한 대. 서버 프로세스 없음. DB는 파일 하나(`data/market.db`).
- 쓰기 주체는 수집기 CLI 하나. 다른 프로그램은 `connect_readonly`(`mode=ro`)만 쓴다.
- SQLite는 WAL 모드, 모든 연결 `busy_timeout = 30000` ms.
- 네트워크 호출 중에는 트랜잭션을 열지 않는다. 받고 → 짧게 쓴다.
- 시각은 UTC epoch 초(INTEGER). 일봉 `ts`는 세션 날짜의 00:00 UTC.
- 정규장 데이터만 (`prepost=False`).
- 출처에서 사라진 과거 데이터는 절대 지우지 않는다. `DELETE FROM bars`는 코드 어디에도 없다.
- 수정 이력: OHLCV 중 하나라도 상대 오차 `1e-6` 초과 변경 시에만 `bar_revisions`에 기존 행 보관. adj_close만 바뀌면 이력 없이 덮어쓴다.
- 테스트는 네트워크 없이 돈다. 실제 yfinance 호출 테스트는 `@pytest.mark.network`로 표시하고 기본 실행에서 제외.
- 출처 한계: 1d `period="max"`, 1h 최근 730일, 5m 최근 60일.

## Review Focus

1. **한 종목 실패(예외/빈 응답)** → 그 종목만 실패로 세고 나머지는 계속 수집. 요약의 `errors`에 종목명이 남아야 한다. (Task 6 `test_one_symbol_failure_does_not_stop_run`)
2. **NaN 행** (거래정지 등으로 yfinance가 NaN OHLC를 줌) → 저장하지 않는다. (Task 3 `test_normalize_drops_nan_rows`)
3. **DST 경계와 tz-aware 인덱스** → 3월/11월 서머타임 전환일 분봉이 올바른 UTC epoch로 변환. (Task 3 `test_normalize_converts_new_york_dst_to_utc`)
4. **실행 중 예외** → runs 행이 `error`로 닫히고, 락이 풀리고, JSON이 찍히고, 종료 코드 1. (Task 9 `test_crash_records_error_and_releases_lock`)
5. **대시보드가 DB 없는 상태에서 읽기 연결** → 빈 DB를 만들지 않고 `FileNotFoundError`. (Task 1 `test_readonly_missing_file_raises`)

---

## 파일 구조

```
pyproject.toml
config/universe.toml          # 수동 ETF 목록, top_n, 섹터 ETF 목록
src/mktdata/__init__.py
src/mktdata/__main__.py       # python -m mktdata → cli.main
src/mktdata/db.py             # 연결, 스키마
src/mktdata/lock.py           # 중복 실행 방지
src/mktdata/runs.py           # runs 테이블 기록, 연속 실패 일수
src/mktdata/source.py         # PriceSource Protocol, 정규화, YFinanceSource
src/mktdata/store.py          # bars upsert + 수정 이력, corporate_actions
src/mktdata/config.py         # 설정 로드
src/mktdata/holdings.py       # HoldingsSource Protocol, 나스닥100/SSGA 구현
src/mktdata/universe.py       # 종목 테이블, 스냅샷, 대상 종목, 비활성 처리
src/mktdata/collect.py        # backfill / update 오케스트레이션
src/mktdata/reader.py         # 읽기 API (분할 기준 맞춤)
src/mktdata/quality.py        # 품질 검사
src/mktdata/cli.py            # argparse, JSON 요약, 종료 코드
tests/fakes.py                # FakePriceSource, FakeHoldingsSource
tests/test_*.py
n8n/daily-update.json         # n8n 워크플로 내보내기
n8n/weekly-universe.json
docs/operations.md            # 설치, n8n, 잠자기 해제, 백업
```

공통 타입은 각 Task의 Interfaces에 정의된 이름을 그대로 쓴다.

---

### Task 1: 프로젝트 뼈대 + DB 연결/스키마

**Files:**
- Create: `pyproject.toml`, `src/mktdata/__init__.py`, `src/mktdata/db.py`, `tests/test_db.py`, `.gitignore`(`data/`, `.venv/`)

**Interfaces:**
- Produces:
  - `connect_writer(path: Path) -> sqlite3.Connection` — 디렉터리/파일 없으면 생성, `journal_mode=WAL`, `busy_timeout=30000`, `foreign_keys=ON`, `init_schema` 호출. `isolation_level=None`(트랜잭션은 호출자가 `with transaction(conn):`로 명시).
  - `connect_readonly(path: Path) -> sqlite3.Connection` — `file:{path}?mode=ro` URI, `busy_timeout=30000`. 파일 없으면 `FileNotFoundError`.
  - `transaction(conn) -> ContextManager` — `BEGIN IMMEDIATE` / `COMMIT` / 예외 시 `ROLLBACK`.
  - `init_schema(conn) -> None` — 아래 테이블, `IF NOT EXISTS`.

스키마 (컬럼 이름 고정, 이후 Task가 그대로 사용):

```sql
symbols(symbol TEXT PRIMARY KEY, kind TEXT NOT NULL,          -- 'stock'|'etf'
        first_seen TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',  -- 'active'|'inactive'
        empty_streak INTEGER NOT NULL DEFAULT 0, alias_of TEXT)
bars(symbol TEXT, interval TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL,
     volume INTEGER, adj_close REAL, fetched_at INTEGER NOT NULL,
     PRIMARY KEY(symbol, interval, ts)) WITHOUT ROWID
bar_revisions(symbol TEXT, interval TEXT, ts INTEGER, open REAL, high REAL, low REAL, close REAL,
     volume INTEGER, adj_close REAL, fetched_at INTEGER, replaced_at INTEGER, run_id INTEGER)
corporate_actions(symbol TEXT, date TEXT, kind TEXT, value REAL, recorded_at INTEGER NOT NULL,
     PRIMARY KEY(symbol, date, kind))                         -- kind 'split'|'dividend'; split value = 새주식/옛주식
universe_snapshots(snapshot_date TEXT, source TEXT, symbol TEXT, weight REAL,
     PRIMARY KEY(snapshot_date, source, symbol))              -- source 'NDX' 또는 섹터 ETF 티커
runs(run_id INTEGER PRIMARY KEY, command TEXT, started_at INTEGER, finished_at INTEGER,
     status TEXT,                                             -- 'running'|'ok'|'error'|'skipped_locked'
     symbols_processed INTEGER DEFAULT 0, rows_inserted INTEGER DEFAULT 0,
     rows_revised INTEGER DEFAULT 0, issues INTEGER DEFAULT 0, error TEXT)
quality_issues(run_id INTEGER, symbol TEXT, interval TEXT, kind TEXT, detail TEXT, ts INTEGER)
```

- [ ] **Step 1: 실패 테스트 작성** — `tests/test_db.py`
  - `test_writer_enables_wal`: `PRAGMA journal_mode` == `"wal"`, 7개 테이블 존재.
  - `test_readonly_cannot_write`: 읽기 연결에서 `INSERT INTO symbols ...` → `sqlite3.OperationalError`.
  - `test_readonly_missing_file_raises`: 없는 경로 → `FileNotFoundError`, 파일 생성되지 않음.
  - `test_reader_not_blocked_by_writer` (락 문제 증명): 쓰기 연결이 `transaction` 안에서 `bars`에 1000행 삽입하며 `subprocess`(또는 `multiprocessing`)로 띄운 리더가 0.5초 동안 `SELECT count(*) FROM bars`를 반복. 리더 프로세스 종료 코드 0, 예외 0회. 그 다음 반대로, 리더가 긴 읽기 트랜잭션을 연 채 쓰기 커밋 성공.
- [ ] **Step 2:** `uv run pytest tests/test_db.py -v` → FAIL (모듈 없음)
- [ ] **Step 3:** `pyproject.toml`(패키지 `mktdata`, src 레이아웃, 스크립트 `mktdata = "mktdata.cli:main"`, pytest 마커 `network`, 기본 `-m "not network"`)과 `db.py` 구현.
- [ ] **Step 4:** `uv run pytest tests/test_db.py -v` → PASS
- [ ] **Step 5:** Commit `feat: sqlite connections and schema with WAL`

---

### Task 2: 중복 실행 락 + runs 기록

**Files:**
- Create: `src/mktdata/lock.py`, `src/mktdata/runs.py`, `tests/test_lock.py`, `tests/test_runs.py`

**Interfaces:**
- Consumes: `connect_writer`, `transaction` (Task 1)
- Produces:
  - `class AlreadyRunning(Exception)`
  - `single_instance(lock_path: Path) -> ContextManager[None]` — `fcntl.flock(LOCK_EX | LOCK_NB)`; 잡혀 있으면 `AlreadyRunning`. 프로세스가 죽으면 OS가 자동 해제.
  - `start_run(conn, command: str, now: int) -> int` — status `'running'` 행 삽입, run_id 반환.
  - `finish_run(conn, run_id: int, status: str, now: int, *, symbols_processed=0, rows_inserted=0, rows_revised=0, issues=0, error: str | None = None) -> None`
  - `failure_streak_days(conn, command: str) -> int` — 가장 최근부터 거슬러, `status != 'ok'`인 실행만 있는 **서로 다른 UTC 날짜** 수. 가장 최근 날짜에 `ok`가 하나라도 있으면 0. `skipped_locked`도 실패로 센다.

- [ ] **Step 1: 실패 테스트**
  - `test_second_lock_raises`: 같은 경로로 중첩 `single_instance` → `AlreadyRunning`; 바깥 블록 종료 후 다시 잡기 성공.
  - `test_lock_released_on_exception`: 블록 안에서 예외 → 이후 잡기 성공.
  - `test_failure_streak_counts_days`: update 실행 기록 [D1 ok, D2 error, D3 error, D3 error, D4 skipped_locked] → 3. [.., D4 error, D4 ok] → 0. 기록 없음 → 0.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: single-instance lock and run log`

---

### Task 3: 가격 출처 어댑터

**Files:**
- Create: `src/mktdata/source.py`, `tests/fakes.py`, `tests/test_source.py`

**Interfaces:**
- Produces:
  - `INTERVALS = ("1d", "1h", "5m")`
  - `MAX_LOOKBACK_DAYS = {"1h": 729, "5m": 59}` (1d는 `period="max"`)
  - `BAR_COLUMNS = ["ts", "open", "high", "low", "close", "volume", "adj_close"]`
  - `@dataclass(frozen=True) class Action: date: str; kind: str; value: float` (date `YYYY-MM-DD`)
  - `class PriceSource(Protocol)`:
    - `fetch_bars(symbol: str, interval: str, start: datetime | None) -> pd.DataFrame` — `BAR_COLUMNS`, `ts` int UTC epoch 오름차순. `start=None`이면 받을 수 있는 최대 과거. 데이터 없으면 빈 DataFrame(열은 있음).
    - `fetch_actions(symbol: str) -> list[Action]`
  - `normalize(raw: pd.DataFrame, interval: str) -> pd.DataFrame` — yfinance `history(auto_adjust=False, actions=False, prepost=False)` 결과를 `BAR_COLUMNS`로. 1d는 인덱스 날짜(거래소 현지 날짜)의 00:00 UTC, 분봉은 tz-aware 인덱스를 UTC로. OHLC 중 NaN 있는 행 제거. 분봉은 `adj_close` = NaN.
  - `class YFinanceSource(PriceSource)` — `yf.Ticker(symbol).history(...)`; 요청 사이 `sleep(0.5)`; 1h/5m은 `start`를 `now - MAX_LOOKBACK_DAYS`보다 앞서지 않게 자름. `fetch_actions`는 `ticker.splits`, `ticker.dividends`.
- `tests/fakes.py`: `FakePriceSource(bars: dict[(symbol, interval), DataFrame], actions: dict[symbol, list[Action]], fail: set[str] = ())` — `fail`에 든 종목은 `RuntimeError`. 호출 기록을 `calls` 리스트에 남김.

- [ ] **Step 1: 실패 테스트** (yfinance 모양을 흉내 낸 DataFrame으로)
  - `test_normalize_daily_uses_session_date_midnight_utc`: 인덱스 `2026-03-02 00:00-05:00` → `ts == 1772409600` (2026-03-02T00:00Z).
  - `test_normalize_converts_new_york_dst_to_utc`: 5m 인덱스 `2026-03-06 09:30-05:00` → 14:30Z, `2026-03-09 09:30-04:00` → 13:30Z.
  - `test_normalize_drops_nan_rows`: 3행 중 1행 OHLC NaN → 2행.
  - `test_normalize_empty`: 빈 입력 → 빈 DataFrame, 열 == `BAR_COLUMNS`.
  - `@pytest.mark.network test_yfinance_smoke`: `YFinanceSource().fetch_bars("SPY", "1d", start=최근 10일)` 행 > 0.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: price source adapter and normalization`

---

### Task 4: bars upsert + 수정 이력 + 기업 이벤트 저장

**Files:**
- Create: `src/mktdata/store.py`, `tests/test_store.py`

**Interfaces:**
- Consumes: `transaction` (Task 1), `BAR_COLUMNS`, `Action` (Task 3)
- Produces:
  - `REL_TOL = 1e-6`
  - `@dataclass class UpsertResult: inserted: int = 0; revised: int = 0` (+ `__add__`)
  - `upsert_bars(conn, symbol: str, interval: str, df: pd.DataFrame, run_id: int, now: int) -> UpsertResult` — 한 번의 `transaction`. 새 키 → INSERT. 기존 키에서 OHLCV 중 하나라도 `abs(a-b) > REL_TOL * max(abs(a), abs(b), 1e-12)` (volume은 정확히 비교) → 기존 행을 `bar_revisions`에 복사(`replaced_at=now`, `run_id`) 후 UPDATE, `revised += 1`. OHLCV 같고 adj_close만 다름 → 이력 없이 UPDATE(`revised`에 안 셈). 완전히 같음 → 아무것도 안 함(`fetched_at`도 그대로).
  - `last_ts(conn, symbol: str, interval: str) -> int | None`
  - `upsert_actions(conn, symbol: str, actions: list[Action], now: int) -> list[Action]` — 새로 추가된 것만 반환(`recorded_at=now`).

- [ ] **Step 1: 실패 테스트**
  - `test_insert_new_rows`: 3행 → `inserted=3, revised=0`.
  - `test_identical_refetch_is_noop`: 같은 데이터 다시 → `0, 0`, `fetched_at` 불변, revisions 0행.
  - `test_float_noise_not_revision`: close에 `1e-9` 더함 → `revised=0`.
  - `test_real_change_keeps_old_row`: close 100 → 50 → `revised=1`, `bar_revisions`에 close=100 행 1개, `bars` close=50.
  - `test_adj_close_only_change_overwrites_without_revision`: adj_close만 변경 → `revised=0`, revisions 0행, bars adj_close 갱신.
  - `test_missing_rows_are_not_deleted`: 5행 저장 후 뒤쪽 2행만 다시 upsert → bars 여전히 5행.
  - `test_upsert_actions_returns_only_new`.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: bar upsert with revision history`

---

### Task 5: 종목 유니버스 (설정, 구성 종목 출처, 스냅샷, 대상 목록)

**Files:**
- Create: `config/universe.toml`, `src/mktdata/config.py`, `src/mktdata/holdings.py`, `src/mktdata/universe.py`, `tests/test_universe.py`
- Modify: `tests/fakes.py` (FakeHoldingsSource 추가)

**Interfaces:**
- Consumes: `transaction` (Task 1)
- Produces:
  - `config/universe.toml` 내용 (스펙 값 그대로):
    ```toml
    top_n = 10
    inactive_after_empty = 10
    index_etfs = ["SPY", "QQQ", "SOXX"]
    leveraged_etfs = ["QLD", "TQQQ", "QID", "SQQQ", "SSO", "UPRO", "SPXL", "SDS", "SPXU", "SPXS", "SOXL", "SOXS"]
    sector_etfs = ["XLK", "XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLU"]
    asset_etfs = ["TLT", "IEF", "GLD", "SHY"]
    [aliases]   # 옛 티커 = 새 티커, 수동 등록
    ```
  - `@dataclass class UniverseConfig: top_n: int; inactive_after_empty: int; etfs: list[str]` (네 ETF 목록 합친 것, 순서 유지); `sector_etfs: list[str]`; `aliases: dict[str, str]`
  - `load_universe_config(path: Path) -> UniverseConfig`
  - `class HoldingsSource(Protocol)`: `nasdaq100() -> list[str]`; `etf_holdings(etf: str) -> list[tuple[str, float]]` (비중 내림차순)
  - `class WebHoldingsSource` — 나스닥100: `pd.read_html("https://en.wikipedia.org/wiki/Nasdaq-100")`에서 `Ticker` 열 있는 표. 섹터 ETF: SSGA 일별 보유종목 xlsx `https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/holdings-daily-us-en-{etf.lower()}.xlsx` (헤더 행은 `Ticker` 셀을 찾아 결정, 현금/선물 등 티커 없는 행 제외). 티커의 `.`은 `-`로 (BRK.B → BRK-B, yfinance 표기).
  - `refresh_universe(conn, cfg: UniverseConfig, holdings: HoldingsSource, today: str, now: int) -> dict` — 반환 `{"ndx": int, "sector_symbols": int, "new_symbols": [str]}`. 스냅샷: `source='NDX'`(weight NULL), 각 섹터 ETF는 전체 보유종목을 비중과 함께 저장. 수집 대상 추가: NDX 전체 + 섹터별 상위 `top_n` + `cfg.etfs`. 이미 있는 종목은 건드리지 않음(편출돼도 유지 — **사용자 결정**). 같은 날 두 번 실행해도 중복 없음. 한 출처 실패 시 나머지는 진행하고 예외 정보를 반환 dict의 `"errors"`에 넣음.
  - `target_symbols(conn) -> list[str]` — `status='active'` 이고 `alias_of IS NULL`인 모든 종목, 정렬.
  - `record_fetch_result(conn, symbol: str, empty: bool, threshold: int) -> bool` — 빈 응답이면 `empty_streak+1`, 아니면 0으로. `threshold` 도달 시 `status='inactive'`, True 반환.
  - `apply_aliases(conn, aliases: dict[str, str]) -> None` — 옛 티커 행에 `alias_of` 설정, 새 티커 없으면 추가.

- [ ] **Step 1: 실패 테스트** (FakeHoldingsSource 사용)
  - `test_refresh_adds_ndx_sector_top_and_etfs`: NDX 3종목, XLK 보유 12종목(그중 1개 NDX와 겹침), top_n=10 → 대상 = 3 + 9 + ETF 수, 중복 없음.
  - `test_removed_symbol_stays_targeted`: 1차 refresh 뒤 NDX에서 한 종목 빠진 2차 refresh → `target_symbols`에 그대로 있음.
  - `test_snapshots_dated_and_idempotent`: 같은 날 두 번 → 스냅샷 행 수 동일.
  - `test_one_holdings_failure_continues`: XLE 조회 예외 → 나머지 저장, `errors`에 "XLE".
  - `test_inactive_after_threshold`: threshold=3에서 빈 응답 3회 → inactive, `target_symbols`에서 빠짐, 중간에 비지 않은 응답 오면 streak 0.
  - `test_alias_excluded_from_targets`: `{"FB": "META"}` → FB 제외, META 포함.
  - `test_load_universe_config`: 실제 `config/universe.toml` 로드 → `etfs` 길이 30, `top_n == 10`.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: universe config, holdings sources, snapshots`

---

### Task 6: backfill / update 수집

**Files:**
- Create: `src/mktdata/collect.py`, `tests/test_collect.py`

**Interfaces:**
- Consumes: `PriceSource`, `INTERVALS` (Task 3), `upsert_bars`, `last_ts`, `upsert_actions`, `UpsertResult` (Task 4), `target_symbols`, `record_fetch_result` (Task 5)
- Produces:
  - `OVERLAP_DAYS = {"1d": 10, "1h": 5, "5m": 3}`
  - `@dataclass class CollectResult: symbols_processed: int; rows_inserted: int; rows_revised: int; errors: dict[str, str]; new_actions: dict[str, list[Action]]; inactivated: list[str]`
  - `collect(conn, source: PriceSource, symbols: list[str], mode: str, run_id: int, now: int, inactive_after: int) -> CollectResult` — `mode` 'backfill'|'update'.
    - 종목마다: `fetch_actions` → `upsert_actions`. 새 split/dividend 있으면 이 종목 1d는 `start=None`(전체)로 받는다.
    - 주기마다: `last_ts`가 None이거나 mode='backfill'이면 `start=None`, 아니면 `last_ts - OVERLAP_DAYS[interval]`일. **네트워크 호출이 끝난 뒤** `upsert_bars`(자체 트랜잭션).
    - 1d 응답이 비면 `record_fetch_result(empty=True)`, 아니면 False. inactive 되면 `inactivated`에 추가.
    - 종목 하나에서 예외 → `errors[symbol] = str(e)`, 다음 종목 진행.
    - `symbols_processed` = 예외 없이 끝난 종목 수.

- [ ] **Step 1: 실패 테스트** (FakePriceSource + 실제 임시 DB)
  - `test_update_uses_overlap_window`: 1d last_ts = D → fetch `start == D - 10일`; 5m은 3일.
  - `test_new_symbol_gets_full_history`: last_ts 없음 → 세 주기 모두 `start=None`.
  - `test_new_split_triggers_full_daily_refetch`: 기존 종목에 새 split → 1d `start=None`, 1h/5m은 overlap 그대로.
  - `test_one_symbol_failure_does_not_stop_run`: 3종목 중 1개 `fail` → `errors` 키 1개, 나머지 2개 bars 저장, `symbols_processed=2`.
  - `test_no_transaction_open_during_fetch`: FakePriceSource의 fetch 안에서 `conn.in_transaction`을 기록 → 전부 False.
  - `test_empty_daily_marks_inactive`: inactive_after=2로 빈 응답 2번 실행 → `inactivated == [sym]`.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: backfill and incremental update`

---

### Task 7: 읽기 API (분할 기준 맞춤)

**Files:**
- Create: `src/mktdata/reader.py`, `tests/test_reader.py`

**Interfaces:**
- Consumes: `connect_readonly` (Task 1), 스키마
- Produces:
  - `read_bars(conn, symbol: str, interval: str, start: int | None = None, end: int | None = None, adjust_splits: bool = True) -> pd.DataFrame` — 열 `BAR_COLUMNS`, `ts` 오름차순. 대시보드·노트북·백테스트가 쓰는 공식 입구.

분할 보정 규칙 (스펙 6.3 — 저장값은 안 고치고 읽을 때 맞춤):

```
for each bar, factor = product of split.value
    over splits s of this symbol where
        bar.ts < epoch(s.date 00:00 UTC)  AND  bar.fetched_at < s.recorded_at
price columns (open, high, low, close) /= factor ; volume *= factor (반올림 정수)
adj_close 는 건드리지 않음
```
(분할 뒤 다시 받은 행은 `fetched_at`이 `recorded_at`보다 늦어 이미 분할 반영 상태이므로 보정 대상이 아니다.)

- [ ] **Step 1: 실패 테스트**
  - `test_old_intraday_adjusted_for_later_split`: 5m 행 close=400 (fetched_at=T1), split 4.0 기록(recorded_at=T2>T1, 날짜는 행 이후) → `read_bars` close=100, volume×4. `adjust_splits=False` → 400.
  - `test_refetched_rows_not_double_adjusted`: 분할 뒤 fetched_at>recorded_at인 행 → 그대로.
  - `test_bars_after_split_date_untouched`.
  - `test_read_works_on_readonly_connection`.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: reader with split normalization`

---

### Task 8: 품질 검사

**Files:**
- Create: `src/mktdata/quality.py`, `tests/test_quality.py`

**Interfaces:**
- Consumes: `read_bars` (Task 7), `target_symbols` (Task 5)
- Produces:
  - `@dataclass class Issue: symbol: str; interval: str; kind: str; detail: str; ts: int | None`
  - kind 값: `'bad_ohlc'`, `'missing_day'`, `'missing_bars'`, `'stale'`, `'interval_mismatch'`
  - `run_checks(conn, run_id: int, today: date, calendar=None, recent_sessions: int = 5) -> list[Issue]` — `calendar` 기본값 `exchange_calendars.get_calendar("XNYS")`. 결과를 `quality_issues`에 한 트랜잭션으로 저장하고 반환. `today` 이전의 마지막 완료 세션까지만 본다.
  - 규칙 (설계자 결정 값):
    - `bad_ohlc`: 모든 주기, 최근 `recent_sessions` 세션 범위의 행 중 `high < max(open, close)` 또는 `low > min(open, close)` 또는 가격 ≤ 0 또는 volume < 0.
    - `missing_day`: 1d, 그 종목 첫 일봉 이후 모든 XNYS 세션 중 행 없는 날.
    - `missing_bars`: 최근 `recent_sessions` 세션, 기대 개수 = 정규장 길이(분)/5 (전일장 78, 13시 조기폐장 42), 1h = ceil(분/60) (전일장 7, 조기폐장 4). 그보다 적으면 이슈.
    - `stale`: active 종목 중 마지막 완료 세션의 1d 행 없음.
    - `interval_mismatch`: 최근 세션, `read_bars`(분할 보정)로 5m의 max high / min low가 1d high/low와 상대 0.5% 넘게 다르거나 5m volume 합이 1d volume과 15% 넘게 다름. 1h도 같은 규칙.
  - 해당 주기 데이터가 아예 없는 종목/세션 범위(예: 60일 이전 5m)는 `missing_bars`로 보지 않는다 — 그 종목의 첫 5m 세션 이후만 검사.

- [ ] **Step 1: 실패 테스트** (임시 DB에 손으로 만든 bars, 고정 `today`)
  - `test_bad_ohlc_flagged`: high < close 행 1개 → `bad_ohlc` 1건.
  - `test_missing_day_uses_exchange_calendar`: 2026-11-26(추수감사절 휴장)은 이슈 아님, 빠진 평일 하나는 이슈.
  - `test_early_close_expects_42_five_minute_bars`: 2026-11-27(조기폐장) 42개 → 이슈 없음, 41개 → 이슈.
  - `test_stale_symbol`.
  - `test_interval_mismatch_after_split_adjustment`: 분할 전 받은 5m과 분할 후 받은 1d → 보정 후 일치, 이슈 없음.
  - `test_issues_persisted_with_run_id`.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** 실행 → PASS
- [ ] **Step 5:** Commit `feat: data quality checks`

---

### Task 9: CLI + JSON 요약

**Files:**
- Create: `src/mktdata/cli.py`, `src/mktdata/__main__.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: 앞 Task 전부
- Produces:
  - `main(argv: list[str] | None = None, *, source: PriceSource | None = None, holdings: HoldingsSource | None = None, now: Callable[[], int] = time.time) -> int` — 테스트에서 가짜 주입.
  - 명령: `universe refresh`, `backfill [--symbols A,B]`, `update [--symbols A,B]`, `validate`, `daily`(= update 후 validate, 요약 하나로 합침).
  - 공통 옵션: `--db` (기본 `data/market.db`, 환경변수 `MKTDATA_DB` 우선), `--config` (기본 `config/universe.toml`). 락 파일 = DB 경로 + `.lock`.
  - 모든 명령: `single_instance` → `start_run` → 작업 → `finish_run` → stdout에 JSON **한 줄**. 로그는 stderr.
  - JSON 키 (텔레그램 메시지가 이 키를 씀, 고정):
    `command, status, run_id, started_at, finished_at, duration_s, symbols_processed, rows_inserted, rows_revised, quality_issues, issues_by_kind, errors, inactivated, new_symbols, failure_streak_days, warning`
    - `warning` = `failure_streak_days >= 3` (5m 60일 한계 경고).
    - 시각은 ISO8601 UTC 문자열.
  - 종료 코드: 0 = ok (종목별 errors가 있어도 일부 성공이면 ok, 전 종목 실패면 error), 1 = error, 3 = skipped_locked (runs에도 기록).
  - `update`/`backfill`은 시작 시 `apply_aliases`.

- [ ] **Step 1: 실패 테스트**
  - `test_daily_prints_single_json_line`: 가짜 출처로 `daily` → stdout 한 줄, `json.loads` 성공, 위 키 전부 존재, 종료 0.
  - `test_locked_returns_3_and_records_skip`: 락을 미리 잡고 실행 → 3, JSON `status == "skipped_locked"`.
  - `test_crash_records_error_and_releases_lock`: `mktdata.cli.collect`를 monkeypatch로 `RuntimeError` 던지게 → 종료 1, runs 행 `error`(error 컬럼에 메시지), JSON 출력됨, 바로 다시 실행하면 락 잡힘(종료 0).
  - `test_all_symbols_failed_is_error`: 가짜 출처가 모든 종목 `fail` → 종료 1, `status == "error"`.
  - `test_failure_streak_in_summary`: 이전 3일 error 기록 후 실패 실행 → `failure_streak_days == 4`, `warning is True`.
  - `test_db_env_var_respected`.
- [ ] **Step 2:** 실행 → FAIL
- [ ] **Step 3:** 구현
- [ ] **Step 4:** `uv run pytest -v` 전체 → PASS
- [ ] **Step 5:** 수동 확인 (네트워크): `uv run mktdata universe refresh && uv run mktdata backfill --symbols SPY,TQQQ && uv run mktdata validate` → 각 JSON `status: "ok"`, `sqlite3 data/market.db "select interval, count(*) from bars group by 1"` 세 주기 모두 > 0.
- [ ] **Step 6:** Commit `feat: CLI with JSON summaries`

---

### Task 10: n8n 워크플로 + 운영 문서

**Files:**
- Create: `n8n/daily-update.json`, `n8n/weekly-universe.json`, `docs/operations.md`

**Interfaces:**
- Consumes: CLI JSON 키 (Task 9)

결정 사항:
- n8n은 Mac에 **네이티브 설치**(`npm install -g n8n`)를 기준으로 한다. Docker 안의 n8n은 Mac의 `uv`/프로젝트를 직접 실행 못 하므로. n8n 2.x에서는 Execute Command 노드가 기본 비활성 → `NODES_EXCLUDE="[]"` 설정 안내.
- 워크플로: Schedule Trigger → Execute Command (`cd <repo> && uv run mktdata daily`) → Code 노드(stdout JSON 파싱, 실패 시 stderr 끝 20줄 사용) → Telegram 노드(sendMessage).
- 스케줄: daily = 화~토 07:10 Asia/Seoul (미국 월~금 장 마감 후, 서머타임 양쪽 모두 마감 이후). weekly = 일 09:10 Asia/Seoul `universe refresh`.
- 메시지 문구 (Code 노드):
  ```
  [mktdata] {command} {✅ ok | ❌ error | ⏭ skipped}
  종목 {symbols_processed} · 새 행 {rows_inserted} · 수정 {rows_revised}
  품질 이슈 {quality_issues} ({issues_by_kind})
  오류 종목 {errors 키 목록 또는 -}
  소요 {duration_s}s
  ⚠️ 연속 실패 {failure_streak_days}일 — 5분봉 60일 한계 주의   ← warning일 때만
  ```
- 텔레그램 봇 토큰/채팅 ID는 n8n Credentials에만. 저장소의 JSON에는 자리표시자.

- [ ] **Step 1:** 두 워크플로 JSON 작성 (n8n에서 Import 가능한 형식, credential은 이름 참조만).
- [ ] **Step 2:** `docs/operations.md` — 설치(uv, `uv sync`), 첫 백필 순서(`universe refresh` → `backfill`), n8n 설치/워크플로 Import/텔레그램 credential, 잠자기 방지(`sudo pmset -a sleep 0` 또는 시스템 설정 경로, 정전 후 자동 시작), 백업(`sqlite3 data/market.db ".backup data/backup.db"` — WAL 중 단순 cp 금지 이유), 대시보드 코드는 `connect_readonly`/`read_bars`만 쓸 것.
- [ ] **Step 3:** 검증: `python -c "import json,sys; [json.load(open(p)) for p in sys.argv[1:]]" n8n/*.json` 성공. 워크플로 JSON에 토큰 문자열 없음(`grep -i token n8n/*.json`이 자리표시자만).
- [ ] **Step 4:** Commit `docs: n8n workflows and operations guide`
