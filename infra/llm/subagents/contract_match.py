"""계약 대조 서브 에이전트.

클라이언트 요청 한 건이 현재 계약·자료의 범위 안에 있는지 판정한다. 이전에는
라우트가 ``contract.scope`` 문자열이 원문에 그대로 들어있는지 보는 substring
매칭이었다. 계약 조항과 요청 문장의 표현이 다르면 아무것도 못 찾는 방식이라,
도구를 쥔 서브 에이전트로 바꾼다.

모델에게 주는 도구는 읽기 전용 두 개뿐이다. 계약을 바꾸거나 메일을 보내는 도구는
주지 않는다. 소유권 조건은 도구를 만들 때 클로저로 묶으므로 모델이 다른 사용자의
자료를 지정할 방법이 없다.
"""

import re
from dataclasses import dataclass, field
from typing import Literal

from beanie import PydanticObjectId

from core.grounding import is_quote_in, normalize
from core.project_data import AiDecisionStatus
from infra.llm.harness import DEFAULT_AGENT_POLICY, AgentTool, run_agent
from infra.llm.prompts import CONTRACT_MATCH_SYSTEM_PROMPT
from infra.llm.schemas import ContractMatchResult
from models.contract import Contract
from models.project_material import ProjectMaterial

# 근거를 찾지 못했을 때 내려가는 자리. 초록·빨강을 억지로 고르지 않는다.
FALLBACK_DECISION: AiDecisionStatus = "OUT_OF_SCOPE_COORDINATION_REQUIRED"

# 자료 검색이 한 번에 돌려주는 문서 수와 발췌 길이.
_MAX_MATERIALS = 3
_SNIPPET_CHARS = 600
_MIN_QUOTE_CHARS = 8
_CONTRACT_LOOKUP_REASONS = {
    'missing': '등록된 계약이 없습니다. 계약을 등록한 뒤 범위를 확인해 주세요.',
    'failed': '계약 조회에 실패했습니다. 다시 시도해 주세요.',
}


@dataclass
class ContractEvidence:
    # 떨어진 발췌 두 개를 이어 붙이면 원문에 없는 가짜 인용이 생길 수 있다.
    shown: dict[str, list[str]] = field(default_factory=dict)
    contract_state: Literal['not_read', 'missing', 'failed', 'partial', 'read'] = 'not_read'
    contract_id: str | None = None


async def _current_contract(
    owner_id: PydanticObjectId, project_id: PydanticObjectId
) -> Contract | None:
    return (
        await Contract.find(Contract.ownerId == owner_id, Contract.projectId == project_id)
        .sort(-Contract.version)
        .first_or_none()
    )


def _contract_text(contract: Contract) -> str:
    lines = [f"계약 {contract.version}버전", f"납기: {contract.dueDate}", f"금액: {contract.amount}"]
    lines.extend(f"- {item}" for item in contract.scope)
    return "\n".join(lines)


def _excerpt(body: str, keyword: str, limit: int) -> str:
    """문서 중간에 있는 검색어도 앞뒤 맥락과 함께 보여준다."""
    offset = body.find(keyword) if keyword else -1
    if offset < 0:
        return body[:limit]
    start = min(max(0, offset - (limit - len(keyword)) // 2), max(0, len(body) - limit))
    return body[start:start + limit]


def _build_tools(
    owner_id: PydanticObjectId,
    project_id: PydanticObjectId,
    ticket_id: PydanticObjectId | None = None,
) -> tuple[list[AgentTool], ContractEvidence]:
    """도구와, 도구가 내보인 문서 원문 모음을 함께 만든다.

    원문 모음은 나중에 모델이 옮겨 적은 인용을 코드가 다시 대조할 때 쓴다.
    도구가 보여주지 않은 문서를 근거로 댈 수는 없어야 한다.
    """

    evidence = ContractEvidence()
    result_limit = DEFAULT_AGENT_POLICY.max_tool_result_chars

    async def read_contract(_: dict) -> str:
        try:
            contract = await _current_contract(owner_id, project_id)
        except Exception:
            evidence.contract_state = 'failed'
            raise
        if contract is None:
            evidence.contract_state = 'missing'
            return "이 프로젝트에는 등록된 계약이 없습니다."
        text = _contract_text(contract)
        document_id = str(contract.id)
        header = f"documentId={document_id}\n"
        excerpt = text[:max(0, result_limit - len(header))]
        evidence.shown[document_id] = [excerpt]
        evidence.contract_id = document_id
        evidence.contract_state = (
            'read' if excerpt == text and any(s.strip() for s in contract.scope) else 'partial'
        )
        return header + excerpt

    async def search_materials(arguments: dict) -> str:
        keyword = str(arguments.get("keyword", "")).strip()
        # 새 요청은 공용 자료만 본다. 기존 티켓은 해당 티켓 전용 자료도 볼 수 있다.
        query = {
            "ownerId": owner_id,
            "projectId": project_id,
            "ticketId": {"$in": [None, ticket_id]} if ticket_id is not None else None,
        }
        if keyword:
            literal = {"$regex": re.escape(keyword)}
            query["$or"] = [{"fileName": literal}, {"extractedText": literal}]
        matched = await (
            ProjectMaterial.find(query)
            .sort(-ProjectMaterial.communicatedAt)
            .limit(_MAX_MATERIALS)
            .to_list()
        )
        if not matched:
            return "현재 요청에서 확인할 수 있는 자료를 찾지 못했습니다."

        blocks: list[str] = []
        remaining = result_limit
        for material in matched:
            body = (material.extractedText or "").strip()
            document_id = str(material.id)
            header = (
                f"documentId={document_id}\n"
                f"파일명: {material.fileName[:120]}\n"
                f"종류: {material.documentType or '미분류'}\n"
                "본문: "
            )
            separator = "\n\n" if blocks else ""
            room = remaining - len(separator) - len(header)
            if room <= 0:
                break
            excerpt = _excerpt(body, keyword, min(_SNIPPET_CHARS, room))
            if excerpt:
                evidence.shown.setdefault(document_id, []).append(excerpt)
            display = excerpt if body else '(추출된 텍스트 없음)'[:room]
            block = separator + header + display
            blocks.append(block)
            remaining -= len(block)
        return "".join(blocks)

    tools = [
        AgentTool(
            name="read_contract",
            description="이 프로젝트의 현재 계약(최신 버전)의 범위·납기·금액을 읽는다. 인자는 없다.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            run=read_contract,
        ),
        AgentTool(
            name="search_materials",
            description=(
                "이 프로젝트에 등록된 자료(제안서·계약서·요구사항 문서·회의록)를 "
                "키워드로 찾아 파일명과 본문 발췌를 돌려준다."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "maxLength": 100,
                        "description": "찾을 키워드. 요청에서 핵심이 되는 단어 하나를 쓴다.",
                    }
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
            run=search_materials,
        ),
    ]
    return tools, evidence


class ContractReviewInterrupted(ContractMatchResult):
    """조회/실행 실패로 보류한 결과. 모델이 정하는 판정 필드와 분리한다."""


def _review_needed(reason: str, *, interrupted: bool = False) -> ContractMatchResult:
    result = ContractReviewInterrupted if interrupted else ContractMatchResult
    return result(decision=FALLBACK_DECISION, reason=reason)


def _verify(result: ContractMatchResult, evidence: ContractEvidence) -> ContractMatchResult:
    """판정과 인용을 조회 상태 및 실제 반환 구간과 함께 확인한다."""
    if reason := _CONTRACT_LOOKUP_REASONS.get(evidence.contract_state):
        return _review_needed(reason, interrupted=evidence.contract_state == 'failed')

    if result.decision == 'EXTRA_REQUEST' and (
        evidence.contract_state != 'read' or result.documentId != evidence.contract_id
    ):
        return _review_needed('현재 계약의 전체 범위와 근거 조항을 확인한 뒤 범위 밖 여부를 판단해 주세요.')

    excerpts = evidence.shown.get(result.documentId, [])
    if len(normalize(result.documentQuote)) >= _MIN_QUOTE_CHARS and any(
        is_quote_in(excerpt, result.documentQuote) for excerpt in excerpts
    ):
        return result
    return _review_needed('조회한 구간에서 판정을 뒷받침할 인용을 확인하지 못했습니다. 근거를 다시 확인해 주세요.')


async def match_against_contract(
    *,
    owner_id: PydanticObjectId,
    project_id: PydanticObjectId,
    summary_title: str,
    request_quote: str,
    raw_text: str,
    ticket_id: PydanticObjectId | None = None,
) -> ContractMatchResult:
    """요청 한 건을 계약·자료와 대조해 3색 판정을 돌려준다.

    모델을 부르지 못했거나 결론이 검증을 통과하지 못하면 주황으로 내려보낸다.
    예외를 위로 던지지 않는다. 판정 하나가 실패해도 나머지 요청은 살아야 한다.
    """

    tools, evidence = _build_tools(owner_id, project_id, ticket_id)
    task = (
        f"요청 요약: {summary_title}\n"
        f"요청 근거 문장: {request_quote or '(없음)'}\n\n"
        f"클라이언트 원문:\n{raw_text[:4000]}"
    )

    try:
        result = await run_agent(
            system_prompt=CONTRACT_MATCH_SYSTEM_PROMPT,
            task=task,
            tools=tools,
            schema=ContractMatchResult,
        )
    except Exception:
        result = None

    if result is None:
        return _review_needed(_CONTRACT_LOOKUP_REASONS.get(
            evidence.contract_state, '자동 계약 대조를 완료하지 못했습니다. 다시 시도하거나 직접 확인해 주세요.'
        ), interrupted=evidence.contract_state != 'missing')
    return _verify(result, evidence)
