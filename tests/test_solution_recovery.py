"""가짜 외부 응답과 격리한 MongoDB를 쓰는 티켓 재분석 회귀 검사."""

import os
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from bson import ObjectId
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pymongo import MongoClient
from pymongo.errors import OperationFailure

from app import main
from core.project_data import DevelopmentStatus, Feasibility, ImpactAnalysis
from infra.llm import solution
from infra.llm.schemas import ContractMatchResult, SolutionSynthesisResult
from infra.llm.solution_recovery import analysis_key
from infra.llm.subagents.contract_match import ContractReviewInterrupted, FALLBACK_DECISION
from models.solution_checkpoint import SolutionCheckpoint


PORT = os.getenv("AGREED_TEST_MONGO_PORT")
STATUS = DevelopmentStatus(lookupStatus="confirmed", currentState="목록 제공", relatedPaths=["src/list.py"])
MATCH = ContractMatchResult(
    decision="IN_SCOPE_ACTION_REQUIRED", documentQuote="목록과 주문 내보내기를 제공합니다.", documentId="계약1"
)
FINAL = SolutionSynthesisResult(adviceMessage="신청 확인", adviceReason="근거 확인", replyDraft="회신")
IMPACT = ImpactAnalysis(codeAreas=["내보내기"], existingFeatureImpact="주문 API에 영향")
FEASIBLE = Feasibility(verdict="feasible", reason="목록에서 처리 가능")


class FingerprintTest(unittest.TestCase):
    def test_scope_request_model_and_evidence_are_bound(self):
        values = dict(owner_id="A", project_id="P", ticket_id="T", title="제목", requirement="내용",
                      quote="고객 인용", raw_text="본문", decision=MATCH.decision,
                      document_id=MATCH.documentId, basis=MATCH.documentQuote, status=STATUS)
        original = analysis_key(**values)
        for name in values:
            with self.subTest(field=name):
                change = STATUS.model_copy(update={"relatedPaths": ["src/detail.py"]}) if name == "status" else "다름"
                self.assertNotEqual(original, analysis_key(**{**values, name: change}))
        with patch("infra.llm.solution_recovery.EXTRACT_MODEL", "changed"):
            self.assertNotEqual(original, analysis_key(**values))


@unittest.skipUnless(PORT, "격리한 MongoDB의 AGREED_TEST_MONGO_PORT 필요")
class SolutionRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        uri = f"mongodb://127.0.0.1:{int(PORT)}/?directConnection=true"
        name = f"solution_test_{uuid4().hex}"
        mongo = MongoClient(uri, serverSelectionTimeoutMS=3000)
        cls.addClassCleanup(mongo.close)
        mongo.admin.command("ping")
        cls.db = mongo[name]
        cls.addClassCleanup(mongo.drop_database, name)
        cls.enterClassContext(patch.multiple(main, MONGODB_URL=uri, MONGODB_DB=name))
        cls.enterClassContext(patch.dict(
            os.environ, SESSION_COOKIE_SECURE="false", SESSION_COOKIE_SAMESITE="lax",
            SOLUTION_CHECKPOINT_ENABLED="true",
            INTEGRATION_TOKEN_KEY=Fernet.generate_key().decode(), DEEPSEEK_API_KEY="",
        ))

    def setUp(self):
        self.sessions = self.enterContext(ExitStack())
        self.client = self.sessions.enter_context(TestClient(main.app))
        result = self.client.post("/api/auth/signup", json={
            "email": f"{uuid4().hex}@example.com", "name": "담당자", "password": uuid4().hex,
            "phoneNumber": "010-0000-0000",
        })
        self.assertEqual(result.status_code, 200)
        self.owner = ObjectId(result.json()["data"]["user"]["userId"])
        self.project = ObjectId()
        self.checkpoints = self.db.solution_checkpoints
        self.checkpoints.delete_many({})
        self.tickets = self.db.client_requests
        now = datetime.now(timezone.utc)
        self.ticket = self.tickets.insert_one({
            "ownerId": self.owner, "projectId": self.project, "sourceMessageId": ObjectId(),
            "requestOrdinal": 0, "sourceChannel": "GMAIL", "occurredAt": now, "updatedAt": now,
            "summaryTitle": "주문 자료", "requirement": "엑셀 요청",
        }).inserted_id
        self.path = f"/api/requests/{self.ticket}/solution"
        self.contract, self.status, self.impact, self.feasible, self.synthesis = [
            self.enterContext(patch.object(solution, name, AsyncMock(return_value=result)))
            for name, result in (
                ("match_against_contract", MATCH), ("build_development_status", STATUS),
                ("build_impact_analysis", IMPACT), ("build_feasibility", FEASIBLE), ("run_json", FINAL),
            )
        ]

    def generate(self, refresh=False):
        r = self.client.post(self.path, params={"refresh": refresh})
        self.assertEqual(r.status_code, 200, r.text[:200])
        return r.json()["data"]

    def interrupt(self):
        self.synthesis.return_value = None
        self.assertTrue(self.generate()["retryable"])
        self.synthesis.return_value = FINAL
        self.assertIsNone(self.tickets.find_one({"_id": self.ticket}).get("solution"))

    def test_reopen_app_reuses_pair_then_removes_ciphertext(self):
        self.interrupt()
        record = self.checkpoints.find_one()
        self.assertEqual(set(record), {"_id", "ciphertext", "expiresAt"})
        self.assertNotIn(IMPACT.existingFeatureImpact, str(record))
        self.assertTrue(any(i.get("expireAfterSeconds") == 0 for i in self.checkpoints.index_information().values()))
        cookies = dict(self.client.cookies)
        self.sessions.close()
        self.client = self.sessions.enter_context(TestClient(main.app))
        self.client.cookies.update(cookies)
        result = self.generate()
        self.assertEqual(result["replyDraft"], FINAL.replyDraft)
        self.assertEqual(self.checkpoints.count_documents({}), 0)
        self.assertEqual(self.generate()["replyDraft"], FINAL.replyDraft)
        self.assertEqual([f.await_count for f in (
            self.contract, self.status, self.impact, self.feasible, self.synthesis
        )], [2, 2, 1, 1, 2])

    def test_changed_contract_or_code_or_request_recomputes(self):
        for field in ("contract", "status", "request"):
            with self.subTest(field=field):
                self.tickets.update_one({"_id": self.ticket}, {"$unset": {"solution": ""}})
                self.checkpoints.delete_many({})
                self.interrupt()
                if field == "contract":
                    self.contract.return_value = MATCH.model_copy(update={"documentId": "계약2"})
                elif field == "status":
                    self.status.return_value = STATUS.model_copy(update={"currentState": "내보내기 추가"})
                else:
                    self.tickets.update_one({"_id": self.ticket}, {"$set": {"requirement": "PDF 요청"}})
                self.impact.reset_mock()
                self.generate()
                self.impact.assert_awaited_once()

    def test_expired_checkpoint_not_yet_removed_by_mongodb(self):
        self.interrupt()
        expired = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.checkpoints.update_one({}, {"$set": {"expiresAt": expired}})
        self.generate()
        self.assertEqual(self.impact.await_count, 2)

    def test_broken_ciphertext_falls_back_to_full_analysis(self):
        self.interrupt()
        self.checkpoints.update_one({}, {"$set": {"ciphertext": "invalid"}})
        self.generate()
        self.assertEqual(self.feasible.await_count, 2)

    def test_refresh_bypasses_pair_and_failed_refresh_keeps_last_good_result(self):
        self.interrupt()
        self.generate(refresh=True)
        self.assertEqual(self.impact.await_count, 2)
        self.synthesis.return_value = None
        self.assertTrue(self.generate(refresh=True)["refreshRequired"])
        self.assertIsNone(self.checkpoints.find_one())
        self.assertEqual(self.generate()["replyDraft"], FINAL.replyDraft)
        self.assertEqual(self.synthesis.await_count, 3)

    def test_rotated_key_and_no_key_never_expose_plaintext(self):
        self.interrupt()
        with patch.dict(os.environ, INTEGRATION_TOKEN_KEY=Fernet.generate_key().decode()):
            self.generate()
        self.assertEqual(self.impact.await_count, 2)
        with patch.dict(os.environ, INTEGRATION_TOKEN_KEY=""):
            self.synthesis.return_value = None
            self.generate(refresh=True)
        self.assertIsNone(self.checkpoints.find_one())

    def test_incomplete_or_uncertain_pair_is_not_saved(self):
        self.impact.return_value = None
        self.interrupt()
        self.impact.return_value = IMPACT
        self.feasible.return_value = Feasibility(verdict="needs_clarification")
        self.interrupt()
        self.assertIsNone(self.checkpoints.find_one())

    def test_lookup_failure_is_not_a_completed_review(self):
        self.contract.return_value = ContractReviewInterrupted(decision=FALLBACK_DECISION)
        self.assertTrue(self.generate()["retryable"])
        self.synthesis.assert_not_awaited()
        self.assertIsNone(self.checkpoints.find_one())
        self.contract.return_value = MATCH
        self.status.return_value = DevelopmentStatus.unavailable("lookup_failed", "조회 실패")
        self.assertTrue(self.generate()["retryable"])
        self.assertIsNone(self.tickets.find_one({"_id": self.ticket}).get("solution"))
        self.assertIsNone(self.checkpoints.find_one())

    def test_other_owner_cannot_resume(self):
        self.interrupt()
        self.tickets.update_one({"_id": self.ticket}, {"$set": {"ownerId": ObjectId()}})
        self.assertEqual(self.client.post(self.path).status_code, 404)
        self.contract.assert_awaited_once()

    def test_ticket_change_during_analysis_cannot_be_overwritten(self):
        async def arrival(**_):
            self.tickets.update_one({"_id": self.ticket}, {"$push": {"sourceMessageIds": ObjectId()}})
            return FINAL
        self.synthesis.side_effect = arrival
        self.assertEqual(self.client.post(self.path).status_code, 409)
        saved = self.tickets.find_one({"_id": self.ticket})
        self.assertEqual(len(saved["sourceMessageIds"]), 1)
        self.assertIsNone(saved.get("solution"))

    def test_storage_errors_allow_normal_generation(self):
        problem = OperationFailure("checkpoint unavailable")
        with patch.object(SolutionCheckpoint, "find_one", side_effect=problem), \
             patch.object(SolutionCheckpoint, "save", AsyncMock(side_effect=problem)):
            self.assertEqual(self.generate()["replyDraft"], FINAL.replyDraft)
        self.assertIsNone(self.checkpoints.find_one())

    def test_default_off_does_not_access_checkpoint_or_commit_failed_draft(self):
        with patch.dict(os.environ, SOLUTION_CHECKPOINT_ENABLED="false"), \
             patch.object(SolutionCheckpoint, "find_one") as lookup:
            self.interrupt()
            self.assertIsNone(self.checkpoints.find_one())
            self.generate()
            lookup.assert_not_called()
        self.assertEqual(self.impact.await_count, 2)

    def test_feasibility_failure_preserves_completed_solution(self):
        self.generate()
        first = self.generate()
        self.feasible.return_value = None
        self.synthesis.return_value = FINAL.model_copy(update={"replyDraft": "불완전한 초안"})
        result = self.generate(refresh=True)
        self.assertTrue(result["retryable"])
        self.assertEqual(result["feasibility"]["verdict"], "needs_clarification")
        self.assertEqual(self.generate(), first)
        self.assertIsNone(self.checkpoints.find_one())

    def test_competing_solution_cannot_be_overwritten(self):
        async def concurrent_write(**_):
            self.tickets.update_one({"_id": self.ticket}, {"$set": {
                "solution.generatedAt": datetime.now(timezone.utc), "solution.replyDraft": "기존 완료본",
            }})
            return FINAL
        self.synthesis.side_effect = concurrent_write
        self.assertEqual(self.client.post(self.path).status_code, 409)
        self.assertEqual(self.tickets.find_one({"_id": self.ticket})["solution"]["replyDraft"], "기존 완료본")

    def test_quote_changes_are_detected_even_in_same_millisecond(self):
        evidence = {"sourceMessageId": str(ObjectId()), "quote": "$요청"}
        self.tickets.update_one({"_id": self.ticket}, {"$set": {"requestEvidence": [evidence]}})
        self.interrupt()

        async def update_quote(**_):
            self.tickets.update_one({"_id": self.ticket}, {"$set": {"requestEvidence.0.quote": "수정"}})
            return FINAL

        self.synthesis.side_effect = update_quote
        self.assertEqual(self.client.post(self.path).status_code, 409)
        self.assertIsNone(self.tickets.find_one({"_id": self.ticket}).get("solution"))

    def test_status_update_preserves_a_concurrent_solution(self):
        from app.api import projects
        original = projects._owned_request

        async def read_then_finish(*args):
            ticket = await original(*args)
            self.tickets.update_one({"_id": self.ticket}, {"$set": {"solution": {
                "adviceMessage": "확인", "generatedAt": datetime.now(timezone.utc), "replyDraft": "동시 완료",
            }}})
            return ticket

        with patch.object(projects, "_owned_request", read_then_finish):
            result = self.client.patch(f"/api/requests/{self.ticket}/ticket-status", json={"ticketStatus": "done"})
        self.assertEqual(result.status_code, 200)
        stored = self.tickets.find_one({"_id": self.ticket})
        self.assertEqual(stored["ticketStatus"], "done")
        self.assertEqual(stored["solution"]["replyDraft"], "동시 완료")
