"""합성 티켓, 단계별 고정 지연과 임의 이름의 로컬 MongoDB로 복구 비용을 잰다.

AGREED_TEST_MONGO_PORT=27167 python -m scripts.benchmark_solution_recovery
"""
import asyncio
import os
from collections import Counter
from statistics import median
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from beanie import PydanticObjectId, init_beanie
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient

from core.project_data import DevelopmentStatus, Feasibility, ImpactAnalysis
from infra.llm import solution
from infra.llm.schemas import ContractMatchResult, SolutionSynthesisResult
from infra.llm.solution_recovery import SolutionRecovery
from models.solution_checkpoint import SolutionCheckpoint


DELAY = 0.04
REPEATS = 9


class BeforeSynthesis(Exception):
    pass


async def trial(*, resume: bool, interrupt: bool):
    inputs = dict(owner_id=PydanticObjectId(), project_id=PydanticObjectId(),
                  ticket_id=PydanticObjectId(), summary_title="주문 자료", requirement="내보내기")
    calls = Counter()
    stop = interrupt

    def stage(name, value):
        async def invoke(**_):
            if name == "synthesis" and stop:
                raise BeforeSynthesis()
            calls[name] += 1
            await asyncio.sleep(DELAY)
            return value
        return invoke

    # 저장점이 없는 대조군과 복구군 모두 실제 build_solution과 동일한 입력을 쓴다.
    async def attempt():
        recovery = SolutionRecovery() if resume else None
        draft = await solution.build_solution(**inputs, recovery=recovery)
        if recovery:
            await recovery.finish()
        return draft

    with patch.multiple(
        solution,
        match_against_contract=stage("contract", ContractMatchResult(
            decision="IN_SCOPE_ACTION_REQUIRED", documentId="계약", documentQuote="자료 내보내기 포함",
        )),
        build_development_status=stage("development", DevelopmentStatus(
            lookupStatus="confirmed", currentState="목록 구현", relatedPaths=["orders.py"],
        )),
        build_impact_analysis=stage("impact", ImpactAnalysis(codeAreas=["주문"])),
        build_feasibility=stage("feasibility", Feasibility(verdict="feasible")),
        run_json=stage("synthesis", SolutionSynthesisResult(
            adviceMessage="조언", adviceReason="계약 확인", replyDraft="답변",
        )),
    ):
        start = perf_counter()
        if stop:
            try:
                await attempt()
            except BeforeSynthesis:
                stop = False
            else:
                raise AssertionError("종합 직전 중단 누락")
        retry_start = perf_counter()
        draft = await attempt()
        end = perf_counter()

    expected = Counter(["contract", "development", "impact", "feasibility", "synthesis"])
    if interrupt:
        expected.update(["contract", "development"])
        if not resume:
            expected.update(["impact", "feasibility"])
    if calls != expected or draft.replyDraft != "답변" or draft.feasibility.verdict != "feasible":
        raise AssertionError(f"분석 내용 또는 실행 횟수 불일치: {calls}")
    return calls.total(), (end - start) * 1000, (end - retry_start) * 1000, vars(draft)


async def main():
    port = int(os.environ["AGREED_TEST_MONGO_PORT"])
    client = AsyncMongoClient(f"mongodb://127.0.0.1:{port}/?directConnection=true",
                              serverSelectionTimeoutMS=3000)
    db = client[f"solution_benchmark_{uuid4().hex}"]
    try:
        await init_beanie(database=db, document_models=[SolutionCheckpoint])
        print(f"step={DELAY * 1000:.0f}ms, n={REPEATS}, median ms")
        for interrupted in (False, True):
            rows = {False: [], True: []}
            for i in range(REPEATS + 1):
                # 각 조건에서 첫 쌍은 준비용. 이후 실행 순서를 번갈아 바꾼다.
                pair = {}
                for recovery in ((False, True) if i % 2 == 0 else (True, False)):
                    row = await trial(resume=recovery, interrupt=interrupted)
                    pair[recovery] = row[3]
                    if i:
                        rows[recovery].append(row[:3])
                if pair[False] != pair[True] or await db.solution_checkpoints.count_documents({}):
                    raise AssertionError("결과가 다르거나 종료 후 저장점이 남았습니다.")
            for recovery, samples in rows.items():
                steps, total, last = map(median, zip(*samples))
                print(f"stop={interrupted} checkpoint={recovery} calls={steps} total={total:.1f} last={last:.1f}")
    finally:
        await client.drop_database(db.name)
        await client.close()


if __name__ == "__main__":
    with patch.dict(os.environ, SOLUTION_CHECKPOINT_ENABLED="true",
                    INTEGRATION_TOKEN_KEY=Fernet.generate_key().decode(), DEEPSEEK_API_KEY=""):
        asyncio.run(main())
