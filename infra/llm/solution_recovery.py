"""티켓 재요청 시 같은 근거로 계산한 영향 분석과 작업 가능 여부만 재사용한다."""

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, ValidationError
from pymongo import timeout
from pymongo.errors import PyMongoError

from core.project_data import Feasibility, ImpactAnalysis
from infra.llm.client import EXTRACT_MODEL
from infra.llm.prompts import FEASIBILITY_SYSTEM_PROMPT, IMPACT_ANALYSIS_SYSTEM_PROMPT
from infra.security.provider_tokens import TokenEncryptionError, decrypt_secret, encrypt_secret
from models.solution_checkpoint import SolutionCheckpoint

logger = logging.getLogger(__name__)
LIFETIME_SECONDS = 600


class AnalysisPair(BaseModel):
    fingerprint: str
    impact: ImpactAnalysis
    feasibility: Feasibility


def analysis_key(*, owner_id, project_id, ticket_id, title, requirement, quote, raw_text,
                 decision, document_id, basis, status) -> str:
    # 서로 다른 계정, 근거, 프롬프트의 결과가 같은 작업으로 취급되지 않게 한다.
    inputs = [
        "solution-pair-v1", str(owner_id), str(project_id), str(ticket_id),
        title, requirement, quote, raw_text, decision, document_id, basis,
        status.model_dump(mode="json"), EXTRACT_MODEL,
        IMPACT_ANALYSIS_SYSTEM_PROMPT, FEASIBILITY_SYSTEM_PROMPT,
    ]
    encoded = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class SolutionRecovery:
    """요청 하나의 저장점. 암호화나 저장소 장애가 새 분석까지 막지 않게 한다."""

    def __init__(self, *, refresh: bool = False):
        self.refresh = refresh
        self._record: SolutionCheckpoint | None = None

    @staticmethod
    def enabled() -> bool:
        return (
            os.getenv("SOLUTION_CHECKPOINT_ENABLED", "").strip().lower() == "true"
            and bool(os.getenv("INTEGRATION_TOKEN_KEY", "").strip())
        )

    async def load(self, key: str) -> AnalysisPair | None:
        if self.refresh:
            return None
        try:
            # TTL 삭제 작업이 늦어져도 만료된 값은 사용하지 않는다.
            with timeout(1):
                record = await SolutionCheckpoint.find_one(
                    {"_id": key, "expiresAt": {"$gt": datetime.now(timezone.utc)}}
                )
            if record is None:
                return None
            content = decrypt_secret(record.ciphertext, ttl_seconds=LIFETIME_SECONDS)
            pair = AnalysisPair.model_validate_json(content)
            if pair.fingerprint != key:
                return None
            self._record = record
            return pair
        except (PyMongoError, TokenEncryptionError, ValidationError):
            logger.warning("solution_checkpoint_read_failed")
            return None

    async def save(self, key: str, impact: ImpactAnalysis, feasibility: Feasibility) -> None:
        # 추가 확인이 필요한 판단은 재시도할 때 다시 검토한다.
        if feasibility.verdict == "needs_clarification":
            return
        pair = AnalysisPair(fingerprint=key, impact=impact, feasibility=feasibility)
        payload = pair.model_dump_json()
        if len(payload.encode()) > 32 * 1024:
            return
        try:
            record = SolutionCheckpoint(
                id=key, ciphertext=encrypt_secret(payload),
                expiresAt=datetime.now(timezone.utc) + timedelta(seconds=LIFETIME_SECONDS),
            )
            with timeout(1):
                await record.save()
            self._record = record
        except (PyMongoError, TokenEncryptionError):
            logger.warning("solution_checkpoint_write_failed")

    async def finish(self) -> None:
        # 다른 요청이 같은 키로 새 결과를 저장했다면 그 결과는 남겨 둔다.
        if self._record is None:
            return
        try:
            with timeout(1):
                await SolutionCheckpoint.find_one({
                    "_id": self._record.id, "ciphertext": self._record.ciphertext,
                }).delete()
        except PyMongoError:
            logger.warning("solution_checkpoint_cleanup_failed")
