"""개인 계약과 프로젝트 계약의 미리보기, 승인, 재시도를 한 곳에서 검증한다."""

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from beanie import PydanticObjectId
from pydantic import BaseModel, ConfigDict, Field
from pymongo.errors import DuplicateKeyError

from app.public_data import public_contract, public_requirement
from app.response import fail, ok
from core.contract_ops import apply_to_contract, diff_contract
from models import Contract, ContractPreview, Requirement

PREVIEW_LIFETIME = timedelta(minutes=10)


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requirementId: PydanticObjectId


class ApplyRequest(PreviewRequest):
    expectedVersion: int = Field(strict=True, ge=1)
    approvalToken: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


def _digest(value: dict) -> str:
    # 응답에 보인 계약과 근거 전체를 키 순서에 무관하게 비교한다.
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _stale():
    return fail("미리보기가 만료되었거나 내용이 달라졌습니다. 변경분을 다시 확인해 주세요.", 409)


@dataclass(frozen=True)
class ContractReview:
    owner_id: PydanticObjectId
    project_id: PydanticObjectId | None = None

    @property
    def scope(self) -> dict:
        return {"ownerId": self.owner_id, "projectId": self.project_id}

    async def current(self) -> Contract | None:
        return await Contract.find(self.scope).sort(-Contract.version).first_or_none()

    async def _applied(self, requirement_id: PydanticObjectId) -> Contract | None:
        return await Contract.find_one({**self.scope, "appliedRequirementId": str(requirement_id)})

    async def _replay(self, applied: Contract, request: ApplyRequest):
        # 같은 승인 요청의 응답 유실만 복구한다. 다른 미리보기로는 재사용할 수 없다.
        if (
            applied.version != request.expectedVersion + 1
            or not applied.approvalTokenHash
            or not secrets.compare_digest(applied.approvalTokenHash, _token_hash(request.approvalToken))
        ):
            return _stale()
        previous = await Contract.find_one({**self.scope, "version": request.expectedVersion})
        if previous is None:
            return fail("계약 반영 이력을 확인하지 못했습니다.", 500)
        return ok({"contract": public_contract(applied), "diff": diff_contract(previous, applied)})

    async def review(self, request: PreviewRequest | ApplyRequest):
        current = await self.current()
        if current is None:
            return fail("등록된 계약이 없습니다. 최초 계약을 먼저 등록해 주세요.", 404)
        applied = await self._applied(request.requirementId)
        if applied is not None:
            if isinstance(request, ApplyRequest):
                return await self._replay(applied, request)
            return fail("이미 계약에 반영된 요구사항입니다.", 409)

        requirement = await Requirement.find_one({**self.scope, "_id": request.requirementId})
        if requirement is None:
            return fail("해당 요구사항을 찾을 수 없습니다.", 404)
        try:
            proposed = apply_to_contract(current, requirement, str(requirement.id))
        except ValueError as error:
            return fail(str(error))

        # AI 초안은 최종 결정도 승인 대상도 아니다.
        reviewed = public_requirement(requirement)
        reviewed.pop("aiProposedDecision", None)
        preview = {
            "requirement": reviewed,
            "current": public_contract(current),
            "proposed": proposed.model_dump(mode="json"),
            "diff": diff_contract(current, proposed).model_dump(mode="json"),
        }
        digest = _digest(preview)
        if not isinstance(request, ApplyRequest):
            token = secrets.token_urlsafe(32)
            expires = datetime.now(timezone.utc) + PREVIEW_LIFETIME
            await ContractPreview(
                **self.scope,
                requirementId=request.requirementId,
                tokenHash=_token_hash(token),
                digest=digest,
                expiresAt=expires,
            ).insert()
            return ok({
                **preview,
                "expectedVersion": current.version,
                "approvalToken": token,
                "expiresAt": expires.isoformat(),
            })

        if request.expectedVersion != current.version:
            return _stale()
        token_hash = _token_hash(request.approvalToken)
        # MongoDB의 만료 문서 정리는 지연될 수 있으므로 요청 시점에도 검사한다.
        receipt = await ContractPreview.find_one({
            **self.scope,
            "requirementId": request.requirementId,
            "tokenHash": token_hash,
            "digest": digest,
            "expiresAt": {"$gt": datetime.now(timezone.utc)},
        })
        if receipt is None:
            return _stale()
        contract = Contract(
            **self.scope,
            **proposed.model_dump(),
            approvedAt=datetime.now(timezone.utc),
            approvalDigest=digest,
            approvalTokenHash=token_hash,
        )
        try:
            await contract.insert()
        except DuplicateKeyError:
            # 같은 버전을 놓고 경합했다. 같은 요청이면 먼저 저장한 결과를 반환한다.
            applied = await self._applied(request.requirementId)
            if applied is not None:
                return await self._replay(applied, request)
            return _stale()
        return ok({"contract": public_contract(contract), "diff": preview["diff"]})
