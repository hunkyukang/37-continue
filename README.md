# 37_continue

[![Tests](https://github.com/hunkyukang/37-continue/actions/workflows/test.yml/badge.svg)](https://github.com/hunkyukang/37-continue/actions/workflows/test.yml)

로컬 우선 에이전트 세션 복구 도구. AI 코딩 세션(Codex, Claude Code 등)의 사용량이 소진되거나 세션이 끊겨도, 작업 위치와 상태를 로컬 체크포인트로 남겨 다른 AI나 사람이 이어받을 수 있게 한다.

## 원칙

- 로컬 체크포인트는 모델 호출 없이 성공해야 한다. 네트워크가 없어도 저장된다.
- 실제 확인한 파일 상태와 AI가 추정한 의도를 구분해 기록한다.
- 기록은 프로젝트별로 저장한다. 서로 다른 프로젝트의 인수인계를 섞지 않는다.
- 요약 모델이 실패하거나 빈 출력을 내면 마지막 정상 인수인계를 보존한다.
- 자동 resume, 다른 AI 프로세스 종료, 절전 방지 기능은 없다. 기존 실행 중 세션은 재시작하지 않는다.
- 원문 로그는 자동 업로드하지 않는다. 외부 요약은 사용자가 명시적으로 승인한 export 파일만 보낸다.

## 구성

| 파일 | 역할 |
| --- | --- |
| `recovery.py` | 체크포인트 저장·목록·선택, 선택적 GLM 요약 연동 |
| `continuity.py` | 세션 등록·저장·최신 인수인계 조회, 훅 진입점, export 승인·요약 |
| `usage.py` | 사용량 분석, 임계값 확인, 인수인계 단계 관리 |
| `statusline.py` | Claude Code 상태 줄에 사용량을 표시하고 로컬에 저장 |
| `install_hooks.py` | 기존 핸들러를 교체하지 않고 훅을 병합 설치 (백업 포함) |
| `summary_bridge.py` | 요약 헬퍼의 API 형식 변환 브리지 |
| `test_recovery.py`, `test_continuity.py`, `test_usage.py` | 회귀 테스트 |

## 빠른 시작

요구사항: Python 3.10 이상.

| 환경 | 지원 범위 |
| --- | --- |
| Linux | 지원. 체크포인트 저장·복구, 훅 설치·실행, 워커(`watch`), export 승인·요약 큐까지 동작한다. 기본 상태 경로는 `$XDG_STATE_HOME/AgentContinuity`(없으면 `~/.local/state/AgentContinuity`)이며, 기존 `~/AgentContinuity`가 있으면 그쪽을 계속 쓴다. 상태 디렉터리는 `0700`, 파일은 `0600`으로 만든다 |
| Windows | 부분 지원. 코어 경로는 동작하지만 깨끗한 환경에서 훅·예약 작업 신규 설치는 아직 검증되지 않았다 |
| macOS | 미검증. POSIX 경로를 타므로 동작할 가능성이 높지만 확인한 적 없다 |

PowerShell 전용 기능(예약 작업 쿼터 폴러 등)은 이 저장소에 포함되지 않는다.

```sh
# 체크포인트 저장
python recovery.py --project <프로젝트 경로> --transcript <세션 전사문 경로>

# 저장된 체크포인트 목록
python recovery.py --list

# 읽기 전용 상태 조회 (전체 사용량과 프로젝트별 체크포인트)
python continuity.py status
python continuity.py status --project <프로젝트 경로> --state <상태 경로>

# 세션 저장 / 최신 인수인계 조회
python continuity.py save --project <프로젝트 경로> --transcript <전사문 경로>
python continuity.py latest --project <프로젝트 경로>
```

훅 설치는 `install_hooks.py`가 담당한다. 기존 훅 설정을 덮어쓰지 않고 병합하며, 변경 전 백업을 남긴다. 신규 훅은 다음 새 세션부터 적용된다.

## 사용량 감지와 인수인계

`python install_hooks.py`로 훅을 설치하면 `Stop` 훅이 체크포인트를 저장한 뒤 두 가지 기준을 확인한다.

| 경우 | 인수인계 조건 | 환경 변수 | 기본값 |
| --- | --- | --- | --- |
| 1. 컨텍스트 | 컨텍스트 창 사용률이 기준 이상 | `CONTINUE_CONTEXT_THRESHOLD_PERCENT` | 80% |
| 2. 할당량 | 확인 가능한 기간별 할당량 중 가장 높은 사용률이 기준 이상 | `CONTINUE_QUOTA_THRESHOLD_PERCENT` | 90% |

환경 변수에는 0보다 크고 100 이하인 숫자를 넣는다. 잘못된 값은 해당 기준만 비활성화한다. 두 조건을 동시에 충족하면 할당량을 우선한다.

사용률이 기준에 도달할 때마다 에이전트에게 현재 상태, 결정 사항, 수용 기준, 미해결 사항과 다음 단계를 프로젝트의 `SESSION.md`에 기록하고 작업을 멈추라고 한 번 지시한다. 두 사용률을 모두 확인할 수 있고 활성화된 각 기준보다 사용률이 10%포인트 넘게 낮아지면, 같은 세션에서도 다음에 기준에 도달할 때 다시 지시할 수 있다. 이후 `Stop` 훅이 파일 내용의 변화를 감지하면 `clear-ready` 알림을 한 번 보낸다. **기록을 확인한 뒤 사용자가 직접 `/clear`를 실행한다.** 도구가 자동으로 세션을 초기화하거나 클라이언트를 재시작하거나 프로세스를 종료하지 않는다.

- **Claude Code** 사용량 감지에는 `statusline.py`가 필요하다. 설치 프로그램은 `~/.claude/settings.json`에 `statusLine`이 없으면 추가하고 이 도구의 기존 명령이면 경로를 갱신한다. 이전 설치 경로를 가리키는 명령을 포함해 다른 상태 줄은 보존한다. 직접 전환하려면 설치 경고에 표시된 정확한 명령이 담긴 JSON 객체를 `statusLine` 값으로 설정한다. GLM 모델이나 z.ai 등 Anthropic 이외의 서버로 연결한 Claude Code는 감지 대상에서 제외한다.
- **Codex**는 전사문 끝부분의 비공식 `token_count` 형식을 읽는다. 해석할 수 없는 사용량은 미상(`unknown`)으로 처리하며 해당 값으로 인수인계를 시작하지 않는다.
- `python continuity.py status`로 최근 사용률, 적용 중인 기준, 인수인계 단계와 사유를 확인한다.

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

## 검증 상태

- GitHub Actions CI는 Ubuntu와 Windows에서 Python 3.10 및 3.13으로 테스트를 실행한다.
- `python3 -m unittest test_recovery test_continuity test_usage`: Linux에서 186개 실행, 181개 통과, 5개 스킵(Windows 전용 및 `pwsh` 필요 테스트). 임시 디렉터리는 Git 작업 트리 밖에 있어야 한다.
- 깨끗한 임시 홈에서 훅 설치 → SessionStart/Stop 훅 → 체크포인트 저장 → 새 세션 복구 안내까지 실제 흐름을 확인했다(2026-12-15).
- Linux에서 실제 Codex 클라이언트(codex-cli 0.177.3)가 훅을 실행하는 것을 확인했다(2026-12-15): Stop 훅이 체크포인트를 만들고, 다음 새 세션 SessionStart 훅이 이전 체크포인트 경로를 컨텍스트에 주입했다. 단, Codex 훅 신뢰 승인이 필요하다. 신뢰 승인 전에는 비대화형 `codex exec`에서 훅이 조용히 실행되지 않았다. 대화형 세션의 `/hooks`에서 검토·승인하라.
- 훅·예약 작업 신규 설치 경로는 깨끗한 Windows 환경에서 아직 검증되지 않았다.

## 라이선스

MIT. [LICENSE](LICENSE) 참고.

---

# 37_continue (English)

A local-first agent session recovery tool. When an AI coding session (Codex, Claude Code, etc.) runs out of quota or dies, it leaves a local checkpoint of where the work stood so another AI — or a human — can pick it up.

## Principles

- Saving a local checkpoint must succeed without any model call or network.
- Verified file state is recorded separately from inferred intent.
- Records are stored per project; handoffs from different projects never mix.
- If the summary model fails or returns empty output, the last good handoff is preserved.
- No auto-resume, no killing other AI processes, no keeping the machine awake. Running sessions are never restarted.
- Raw logs are never auto-uploaded. External summarization only sends an export file the user explicitly approved.

## Layout

| File | Role |
| --- | --- |
| `recovery.py` | Checkpoint save/list/select, optional GLM summary |
| `continuity.py` | Session register/save/latest handoff, hook entry point, export approval |
| `usage.py` | Parses usage, checks thresholds and tracks handoff progress |
| `statusline.py` | Displays and records Claude Code usage locally |
| `install_hooks.py` | Merges hooks without replacing existing handlers (with backup) |
| `summary_bridge.py` | API format bridge for the summary helper |
| `test_recovery.py`, `test_continuity.py`, `test_usage.py` | Regression tests |

## Quick start

Requires Python 3.10+.

| Environment | Support |
| --- | --- |
| Linux | Supported: checkpoint save/recovery, hook install/execution, worker (`watch`), export approval and summary queue. Default state path is `$XDG_STATE_HOME/AgentContinuity` (fallback `~/.local/state/AgentContinuity`); an existing `~/AgentContinuity` keeps being used. State directories are created `0700`, files `0600` |
| Windows | Partial: core paths work, but fresh hook/scheduled-task installation on a clean machine is not yet verified |
| macOS | Unverified: follows the POSIX paths, but never tested |

PowerShell-only features (scheduled-task quota poller) are not included in this repository.

```sh
python recovery.py --project <project path> --transcript <transcript path>
python recovery.py --list
# Read-only inventory of state and project checkpoints
python continuity.py status
python continuity.py status --project <project path> --state <state path>
python continuity.py save --project <project path> --transcript <transcript path>
python continuity.py latest --project <project path>
```

## Usage detection and handoff

Run `python install_hooks.py` to merge hooks and back up existing settings before changes. After saving a checkpoint, the `Stop` hook checks two thresholds.

| Case | Trigger | Environment variable | Default |
| --- | --- | --- | --- |
| 1. Context | Context window usage reaches the threshold | `CONTINUE_CONTEXT_THRESHOLD_PERCENT` | 80% |
| 2. Quota | The highest usage across known quota windows reaches the threshold | `CONTINUE_QUOTA_THRESHOLD_PERCENT` | 90% |

Set either variable to a number greater than 0 and at most 100. An invalid value disables only that threshold. Quota takes priority if both thresholds are reached.

At each threshold crossing, the hook asks the agent once to record the current state, decisions, acceptance criteria, open issues and next steps in the project's `SESSION.md`, then stop. Once both readings are known and usage is more than 10 percentage points below each enabled threshold, a later crossing can trigger another instruction in the same session. When a later `Stop` detects a change in the file's contents, it sends one `clear-ready` notice. **Review the notes and run `/clear` manually.** The tool never clears a session, restarts a client or kills a process automatically.

- **Claude Code** usage detection requires `statusline.py`. The installer adds a missing `statusLine` in `~/.claude/settings.json` or updates the path for its own command. It preserves other status lines, including commands pointing to a previous installation path. To switch manually, set `statusLine` to the JSON object printed in the installer warning, which includes the exact command. Detection excludes Claude Code using GLM models or routed through z.ai or other non-Anthropic hosts.
- **Codex** reads `token_count` events near the end of the transcript. The format is unofficial. Readings that cannot be parsed remain unknown and cannot trigger a handoff.
- Run `python continuity.py status` to see the latest usage, active thresholds, handoff phase and reason.

## Checkpoint retention

- Checkpoints never expire by age or date. Pruning runs only after a new checkpoint is saved for that project. Reads and saves in other projects leave dormant buckets untouched, so their latest checkpoints survive indefinitely.
- Each project keeps its newest **20** checkpoints by default. Set `CONTINUE_KEEP_CHECKPOINTS` to a positive integer to change the count. Zero, negative and non-integer values disable pruning.
- The new checkpoint, the bucket’s `latest.json` target and any transcript tail holders needed by retained checkpoints are always protected. Protected checkpoints can raise the total above the limit.
- Jobs in `state/pending` with a terminal result (`draft_created`, `draft_reused_same_export`, `already_attempted` or `legacy_success_unverifiable`) remain as audit records until the next checkpoint for the same binding replaces the job file. In the meantime, the worker skips these jobs and they no longer protect their checkpoints. Missing, unknown and other results such as `export_reapproval_required` keep the checkpoint protected and eligible for retry.
- A binding protects its checkpoint when the corresponding job is absent or points to the same or an older checkpoint. For different targets, pruning compares `created_ns` in both `metadata.json` files and skips the run if either value is missing or invalid. A `summary-results` marker protects the folder containing its draft. Its source checkpoint reference is for audit only.
- Registration cleans up other bindings in the same project only when the transcript is missing and the job is absent or terminal. Busy bindings are skipped. Pointer publication removes only valid superseded session pointers for that project from `.continue`, keeping malformed records, the current session file and `latest.json`.
- On startup the worker keeps the newest 20 numeric JSON files in `state/worker-starts` by filename. After a queue backup, `state/queue-corruption` keeps up to 20 backups, including the just-preserved file and the newest others by modification time. Cleanup is best-effort. No files are deleted based on age or date.
- After a successful hook install, the installer keeps the newest 20 matching backup folders by name directly under `state/config-backups`. Backups never expire by age.
- Lock files, export policies, summary result markers and draft artifacts are intentionally retained as small records. `status` shows their counts and total state usage. Add `--project` for the project's checkpoint count, bytes and latest path. Use `--state` to inspect a specific state directory.
- When the transcript tail matches the previous latest checkpoint by SHA-256, `metadata.json` records the folder holding the original in `transcript_tail_dedup_from`. The new folder omits `transcript-tail.jsonl`.
- After an incomplete transcript capture, the worker now waits for the transcript’s modification time in nanoseconds or byte size to change before saving again. Run `continuity.py save` to force an immediate retry.
- Each bucket’s `pruning.log` records checkpoint IDs and counts and starts over before exceeding 64 KiB. Pruning skips that save if protection state is unreadable or invalid, or if any summary lock is unavailable. Pruning warnings appear in both `metadata.json` and `latest.json`. `git-status.txt` is capped at 256 KiB including a truncation marker when needed.

## Privacy and security

- Checkpoints may contain absolute project paths and transcript excerpts. They stay in the local state directory and are never committed here.
- Atomic writes use owner-only permissions (`0600`) from creation where supported, and state directories are created `0700` on POSIX. Git status checks run with repository-configured helpers such as `core.fsmonitor` disabled. The one-shot `--glm-input` file also rejects symlinks and is identity-checked before sending. Checkpoint, binding and lock paths reject symlinks. A linked project `SESSION.md` is skipped with a warning. Keep state private because path checks cannot prevent every concurrent directory swap.
- External summarization is off by default. For a one-time `recovery.py --glm --glm-input` request, review the input file yourself. For queued summaries, `continuity.py approve-export` pins the SHA-256 of the validated JSON by default. Only the three string fields `goal`, `current_state`, and `next_steps` are allowed. Review and approve again after changes or when upgrading from an older approval.
- The Python function `approve_export` also pins content by default (`allow_future_edits=False`). To include subsequent edits, use `--allow-future-edits` on the CLI or pass `allow_future_edits=True` in Python. Both modes reject links and check the path, parent directory identity and OS-reported owner. Editable approval accepts same-owner regular file replacements so editors can save atomically. Anyone able to make such edits could cause new text to be sent. Keep the export in a trusted directory. The worker warns on stderr before sending changed content and records `export_changed` in the summary result.
- Corrupt state files are recovered while preserving the original bytes.
- Before attaching a checkpoint to a bug report, check it for paths and transcript excerpts.

## Verification status

- GitHub Actions CI runs the test suite on Ubuntu and Windows with Python 3.10 and 3.13.
- `python3 -m unittest test_recovery test_continuity test_usage`: 186 tests on Linux, 181 passed, 5 skipped (Windows-only tests and tests requiring `pwsh`). The temporary directory must be outside Git worktrees.
- Verified end to end in a clean temporary home: hook install, SessionStart/Stop hooks, checkpoint save, and previous-checkpoint surfacing in a new session (2026-12-15).
- Verified on Linux with the real Codex client (codex-cli 0.177.3, 2026-12-15): the Stop hook created a checkpoint and the next session's SessionStart hook injected the previous checkpoint path into context. Codex hook trust approval is required; before approval, hooks silently did not run under non-interactive `codex exec`. Review and approve them via `/hooks` in an interactive session.
- Fresh hook/scheduled-task installation on a clean Windows machine is not yet verified.

## License

MIT. See [LICENSE](LICENSE).
