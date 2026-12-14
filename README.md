# 37_continue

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
| `install_hooks.py` | 기존 핸들러를 교체하지 않고 훅을 병합 설치 (백업 포함) |
| `summary_bridge.py` | 요약 헬퍼의 API 형식 변환 브리지 |
| `test_recovery.py`, `test_continuity.py` | 회귀 테스트 |

## 빠른 시작

요구사항: Python 3.10 이상. Windows를 우선 대상으로 개발됐고, 코어 저장·복구 경로는 Linux에서도 동작한다.

```sh
# 체크포인트 저장
python recovery.py --project <프로젝트 경로> --transcript <세션 전사문 경로>

# 저장된 체크포인트 목록
python recovery.py --list

# 세션 저장 / 최신 인수인계 조회
python continuity.py save --project <프로젝트 경로> --transcript <전사문 경로>
python continuity.py latest --project <프로젝트 경로>
```

훅 설치는 `install_hooks.py`가 담당한다. 기존 훅 설정을 덮어쓰지 않고 병합하며, 변경 전 백업을 남긴다. 신규 훅은 다음 새 세션부터 적용된다.

## 개인정보와 보안

- 체크포인트와 인수인계 파일에는 프로젝트 절대 경로와 전사문 일부가 들어갈 수 있다. 로컬 상태 디렉터리에만 저장되며, 이 저장소로 올라가지 않는다.
- 외부 요약(GLM 등)은 기본 꺼져 있다. `--glm-input`으로 사용자가 직접 검토한 export 파일만 전송되며, 원문 로그 자동 업로드 경로는 없다.
- 손상된 상태 파일은 원본 바이트를 보존한 채 복구를 시도한다.
- 버그 신고에 체크포인트 파일을 첨부할 때는 경로와 전사문 발췌가 포함될 수 있으니 먼저 확인하라.

## 검증 상태

- 회귀 테스트 76개. Linux에서 74개 통과, 1개 스킵, Windows 전용(pwsh 필요) 2개는 Linux에서 실행 불가.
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
| `install_hooks.py` | Merges hooks without replacing existing handlers (with backup) |
| `summary_bridge.py` | API format bridge for the summary helper |
| `test_recovery.py`, `test_continuity.py` | Regression tests |

## Quick start

Requires Python 3.10+. Developed Windows-first; the core save/recovery path also works on Linux.

```sh
python recovery.py --project <project path> --transcript <transcript path>
python recovery.py --list
python continuity.py save --project <project path> --transcript <transcript path>
python continuity.py latest --project <project path>
```

## Privacy and security

- Checkpoints may contain absolute project paths and transcript excerpts. They stay in the local state directory and are never committed here.
- External summarization is off by default; only a user-reviewed `--glm-input` export file is sent.
- Corrupt state files are recovered while preserving the original bytes.
- Before attaching a checkpoint to a bug report, check it for paths and transcript excerpts.

## Verification status

- 76 regression tests: 74 pass on Linux, 1 skipped, 2 Windows-only (need `pwsh`).
- Fresh hook/scheduled-task installation on a clean Windows machine is not yet verified.

## License

MIT. See [LICENSE](LICENSE).
