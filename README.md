# Agreed 백엔드 API

계약 체결 이후 Gmail·Slack 대화에서 새 요구사항을 찾고, 계약 근거와 변경 초안을
사람이 검토하도록 돕는 FastAPI 서버입니다. 프론트는 별도
`young-thirty/agreed_dev` 저장소에 있습니다.

현재 포함된 기반:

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

로컬 단위 테스트 24건을 통과했습니다. 신규 6건은 계약 조회 상태, 인용 범위, 실제 읽은 파일, 확인 보류가 최종 결과에 전달되는 경로를 검사합니다. CI는 전체 단위 테스트를 실행하도록 설정했습니다. 실제 모델 판단 정확도는 별도 평가가 필요합니다.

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
