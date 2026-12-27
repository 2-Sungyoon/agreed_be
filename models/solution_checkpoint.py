"""종합 전 잠시 보관하는 분석 한 쌍. 완료된 티켓과 수명을 분리한다."""

from datetime import datetime

from beanie import Document
from pymongo import ASCENDING, IndexModel


class SolutionCheckpoint(Document):
    id: str
    ciphertext: str
    expiresAt: datetime

    class Settings:
        name = "solution_checkpoints"
        indexes = [IndexModel([("expiresAt", ASCENDING)], expireAfterSeconds=0)]
