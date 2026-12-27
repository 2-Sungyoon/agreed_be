from datetime import datetime

from beanie import Document, PydanticObjectId
from pymongo import ASCENDING, IndexModel

from core.domain import ContractState


class Contract(ContractState, Document):
    """사람이 승인할 때마다 새 버전이 쌓인다. 승인 기록은 공개 응답에서 제외한다."""

    ownerId: PydanticObjectId
    projectId: PydanticObjectId | None = None
    approvedAt: datetime | None = None
    approvalTokenHash: str | None = None
    approvalDigest: str | None = None

    class Settings:
        name = "contracts"
        # projectId가 없는 기존 개인 계약도 null 범위로 보호한다.
        indexes = [
            IndexModel(
                [("ownerId", ASCENDING), ("projectId", ASCENDING), ("version", ASCENDING)],
                name="contract_version_per_project",
                unique=True,
            ),
            IndexModel(
                [("ownerId", ASCENDING), ("projectId", ASCENDING), ("appliedRequirementId", ASCENDING)],
                name="contract_requirement_per_project",
                unique=True,
                partialFilterExpression={"appliedRequirementId": {"$type": "string"}},
            ),
        ]


class ContractPreview(Document):
    """미리 본 내용의 지문과 유효 기간만 둔다. 원문 토큰과 대화는 저장하지 않는다."""

    ownerId: PydanticObjectId
    projectId: PydanticObjectId | None
    requirementId: PydanticObjectId
    tokenHash: str
    digest: str
    expiresAt: datetime

    class Settings:
        name = "contract_previews"
        indexes = [
            IndexModel([("tokenHash", ASCENDING)], unique=True),
            IndexModel([("expiresAt", ASCENDING)], expireAfterSeconds=0),
        ]
