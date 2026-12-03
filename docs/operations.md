# mktdata 운영 가이드

## 1. 설치 / 첫 실행

Mac mini에서 저장소 루트(예: `/Users/YOUR_USER/mktdata`)에서 순서대로 실행한다.

```bash
uv sync                          # 의존성 설치
uv run mktdata universe refresh  # 유니버스 구성
uv run mktdata backfill          # 과거 데이터 적재 (약 200종목 — 1시간 30분 안팎 걸림)
uv run mktdata validate          # 데이터 품질 점검
```

옵션: `--db`(기본 `data/market.db`, 환경변수 `MKTDATA_DB`가 우선), `--config`(기본 `config/universe.toml`).

CLI는 stdout에 JSON 요약 한 줄만 출력하고 로그는 stderr로 보낸다.
종료 코드: `0` ok / `1` error / `3` skipped_locked(다른 실행이 락 보유).
요약 키: `command, status, run_id, started_at, finished_at, duration_s, symbols_processed, rows_inserted, rows_revised, quality_issues, issues_by_kind, errors, inactivated, new_symbols, failure_streak_days, warning`.

### status 규칙
- 호출 간격 (차단 방지, 일부러 느리게): Yahoo 요청마다 3~5초 쉬고, 100번마다 2분 더 쉰다. "Too Many Requests"를 받으면 5분 → 10분 → 20분 기다렸다 다시 시도한다. 그래도 막히면 그 실행의 남은 요청은 바로 포기하고(종목마다 또 기다리지 않음) 다음 날 이어서 받는다. 이 경우 실패 종목이 절반을 넘으므로 텔레그램에 `error`로 뜬다. 매일 실행도 약 1시간~1시간 30분 걸린다. 값은 `src/mktdata/source.py`의 `REQUEST_DELAY_S`, `REQUEST_JITTER_S`, `REST_EVERY_N`, `REST_S`, `RATE_LIMIT_BACKOFF_S`.
- `backfill`/`update`/`daily`: 요청 종목 중 하나도 성공하지 못했거나 **실패 종목이 50% 초과**(`errors` 수 / 요청 종목 수 > 0.5)이면 `error`(종료 코드 1). 그 이하의 부분 실패는 `ok`이며 `errors`에 종목별로 기록된다.
- `universe refresh`: NDX 조회가 실패했거나 섹터 ETF 소스가 **모두** 실패하면 `error`. 일부 섹터만 실패하면 `ok`이고 `errors`에 나열된다. 빈 결과(0건)는 실패로 처리되며 같은 날짜 스냅샷을 덮어쓰지 않는다.

### 데이터 품질 점검 범위
- 점검 대상은 **실행일(UTC) 이전**에 마감된 세션뿐이다. 07:10 KST(= 직전 UTC 22:10) 실행에서는 방금 마감된 세션이 제외된다. 해당 세션은 다음 실행에서 점검된다.
- `daily`의 `missing_day` 점검은 **최근 30개 세션**만 본다. 전체 이력 감사는 `uv run mktdata validate`(전체 이력)를 직접 실행한다.
- 거래량 불일치(`interval_mismatch`)는 분/시간봉 합계 ÷ 일봉 거래량 비율이 0.5 미만 또는 1.10 초과일 때만 표시한다(분봉은 시초/종가 단일가 거래가 빠져 합계가 낮은 것이 정상). 고가/저가는 0.5% 허용 오차.

> 주의: 설정/DB 경로 오류 같은 초기화 실패는 `run_id`가 `null`이고 실행이 기록되지 않는다.
> 따라서 `failure_streak_days`에 반영되지 않는다(연속 실패 경고가 안 뜰 수 있음). 이 경우 텔레그램 메시지의 오류 내용을 직접 확인할 것.

## 2. n8n 워크플로

이미 Mac mini에 n8n이 로컬(네이티브)로 설치되어 있다고 가정한다. n8n이 호스트의 `uv`와 저장소를 직접 실행할 수 있어야 한다.

> n8n을 Docker로 실행 중이라면 Execute Command 노드는 호스트의 `uv`/저장소에 접근할 수 없다.
> n8n을 네이티브로 실행하거나, 호스트 쪽 스케줄러(launchd/cron)로 CLI를 실행하고 결과 JSON을 webhook 등으로 n8n에 전달하는 방식을 써야 한다.

### Execute Command 활성화 (n8n 2.x)
n8n 2.x에서는 Execute Command 노드가 기본 비활성이다. n8n 실행 환경에 다음을 설정하고 재시작한다.

```bash
export NODES_EXCLUDE="[]"
```

### Import
1. n8n에서 Workflows → Import from File로 `n8n/daily-update.json`, `n8n/weekly-universe.json`을 가져온다.
2. 두 워크플로의 Execute Command 노드에서 `/Users/YOUR_USER/mktdata`를 실제 저장소 경로로 **수정**한다. 명령은 `PATH`에 `$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin`을 앞에 붙이므로, 터미널에서 `which uv`를 실행해 `uv` 위치가 그 안에 없으면 `export PATH=...` 부분을 수정한다.
3. Telegram 노드: Credentials에 Telegram API 자격증명(BotFather 토큰)을 만들어 연결하고(JSON에는 이름 `Telegram account`만 있음), `YOUR_CHAT_ID`를 본인 채팅 ID로 바꾼다. 토큰/채팅 ID는 저장소에 커밋하지 않는다.
4. 워크플로를 Active로 전환한다.

### 스케줄 (Asia/Seoul)
| 워크플로 | 명령 | 시각 |
|---|---|---|
| daily-update | `uv run mktdata daily` | 화~토 07:10 (미국 월~금 마감 후, 서머타임 무관) |
| weekly-universe | `uv run mktdata universe refresh` | 일 09:10 |

명령은 `...; echo "EXIT=$?" >&2; true` 형태로 항상 종료 코드 0을 반환하고 실제 종료 코드는 stderr의 `EXIT=` 줄로 남긴다(비0 종료 시 stdout의 JSON이 유실되지 않게 하기 위함). 노드는 "continue on error"도 설정되어 있어 항상 텔레그램 메시지가 전송된다. JSON 요약이 없으면 종료 코드와 stderr 마지막 20줄이 전달된다. 텔레그램 노드는 HTML parse mode(특수문자 이스케이프)와 `appendAttribution: false`를 사용한다.

## 3. 잠자기 방지 / 정전 복구

```bash
sudo pmset -a sleep 0            # 잠자기 끔 (디스플레이 끄기는 무관)
```
시스템 설정 → 에너지(Energy)에서 "디스플레이가 꺼져 있을 때 자동 잠자기 방지"와 "정전 후 자동으로 시작"을 켠다. n8n은 로그인 시 자동 시작(launchd 등)되도록 설정한다.

## 4. 백업

```bash
sqlite3 data/market.db ".backup data/backup.db"
```
DB는 WAL 모드이므로 `cp`로 `.db` 파일만 복사하면 `-wal`에 남은 최신 변경이 빠지거나 불일치한 사본이 될 수 있다. 반드시 `.backup`을 사용한다.

## 5. 대시보드/분석 코드

읽기 전용으로만 접근한다: `mktdata.db.connect_readonly`와 `mktdata.reader.read_bars`만 사용. 쓰기 연결(`connect_writer`)은 수집기 전용이다.
