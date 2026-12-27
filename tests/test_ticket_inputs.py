"""실제 MongoDB에서 티켓 입력 변경과 완료본의 수명을 함께 확인한다."""

import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from beanie import PydanticObjectId, init_beanie
from pymongo import AsyncMongoClient

from app.api.projects import _attach_to_ticket, _save_client_requests
from app.api.tickets import DecisionRequest, TicketProposal, save_decision
from infra.llm.orchestrator import AnalyzedRequest
from models import ClientRequest, SourceMessage, TicketDecision


PORT = os.getenv("AGREED_TEST_MONGO_PORT")


@unittest.skipUnless(PORT, "격리한 MongoDB의 AGREED_TEST_MONGO_PORT 필요")
class TicketInputTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        mongo = AsyncMongoClient("127.0.0.1", int(PORT), directConnection=True, serverSelectionTimeoutMS=3000)
        self.addAsyncCleanup(mongo.close)
        db = mongo[f"ticket_inputs_{uuid4().hex}"]
        self.addAsyncCleanup(mongo.drop_database, db.name)
        await init_beanie(database=db, document_models=[ClientRequest, SourceMessage, TicketDecision])
        self.owner = SimpleNamespace(id=PydanticObjectId())
        self.project = PydanticObjectId()
        self.source = await self.message()
        self.request = AnalyzedRequest(summaryTitle="주문", requestQuote="주문 목록", decision="IN_SCOPE_ACTION_REQUIRED")
        await self.analyze(self.request)
        self.ticket = await ClientRequest.find_one({"sourceMessageId": self.source.id})

    async def message(self):
        return await SourceMessage(
            ownerId=self.owner.id, projectId=self.project, sourceLinkId=PydanticObjectId(),
            sourceChannel="GMAIL", sourceKey=uuid4().hex, providerMessageId=uuid4().hex,
            occurredAt=datetime.now(timezone.utc), contentHash="합성", rawText="주문 목록을 내려받고 싶어요.",
        ).insert()

    async def analyze(self, *requests):
        await _save_client_requests(self.source, SimpleNamespace(id=PydanticObjectId()), list(requests))

    async def complete(self, ticket_id):
        await ClientRequest.get_pymongo_collection().update_one(
            {"_id": ticket_id},
            {"$set": {"ticketStatus": "done",
                      "solution": {"adviceMessage": "기존 완료본", "generatedAt": datetime.now(timezone.utc)}}},
        )

    async def propose(self, title="파일 형식", requirement="엑셀", summary="내보내기"):
        body = DecisionRequest(
            sourceMessageId=self.source.id, handling="create",
            ticketProposal=TicketProposal(title=title, requirement=requirement, summary=summary),
        )
        response = await save_decision(self.ticket.id, body, self.owner)
        self.assertEqual(response.status_code, 200)
        return PydanticObjectId(json.loads(response.body)["data"]["ticketId"])

    async def test_manual_ticket_survives_shorter_and_longer_reanalysis(self):
        manual = await self.propose()
        await self.complete(manual)
        await self.analyze(self.request)
        self.assertIsNotNone(await ClientRequest.get(manual))
        await self.analyze(self.request, self.request.model_copy(update={"summaryTitle": "배송"}))
        self.assertEqual(await ClientRequest.find_all().count(), 3)
        saved = await ClientRequest.get(manual)
        self.assertEqual(saved.summaryTitle, "파일 형식")
        self.assertIsNotNone(saved.solution)
        await self.analyze(self.request)
        self.assertEqual(await ClientRequest.find_all().count(), 2)

    async def test_manual_edit_compares_only_analysis_inputs(self):
        manual = await self.propose()
        await self.complete(manual)
        self.assertEqual(await self.propose(summary="표시 문구만 변경"), manual)
        self.assertIsNotNone((await ClientRequest.get(manual)).solution)
        await self.propose(requirement="$금액 열 추가")
        edited = await ClientRequest.get(manual)
        self.assertIsNone(edited.solution)
        self.assertEqual(edited.requirement, "$금액 열 추가")
        self.assertEqual(edited.ticketStatus, "done")
        await self.complete(manual)
        await self.propose(title="문서 형식", requirement="$금액 열 추가")
        self.assertIsNone((await ClientRequest.get(manual)).solution)

    async def test_reanalysis_keeps_follow_up_and_invalidates_changed_source(self):
        follow = await self.message()
        await _attach_to_ticket(self.ticket, follow, self.request.model_copy(update={"requestQuote": "납기"}))
        await self.complete(self.ticket.id)
        await self.analyze(self.request.model_copy(update={
            "reason": "판정 사유만 변경", "matchedTicketId": str(self.ticket.id),
        }))
        self.assertIsNotNone((await ClientRequest.get(self.ticket.id)).solution)
        revised = self.request.model_copy(update={"requestQuote": "$주문 목록"})
        await self.analyze(revised)
        saved = await ClientRequest.get(self.ticket.id)
        self.assertIsNone(saved.solution)
        self.assertEqual([e.quote for e in saved.requestEvidence], ["$주문 목록", "납기"])
        self.assertEqual(saved.ticketStatus, "done")
        await self.complete(self.ticket.id)
        await self.analyze(revised.model_copy(update={"summaryTitle": "$새 제목"}))
        self.assertIsNone((await ClientRequest.get(self.ticket.id)).solution)

    async def test_parallel_follow_ups_do_not_lose_quotes_or_restore_old_status(self):
        first, second = await self.message(), await self.message()
        await self.complete(self.ticket.id)
        a = self.request.model_copy(update={"requestQuote": "첫 번째"})
        b = self.request.model_copy(update={"requestQuote": "두 번째"})
        # 모든 작업이 상태 변경 전의 티켓 사본으로 시작한다.
        await asyncio.gather(*(
            _attach_to_ticket(self.ticket.model_copy(deep=True), message, item)
            for message, item in [(first, a), (second, b), (first, a)]
        ))
        saved = await ClientRequest.get(self.ticket.id)
        self.assertIsNone(saved.solution)
        self.assertEqual(saved.ticketStatus, "done")
        self.assertCountEqual(saved.sourceMessageIds, [self.source.id, first.id, second.id])
        self.assertCountEqual([e.quote for e in saved.requestEvidence], ["주문 목록", "첫 번째", "두 번째"])
        await self.complete(self.ticket.id)
        await _attach_to_ticket(self.ticket, first, a)
        self.assertIsNotNone((await ClientRequest.get(self.ticket.id)).solution)
        await _attach_to_ticket(self.ticket, first, a.model_copy(update={"requestQuote": "추가 근거"}))
        self.assertIsNone((await ClientRequest.get(self.ticket.id)).solution)
