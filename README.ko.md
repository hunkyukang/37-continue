# 37_continue

[English](README.md) · **한국어**

[![Tests](https://github.com/hunkyukang/37-continue/actions/workflows/test.yml/badge.svg)](https://github.com/hunkyukang/37-continue/actions/workflows/test.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![MIT](https://img.shields.io/badge/license-MIT-green)


**엔진이 멈춰도 인수인계는 남는다.** Codex·Claude Code·Antigravity CLI 세션의 로컬 체크포인트 보험 — 토큰이 다 되거나 컨텍스트가 차거나 세션이 끊겨도, 다른 AI나 사람이 마지막으로 성공한 체크포인트부터 이어받는다.

goal mode나 랄프루프가 일을 끝까지 몰고 가는 엔진이라면, 37_continue는 엔진이 멈춰도 인수인계가 남는 보험이다. 완료 판정이나 자율 실행은 하지 않는다 — 그건 goal mode·랄프루프와 조합해서 쓰는 몫이다.

- **모델 호출 없이 저장** — 네트워크가 없어도 로컬 디스크에 체크포인트가 남는다
- **원문 자동 업로드 금지** — 외부 요약은 명시적으로 승인한 export만 보낸다
- **날짜로 삭제하지 않음** — 몇 달 쉬었다 열어도 복구 지점이 살아 있고, 프로젝트별 최신 20개를 기본으로 유지한다(보호 대상은 초과할 수 있다)

```text
Codex 토큰 소진 / 컨텍스트 가득 / 세션 종료
        -> 로컬 체크포인트 (모델 호출 0, 소유자 전용 파일)
        -> Claude Code, Antigravity CLI, 새 Codex 세션 또는 사람이 이어받음
```

![터미널 데모: 체크포인트 저장과 이어받기](demo.gif)

## 빠른 시작

요구사항: Python 3.10 이상. 훅을 한 번 설치한다(기존 설정은 백업 후 병합하며 교체하지 않는다).

```sh
python install_hooks.py
```

세 클라이언트 모두 `Stop` 훅이 로컬 체크포인트를 저장한다. 다음 세션이 시작되면 `SessionStart` 훅이 해당 프로젝트의 최신 체크포인트에 있는 인수인계 문서 경로를 알려 준다.

- **Codex와 Claude Code**는 `PreCompact`에서도 체크포인트를 저장한다. 컨텍스트 사용률이 80% 또는 토큰 사용률이 90%에 이르면 에이전트에게 `SESSION.md` 정리를 한 번 요청한다. 사용자가 내용을 확인하고 직접 `/clear`를 실행한다. Codex에서는 먼저 `/hooks`에서 훅을 검토하고 신뢰 승인을 해야 한다.
- **Antigravity CLI**는 `~/.gemini/config/hooks.json`의 `37-continue` 그룹을 사용한다. [지원하는 훅](https://antigravity.google/docs/hooks/) 중에는 `PreCompact`에 해당하는 이벤트와 `StopFailure`가 없다. 훅 입력에는 사용량 정보가 없어 상태 줄에서 컨텍스트와 할당량(quota) 사용률을 읽는다. 컨텍스트 사용률이 80% 또는 할당량 사용률이 90%에 이르면 `Stop` 훅이 에이전트에게 `SESSION.md` 정리를 한 번 요청한다.

```sh
# 체크포인트 저장
python recovery.py --project <프로젝트 경로> --transcript <세션 전사문 경로>

# 발견된 세션 프로젝트 목록
python recovery.py --list

# 읽기 전용 상태 조회 (전체 사용량과 프로젝트별 체크포인트)
python continuity.py status
python continuity.py status --project <프로젝트 경로> --state <상태 경로>

# 세션 저장 / 최신 인수인계 조회
python continuity.py save --project <프로젝트 경로> --transcript <전사문 경로>
python continuity.py latest --project <프로젝트 경로>
```

훅 설치는 `install_hooks.py`가 담당한다. 기존 훅 설정을 덮어쓰지 않고 병합하며, 변경 전 백업을 남긴다. 신규 훅은 다음 새 세션부터 적용된다.

## 지원 범위와 한계

| 환경 | 지원 |
| --- | --- |
| Linux | 지원, 실제 Codex 클라이언트로 전 과정 검증(2026-12-15) |
| Windows | 지원: 실제 Windows에서 전체 테스트(209개 중 16개 스킵), 격리 프로필에 훅 신규 설치(2회 실행·멱등), Antigravity Stop 훅 체크포인트 저장을 검증(2026-12-28, 전체 테스트는 2026-12-29 재검증). 실제 Windows에서 Codex 클라이언트 훅 실행 검증 완료(2026-12-29): trust 승인 후 Stop 훅이 체크포인트를 만들고 토큰 사용량을 기록함. 예약 작업 설치는 **아직 미검증** |
| macOS | 지원: GitHub Actions macOS 러너 CI에서 전체 테스트 통과(2026-12-29). 실제 클라이언트 훅 실행은 **아직 미검증** |

의도적으로 하지 않는 것: 자동 resume, 세션 강제 종료·재시작, 절전 방지, 원문 로그 자동 업로드. GLM/z.ai 등 Anthropic 이외 서버로 연결한 Claude Code는 사용량 감지 대상에서 제외한다.

## goal mode·랄프루프와의 역할 분담

|  | goal mode·랄프루프 | 37_continue |
| --- | --- | --- |
| 역할 | 일을 끝까지 몰고 가는 엔진 | 엔진이 멈출 때의 인수인계 보험 |
| 준비물 | 완료 조건이나 작업 목록(PRD) | 훅 한 번 설치, 대화형 작업 그대로 |
| 토큰·컨텍스트 소진 시 | 그 도구 안에서 루프가 멈춤 | 직전 체크포인트가 이미 로컬에 있음 |
| 다음 주체 | 같은 도구의 다음 반복 | Codex, Claude Code, Antigravity CLI 또는 사람 |
| 체크포인트 모델 호출 | 도구마다 다름 | **0회**, 오프라인 저장 |
| 데이터 반출 | 도구마다 다름 | **자동 반출 없음**, 명시적 export 승인만 |
| 휴면 프로젝트 | 도구 상태와 함께 낡을 수 있음 | 날짜로 삭제하지 않음 |

함께 쓰는 조합이다: goal mode·랄프루프가 몰고, 37_continue가 떨어뜨린 것을 받는다.


## 사용량 감지와 인수인계

세 도구 모두 `Stop` 훅이 체크포인트를 저장한 뒤 두 가지 기준을 확인한다.

| 경우 | 인수인계 조건 | 환경 변수 | 기본값 |
| --- | --- | --- | --- |
| 1. 컨텍스트 | 컨텍스트 창 사용률이 기준 이상 | `CONTINUE_CONTEXT_THRESHOLD_PERCENT` | 80% |
| 2. 토큰 또는 할당량 사용률 | Codex와 Claude Code의 기간별 토큰 사용률 또는 Antigravity CLI에서 `remaining_fraction`을 보고하는 활성 할당량 버킷별 사용률 중 최댓값이 기준 이상 | `CONTINUE_QUOTA_THRESHOLD_PERCENT` | 90% |

환경 변수에는 0보다 크고 100 이하인 숫자를 넣는다. 잘못된 값은 해당 기준만 비활성화한다. 두 조건을 동시에 충족하면 토큰 또는 할당량 사용률을 우선한다.

사용률이 기준에 도달할 때마다 에이전트에게 프로젝트의 `SESSION.md`를 정해진 제목으로 정리하고 작업을 멈추라고 한 번 지시한다: 목표, 현재 상태, 완료와 증거, 실패한 시도, 결정과 이유, 버린 대안과 이유, 전제와 제약, 수용 기준, 미해결 사항, 다음 단계. 완료한 것에는 증거(실행한 테스트, 커밋)를 붙여 이미 된 일을 다시 하거나 다시 검증하지 않게 하고, 실패한 시도에는 오류 문구를 남겨 같은 막다른 길을 다시 밟지 않게 한다. 결정만 적지 않고 왜 그 결정을 했는지와 왜 다른 안을 버렸는지까지 적어야 다음 세션이 이미 정한 것을 다시 따지지 않는다. 기록이 바뀌었는데 빠진 제목이 있으면 clear-ready로 선언하지 않고 한 번 더 채우라고 알린다. 다음 세션이 시작될 때는 기록된 결정과 버린 대안을 확정된 것으로 취급하라고 지시하며, 사용자가 방향을 바꾸거나 기록된 이유와 어긋나는 새 증거가 나올 때만 다시 논의한다. 두 사용률을 모두 확인할 수 있고 활성화된 각 기준보다 사용률이 10%포인트 넘게 낮아지면, 같은 세션에서도 다음에 기준에 도달할 때 다시 지시할 수 있다. Codex와 Claude Code에서는 이후 `Stop` 훅이 파일 내용의 변화를 감지하면 `clear-ready` 알림을 한 번 보낸다. **기록을 확인한 뒤 사용자가 직접 `/clear`를 실행한다.** 도구가 자동으로 세션을 초기화하거나 클라이언트를 재시작하거나 프로세스를 종료하지 않는다.

- **Antigravity CLI**는 `~/.gemini/antigravity-cli/settings.json`의 `statusLine`에서 `statusline.py --provider antigravity`를 실행한다. 설치 프로그램은 `stack_with_default`를 `true`로 설정한다. 기존에 다른 사용자 지정 상태 줄이 있으면 그대로 보존하므로, 감지를 활성화하려면 설치 경고에 표시된 JSON 객체를 `statusLine` 값으로 직접 설정한다. 같은 세션과 프로젝트에서 최근 30분 안에 기록한 사용량만 확인한다. 할당량 감지 시 `remaining_amount`만 보고하는 버킷은 제외한다. 인수인계가 필요하면 훅이 정리 요청과 함께 `continue`를 한 번 반환하고, `continuationActive`가 참이면 `stop`을 반환한다.
- **Claude Code** 사용량 감지에는 `statusline.py`가 필요하다. 설치 프로그램은 `~/.claude/settings.json`에 `statusLine`이 없으면 추가하고 이 도구의 기존 명령이면 경로를 갱신한다. 이전 설치 경로를 가리키는 명령을 포함해 다른 상태 줄은 보존한다. 직접 전환하려면 설치 경고에 표시된 정확한 명령이 담긴 JSON 객체를 `statusLine` 값으로 설정한다. GLM 모델이나 z.ai 등 Anthropic 이외의 서버로 연결한 Claude Code는 감지 대상에서 제외한다.
- **Codex**는 전사문 끝부분의 비공식 `token_count` 형식을 읽는다. 해석할 수 없는 사용량은 미상(`unknown`)으로 처리하며 해당 값으로 인수인계를 시작하지 않는다.
- `python continuity.py status`로 최근 사용률, 적용 중인 기준, 인수인계 단계와 사유를 확인한다.

## 원칙

- 로컬 체크포인트는 모델 호출 없이 성공해야 한다. 네트워크가 없어도 저장된다.
- 실제 확인한 파일 상태와 AI가 추정한 의도를 구분해 기록한다.
- 기록은 프로젝트별로 저장한다. Antigravity CLI 대화 기록에 프로젝트 메타데이터가 없으면 훅의 `cwd`(없으면 `workspacePaths`의 첫 번째 경로)를 프로젝트로 사용한다. 이때 파일 경로는 `.gemini/antigravity-cli/brain/<conversationId>/.system_generated/logs/transcript.jsonl`로 끝나야 하며 대화 ID는 훅의 값과 일치해야 한다. 이 검사만으로는 실제 프로젝트를 확인할 수 없다. 프로젝트나 세션 메타데이터가 훅 정보와 다르면 대화 기록의 끝부분을 복사하지 않는다.
- 요약 모델이 실패하거나 빈 출력을 내면 마지막 정상 인수인계를 보존한다.
- 자동 resume, 다른 AI 프로세스 종료, 절전 방지 기능은 없다. 기존 실행 중 세션은 재시작하지 않는다.
- 원문 로그는 자동 업로드하지 않는다. 외부 요약은 사용자가 명시적으로 승인한 export 파일만 보낸다.

## 구성

| 파일 | 역할 |
| --- | --- |
| `recovery.py` | 체크포인트 저장·목록·선택, 선택적 GLM 요약 연동 |
| `continuity.py` | 세션 등록·저장·최신 인수인계 조회, 훅 진입점, export 승인·요약 |
| `usage.py` | 사용량 분석, 임계값 확인, 인수인계 단계 관리 |
| `statusline.py` | Claude Code와 Antigravity CLI 상태 줄에 사용량을 표시하고 로컬에 저장 |
| `install_hooks.py` | 기존 핸들러를 교체하지 않고 훅을 병합 설치 (백업 포함) |
| `summary_bridge.py` | 요약 헬퍼의 API 형식 변환 브리지 |
| `test_recovery.py`, `test_continuity.py`, `test_usage.py` | 회귀 테스트 |

<details>
<summary>체크포인트 보관 정책, 개인정보와 보안 세부</summary>

## 체크포인트 보관 정책

- 날짜나 경과 시간으로 삭제하지 않는다. 해당 프로젝트에 새 체크포인트를 저장할 때만 정리한다. 조회하거나 다른 프로젝트를 저장해도 휴면 프로젝트의 최신 체크포인트는 계속 남는다.
- 프로젝트별로 최신 20개를 유지한다. 환경 변수 `CONTINUE_KEEP_CHECKPOINTS`에 양의 정수를 지정하면 개수를 바꿀 수 있다. 0, 음수, 정수가 아닌 값을 지정하면 정리를 중단한다.
- 새 체크포인트, 프로젝트 상태 폴더의 `latest.json` 대상, 보관 중인 전사문 끝부분의 원본은 항상 보호한다. 직전 체크포인트와 끝부분이 같으면 다시 복사하지 않고 `metadata.json`의 `transcript_tail_dedup_from`에 원본 폴더를 기록한다.
- `state/pending` 작업의 결과가 `draft_created`, `draft_reused_same_export`, `already_attempted`, `legacy_success_unverifiable` 중 하나이면 같은 바인딩의 다음 체크포인트가 작업 파일을 덮어쓸 때까지 해당 파일을 감사 기록으로 보관한다. 그동안 워커는 이 작업을 건너뛰며 작업 자체는 체크포인트를 보호하지 않는다. 결과가 없거나 알 수 없는 경우와 `export_reapproval_required` 등 그 밖의 결과는 체크포인트를 보호하고 재시도한다.
- 바인딩은 같은 이름의 작업이 없거나, 작업이 같은 체크포인트를 가리키거나, 바인딩의 체크포인트가 작업의 체크포인트보다 최신이면 해당 체크포인트를 보호한다. 두 대상이 다르면 각 `metadata.json`의 `created_ns`를 비교하며, 어느 한쪽이라도 값이 없거나 유효하지 않으면 이번 정리를 건너뛴다. `summary-results` 기록은 초안의 상위 폴더만 보호하며 원본 체크포인트는 따로 보호하지 않는다. 보호 대상 때문에 보관 개수를 초과할 수 있다. 보호 상태를 읽거나 검증할 수 없거나 요약 잠금을 얻을 수 없으면 이번 정리를 건너뛰고 `metadata.json`과 `latest.json`에 경고를 기록한다.
- 세션 등록 시 같은 프로젝트의 다른 바인딩 중 전사문이 사라지고 작업이 없거나 종료된 것만 정리한다. 잠금이 사용 중이면 건너뛴다. 포인터를 게시하면 `.continue`에서 같은 프로젝트의 유효한 이전 세션 포인터만 정리하고 형식이 잘못된 파일과 현재 세션 파일, `latest.json`을 남긴다.
- 워커 시작 시 `state/worker-starts`의 숫자 파일명 기준 최신 JSON 20개를 남긴다. 손상된 큐를 백업하면 `state/queue-corruption`에 방금 보존한 파일과 수정 시각 기준 최신 백업을 합쳐 최대 20개를 남긴다. 이 정리는 가능한 범위에서만 수행하며 날짜나 경과 시간에 따른 삭제는 없다.
- 훅 설치가 성공하면 `state/config-backups` 바로 아래에서 설치 프로그램의 이름 형식에 맞는 백업 폴더만 이름순으로 최신 20개까지 남긴다. 오래됐다는 이유만으로 삭제하지 않는다.
- 잠금 파일, 내보내기 승인 정책, 요약 결과 표시 파일과 요약 초안은 작은 기록으로 계속 보관한다. `status`로 각 개수와 전체 사용량을 확인할 수 있다. `--project`를 지정하면 해당 프로젝트의 체크포인트 개수, 용량, 최신 경로도 표시한다. `--state`로 조회할 상태 디렉터리를 지정할 수 있다.
- 전사문 수집이 불완전해도 워커는 수정 시각(나노초)이나 파일 크기가 바뀔 때까지 다시 저장하지 않는다. 즉시 재시도하려면 `continuity.py save`를 실행한다.
- 프로젝트별 `pruning.log`는 64 KiB를 넘기기 전에 새로 시작한다. `git-status.txt`는 잘림 표시를 포함해 최대 256 KiB다.

## 개인정보와 보안

- 체크포인트와 인수인계 파일에는 프로젝트 절대 경로와 전사문 일부가 들어갈 수 있다. 로컬 상태 디렉터리에만 저장되며, 이 저장소로 올라가지 않는다.
- 원자적으로 저장하는 파일은 지원되는 OS에서 생성 시점부터 권한을 `0600`으로 제한하고, 상태 디렉터리는 POSIX에서 `0700`으로 만든다. Git 상태 조회는 저장소 설정의 `core.fsmonitor` 같은 외부 명령을 실행하지 않도록 비활성화한 채 실행한다. 일회성 `--glm-input` 파일도 심링크를 거부하고 검토한 파일 그대로인지 확인한 뒤 전송한다. 체크포인트, 바인딩, 잠금 파일 경로의 심볼릭 링크를 거부하며, 프로젝트의 `SESSION.md`가 링크이면 복사하지 않고 경고를 기록한다. 상태 디렉터리는 다른 사용자가 변경할 수 없는 곳에 둔다.
- 외부 요약은 기본적으로 꺼져 있다. 일회성 `recovery.py --glm --glm-input`에는 직접 검토한 파일을 지정한다. 자동 요약의 `approve-export`는 기본적으로 문자열 필드 `goal`, `current_state`, `next_steps`만 허용하고 검토한 JSON의 SHA-256을 저장한다. 내용 변경 시 또는 이전 버전에서 승인한 경우 다시 승인해야 한다.
- Python 함수 `approve_export`도 기본적으로 승인한 내용을 고정한다(`allow_future_edits=False`). 이후 편집본도 전송하려면 CLI에서 `--allow-future-edits`를 사용하거나 Python에서 `allow_future_edits=True`를 지정한다. 경로, 상위 디렉터리 식별자, OS가 제공하는 소유자 정보를 확인하고 링크를 거부한다. 같은 소유자의 일반 파일 교체도 편집으로 인정하므로 신뢰하는 사람만 쓸 수 있는 위치를 사용한다. 변경본 전송 전 표준 오류에 경고하고 요약 결과에 `export_changed`를 기록한다.
- 손상된 상태 파일은 원본 바이트를 보존한 채 복구를 시도한다.
- 버그 신고에 체크포인트 파일을 첨부할 때는 경로와 전사문 발췌가 포함될 수 있으니 먼저 확인하라.

</details>

## 검증 상태

- GitHub Actions CI는 Ubuntu와 Windows에서 Python 3.10 및 3.13, macOS에서 Python 3.13으로 테스트를 실행한다.
- `python3 -m unittest test_recovery test_continuity test_usage`: Linux에서 209개 실행, 204개 통과, 5개 스킵(Windows 전용 및 `pwsh` 필요 테스트). 임시 디렉터리는 Git 작업 트리 밖에 있어야 한다.
- 깨끗한 임시 홈에서 훅 설치 → SessionStart/Stop 훅 → 체크포인트 저장 → 새 세션 복구 안내까지 실제 흐름을 확인했다(2026-12-15).
- Linux에서 실제 Codex 클라이언트(codex-cli 0.177.3)가 훅을 실행하는 것을 확인했다(2026-12-15): Stop 훅이 체크포인트를 만들고, 다음 새 세션 SessionStart 훅이 이전 체크포인트 경로를 컨텍스트에 주입했다. 단, Codex 훅 신뢰 승인이 필요하다. 신뢰 승인 전에는 비대화형 `codex exec`에서 훅이 조용히 실행되지 않았다. 대화형 세션의 `/hooks`에서 검토·승인하라.
- 실제 Windows 프로필에 훅 신규 설치와 실제 Codex Stop 훅 체크포인트 생성을 2026-12-29에 검증했다. 관리자 셸(관리자 SSH, 관리자 권한 실행)에서 설치하면 상태 폴더 ACL에 사용자 계정이 없어 훅이 실패할 수 있는데, 설치기가 사용자 SID에 수정 권한을 부여하도록 고쳤고 훅 실패 시 상태 폴더 옆 `AgentContinuity-hook-errors.log`에 한 줄 남는다. 예약 작업 신규 설치는 깨끗한 Windows 환경에서 아직 검증되지 않았다.

## 라이선스

MIT. [LICENSE](LICENSE) 참고.
