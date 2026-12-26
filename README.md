# Agreed 백엔드 API

계약 체결 이후 Gmail·Slack 대화에서 새 요구사항을 찾고, 계약 근거와 변경 초안을
사람이 검토하도록 돕는 FastAPI 서버입니다. 프론트는 별도
`young-thirty/agreed_dev` 저장소에 있습니다.

## 이번 브랜치에서 확인할 내용

예를 들어 100만 원짜리 주문 관리 계약에 엑셀 내보내기를 추가하기로 합의했다면, 담당자는 **120만 원으로 바뀌는 금액과 4일 늘어나는 납기**를 먼저 봅니다. 확인하는 동안 금액이나 근거가 바뀌면 승인을 멈춥니다. 같은 승인을 다시 눌러도 20만 원이 두 번 더해지지 않습니다.

> **프론트 연동 변경 필요** · `feat/contract-approval`은 백엔드 검토용입니다. 기존 화면에서 `requirementId`만 보낸 승인 요청은 422가 됩니다. 별도 프론트 저장소와 운영 환경은 수정하지 않았습니다. 병합 전에 아래 [배포 전 검토 순서](#배포-전-검토-순서)를 확인하세요.

### main과 달라진 동작

| 상황 | 기존 main 기준 | 이번 변경 |
|---|---|---|
| 계약 범위 확인 | 계약 일부만 읽거나 조회에 실패한 경우의 판단이 불분명 | 범위 밖 판정에는 전체 범위 조회와 현재 계약 인용을 모두 요구합니다. 등록 누락과 조회 실패는 서로 다른 안내를 보냅니다. |
| 긴 자료 검색 | 본문 첫 부분 위주로 발췌하고 문서 전체에서 인용을 검증 | 공용 자료와 현재 티켓 자료 중 검색어가 일치하는 최신 3건까지 조회합니다. 문서당 최대 600자를 검색어 주변에서 보여주고 발췌별로 인용을 확인합니다. |
| 개발 현황 판단 | 파일명만 확인한 경우와 내용까지 확인한 경우를 구분하기 어려움 | 열어 본 파일만 채택합니다. 조회 실패와 근거 부족을 분리하고 계약 대조 보류 시 자동 답변 초안을 비웁니다. |
| 쓰기 도구 승인 | 승인 콜백을 기다리는 시간이 도구 실행 예산에서 빠짐 | 대기와 실행 시간을 합산합니다. 명시적으로 승인한 경우에만 도구를 실행합니다. |
| 계약 변경 | 요구사항 ID를 보내면 그 시점의 합의 내용으로 즉시 반영 | 미리 본 버전, 금액, 납기, 제목, 근거와 이력을 다시 확인합니다. 불일치 시 변경분을 다시 봅니다. |
| 계약 분리와 재전송 | 소유자 단위 인덱스가 프로젝트별 첫 계약과 충돌할 수 있음 | 개인 계약과 각 프로젝트 계약이 독립적으로 1버전부터 시작합니다. 동일 승인 재전송은 첫 결과를 반환합니다. |

### 프로젝트가 많을 때의 목록 조회

메인 화면에서 30개 프로젝트를 한 번에 열면 기존에는 프로젝트 조회 1회에 카드별 조회 5회가 붙어 코드상 151회 호출이 필요했습니다. [프로젝트 목록](./app/api/projects.py)은 이제 목록 조회 한 번과 활성 티켓, GitHub 연결, 수신 메시지 집계 각 한 번으로 데이터를 구성합니다. 프로젝트가 없으면 집계를 생략합니다.

[30개 카드 테스트](./tests/test_project_counts.py)는 카드 구성에 필요한 집계 호출 3회와 표시 순서를 확인합니다. 별도 MongoDB 테스트는 고객 원문 하나에 답변 초안 여러 개가 있어도 미답변은 한 번만 세고, 하나라도 보냈다면 완료로 처리하는지 확인합니다. 다른 사용자나 다른 프로젝트의 답변과 발신 메시지는 집계에서 제외합니다. 모든 대화 본문을 서버로 가져오던 경로에서도 각 프로젝트의 마지막 수신 원문만 가져옵니다.

호출 횟수는 애플리케이션에서 요청을 구성하는 기준입니다. 실제 응답 시간이나 MongoDB 내부 연산 횟수를 측정한 수치는 아닙니다. 집계에는 MongoDB 5.0 이상에서 지원되는 `$lookup` 형식을 쓰며 [답변 조회용 인덱스](./models/ticket_decision.py) 하나가 추가됩니다.

### 미리보기부터 승인까지

로그인한 상태에서 아래 경로를 사용합니다. 개인 계약은 `/api/contract`, 프로젝트 계약은 `/api/projects/{projectId}/contract`가 시작 경로입니다. 세션에서 소유자를 구합니다. 예시는 합성 데이터이며 응답의 일부 항목과 토큰은 줄였습니다.

1. 계약 1버전이 있고 요구사항 상태가 `합의`인지 확인합니다. 확정 금액과 납기인 `decision`이 필요합니다. AI가 제안한 `aiProposedDecision`만 있으면 진행되지 않습니다.
2. 시작 경로 뒤에 `/preview`를 붙여 POST 요청을 보냅니다. 계약 버전은 늘어나지 않습니다.

```json
{ "requirementId": "66c1234567890abcdef12345" }
```

```json
{
  "ok": true,
  "data": {
    "current": { "version": 1, "amount": 1000000, "dueDate": "2026-10-01" },
    "proposed": { "version": 2, "amount": 1200000, "dueDate": "2026-10-05" },
    "diff": {
      "scopeAdded": ["엑셀 내보내기"], "scopeRemoved": [],
      "amountDelta": 200000,
      "dueDateChanged": { "before": "2026-10-01", "after": "2026-10-05" }
    },
    "expectedVersion": 1,
    "approvalToken": "<서버가 발급한 값>",
    "expiresAt": "2026-09-20T03:10:00+00:00"
  }
}
```

3. 화면에 `requirement`의 근거와 확정 내용, `current`와 `proposed`의 차이를 표시합니다. 사용자가 승인 버튼을 누르면 10분 안에 `/apply`로 아래 세 필드만 POST합니다. 승인 토큰은 메모리에만 보관하고 URL, 로그, 분석 이벤트에 남기지 않습니다.

```json
{
  "requirementId": "66c1234567890abcdef12345",
  "expectedVersion": 1,
  "approvalToken": "<같은 미리보기의 approvalToken 원문>"
}
```

4. 성공하면 기존 형식인 `data.contract`와 `data.diff`가 돌아옵니다. 예시의 `contract.version`은 2, `contract.amount`는 1200000입니다. 응답만 유실됐다면 같은 요청을 재전송하세요. 이미 반영된 승인과 일치하면 토큰 만료 후에도 기존 결과만 조회합니다.

| 응답 | 화면에서 할 일 |
|---|---|
| 400 | 합의 상태와 사람이 확정한 금액, 납기를 확인합니다. |
| 401 / 404 | 로그인 상태, 선택한 프로젝트, 요구사항 소속을 확인합니다. |
| 409 | 최신 계약을 조회합니다. 이미 반영된 건이면 종료하고, 미반영 건이면 새 미리보기를 받아 다시 검토합니다. |
| 422 | 토큰과 버전 누락, 허용되지 않은 추가 필드를 확인합니다. |

### 코드와 검증 방법

- [승인 처리](./app/contract_review.py)가 [계약 계산 규칙](./core/contract_ops.py)을 미리보기와 승인 시점에 각각 실행합니다. 미리보기에는 승인 토큰의 해시와 검토 내용의 지문을 저장합니다. 유효 기간을 서버에서 확인하고 MongoDB가 만료 문서를 정리합니다.
- [계약 인덱스](./models/contract.py)가 같은 소유자와 프로젝트 내의 버전 중복, 요구사항 중복 반영을 막습니다. 같은 승인 4건을 동시에 보내면 같은 계약 ID를 돌려줍니다. 서로 다른 두 변경이 같은 버전을 승인하면 하나만 반영되고 다른 하나는 409를 받습니다.
- [통합 테스트](./tests/test_contract_review.py)는 로컬 MongoDB에 임의 이름의 테스트 DB를 생성하고 종료 시 그 DB만 정리합니다. 실제 계정이나 외부 모델 키가 필요 없습니다. Python 의존성을 설치한 뒤 실행합니다.

```bash
docker run --rm -d --name agreed-review-db -p 127.0.0.1:27167:27017 mongo:8.0
# MongoDB가 시작되면 실행
AGREED_TEST_MONGO_PORT=27167 .venv/bin/python -m unittest discover -s tests -v
docker stop agreed-review-db
```

로컬 Python 3.13과 MongoDB 8.2.5에서 단위 28건과 통합 10건, 총 **38건 통과**를 확인했습니다. 포트 변수를 생략하면 통합 10건을 건너뜁니다. CI 설정은 Python 3.12, MongoDB 8.0입니다. 외부 모델의 판정 정확도, 실제 OAuth 연동과 배포는 이 결과에 포함되지 않습니다.

### 배포 전 검토 순서

1. 별도 DB에서 먼저 확인합니다. [서버 기동 시](./app/main.py) 새 고유 인덱스를 먼저 만든 뒤 기존 소유자 단위 고유 인덱스 두 개를 제거합니다. 운영 적용 전 백업과 복구 절차를 확인하세요.
2. 프론트에 미리보기, 명시적 승인, 충돌 시 재확인을 준비합니다. 전환 중에는 계약 쓰기를 일시 중지하고 구버전 서버를 모두 종료한 다음 새 서버와 화면을 함께 활성화합니다. 기존 티켓에 저장된 분석은 필요할 때 `POST /api/requests/{requestId}/solution?refresh=true`로 다시 생성합니다.
3. 동일 계정의 두 프로젝트에서 최초 계약 등록, 승인, 재시도, 만료 처리를 확인합니다. 승인 증표는 특정 변경분을 확인하는 수단입니다. 사용자가 화면을 읽었는지나 계약 당사자의 전자서명까지 증명하지 않습니다. 단독 MongoDB 환경에서 요구사항 조회와 계약 저장은 별도 작업입니다. 재검증 직후 발생하는 다른 문서의 편집까지 한 트랜잭션으로 잠그지는 않습니다.
4. 검토를 취소하려면 분기 전 코드와 독립된 기존 DB로 돌아갑니다. 여러 프로젝트가 같은 버전을 쓰기 시작하면 구버전 인덱스를 다시 만들 수 없습니다. 실제 적용 후에는 쓰기를 중단하고 신규 계약 이력을 보존한 뒤 백업과 대조해 복구합니다. 구버전 서버만 먼저 기동하지 마세요.

## 기본 기능

- 이름·이메일·비밀번호 회원가입/로그인과 HttpOnly 세션
- MongoDB + Beanie 사용자별 데이터 귀속
- Gmail OAuth와 읽기 전용 메일 조회
- Slack OAuth와 워크스페이스·채널·스레드·파일 조회
- DeepSeek 요구사항 추출과 계약 변경 승인 흐름
- 프로젝트·요청·자료·원문 저장 및 프로젝트별 계약/요구사항 API
- Gmail 상대·Slack 채널 sync와 BackgroundTasks 기반 3색 요청 판정·자료 분류

## AI 하네스

![Agreed AI 하네스 구조](./docs/ai-harness-architecture.svg)

계약 조회 실패를 범위 밖 요청으로 확정하면 담당자는 확인이 필요한 건을 비용 협의 대상으로 받습니다. Agreed는 탐색 결과와 판단을 분리해 확인 상태를 API까지 전달합니다.

### 실행 순서와 판정 기준

1. 원문에서 요청을 구조화하고 계약 자료와 저장소는 각각 읽기 전용 도구로 병렬 조회합니다. 서버가 사용자와 프로젝트 범위, 호출 시간, 횟수, 중복 실행을 제한합니다.
2. 인용은 실제 반환한 발췌 안에서만 대조합니다. 범위 밖 판정은 현재 계약의 전체 범위를 조회하고 그 계약에서 인용을 확인한 경우에만 유지합니다.
3. 저장소 미연결, 조회 실패, 근거 부족을 각각 전달합니다. 실제 열어 본 파일이 있어야 개발 현황을 AI가 구조화한 결과를 채택합니다. 확인할 수 없는 경우 구현 가능 여부를 보류합니다.
4. 계약 대조를 보류한 경우 코드가 사유를 전달하고 자동 답변 초안을 생성하지 않습니다. 계약 반영은 별도 API에서 담당자의 합의 후 실행합니다.

### 검증과 적용 범위

모델 응답과 도구 호출을 고정한 테스트에서 조회 실패, 잘못된 인용, 시간 초과와 승인 거부를 재현합니다. 인용문이 실제 발췌에 있는지는 확인할 수 있습니다. 해당 조항이 결론을 뒷받침하는지는 별도 평가가 필요합니다.

```bash
python -m unittest discover -s tests -v
```

| 어디서 확인할 수 있나요? | 파일 |
|---|---|
| 설계 결정과 도구 실행 흐름 | [AI_AGENTS.md](./AI_AGENTS.md) |
| 판정과 조회 실패의 회귀 시험 | [test_grounded_decisions.py](./tests/test_grounded_decisions.py) |
| 권한, 중복 호출, 종료 조건 시험 | [test_agent_harness.py](./tests/test_agent_harness.py) |

## 로컬 실행

Python 3.12를 사용합니다.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
bash scripts/configure_local_env.sh
docker run -d -p 27017:27017 --name agreed-mongo mongo
.venv/bin/uvicorn app.main:app --reload --port 8000
```

로그인한 사용자에게 시연용 빈 프로젝트를 만들려면 Swagger의 `POST /api/projects`를
사용하거나 `python scripts/seed_demo.py --email 가입이메일`을 실행합니다.

로그인 화면이 아직 없으면 로컬 `.env`에 `DEMO_SESSION_ENABLED=true`를 넣고 서버를
재시작한 뒤 Swagger의 `POST /api/auth/demo-session`을 실행합니다. 이 endpoint는
복사할 bearer token을 만들지 않고 `agreed_session` HttpOnly 쿠키를 발급합니다.
운영 환경에서는 반드시 `false`로 둡니다.

설정 스크립트는 Google·Slack secret과 선택적인 DeepSeek 키를 화면에 표시하지
않고 입력받아 `.env`에 저장하며, provider token 암호화 키를 자동 생성합니다.

OAuth 콘솔의 callback은 프론트가 아닌 FastAPI 주소로 등록합니다.

```text
http://localhost:8000/api/email/callback
http://localhost:8000/api/slack/callback
```

- API 문서: http://localhost:8000/docs
- 상태 확인: http://localhost:8000/api/health
- 프론트 연결 안내: [FE_INTEGRATION.md](./FE_INTEGRATION.md)
- 데이터·AI 설계: [DATA_AI_PIPELINE.md](./DATA_AI_PIPELINE.md)
- 최종 화면·DTO·API 설계: [PRODUCT_API_DESIGN.md](./PRODUCT_API_DESIGN.md)
- AWS Terraform·CI/CD: [deploy/README.md](./deploy/README.md)

실제 Google·Slack callback 테스트는 각 콘솔에 위 URI와 secret을 등록한 뒤
진행합니다. 운영 배포 주소가 생기면 두 callback을 HTTPS 운영 주소로 한 번 더
등록해야 합니다.

## 작업 문서

| 문서 | 내용 |
|---|---|
| [CLAUDE.md](./CLAUDE.md) | 백엔드 작업 규약 |
| [ARCHITECTURE.md](./ARCHITECTURE.md) | 기술 구조 |
| [HANDOFF.md](./HANDOFF.md) | 현재 상태와 다음 작업 |
| [DATA_AI_PIPELINE.md](./DATA_AI_PIPELINE.md) | 프로젝트·수집·AI·근거 설계 |
| [AI_AGENTS.md](./AI_AGENTS.md) | 에이전트 구조·하네스·도구 |
| [docs/AI_HARNESS_EVIDENCE.md](./docs/AI_HARNESS_EVIDENCE.md) | 하네스 위험 모델·공식 근거·회귀 시험 |
| [USER_FLOW.md](./USER_FLOW.md) | 화면별 흐름·설계 근거·미연결 구간 |
| [DOMAIN_SPEC.md](./DOMAIN_SPEC.md) | 프로젝트·티켓·이벤트 도메인과 정책 설계안 |
| [HANDOFF_PROMPT.md](./HANDOFF_PROMPT.md) | 다른 LLM에게 그대로 붙여넣는 인수인계 프롬프트 |
| [PRODUCT_API_DESIGN.md](./PRODUCT_API_DESIGN.md) | UNI 화면별 DTO·API·구현 순서 |
