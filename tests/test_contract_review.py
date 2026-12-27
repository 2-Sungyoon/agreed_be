"""합성 데이터와 별도 로컬 MongoDB로 로그인부터 계약 승인까지 검증한다."""

import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo import MongoClient

from app import main
from infra.llm.subagents import contract_match

TEST_PORT = os.environ.get("AGREED_TEST_MONGO_PORT")
INITIAL = {"version": 1, "scope": ["주문"], "dueDate": "2026-10-01", "amount": 1000000}
DECISION = {"amountDelta": 200000, "dueDate": "2026-10-05", "note": "고객 확인"}


@unittest.skipUnless(TEST_PORT, "통합 테스트용 AGREED_TEST_MONGO_PORT 필요")
class ContractReviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 배포 설정의 URI와 DB 이름은 받지 않는다. 임시 DB만 만들고 회수한다.
        uri = f"mongodb://127.0.0.1:{int(TEST_PORT)}/?directConnection=true"
        name = f"agreed_test_{uuid4().hex}"
        mongo = MongoClient(uri, serverSelectionTimeoutMS=3000)
        cls.addClassCleanup(mongo.close)
        cls.db = mongo[name]
        mongo.admin.command("ping")
        cls.addClassCleanup(mongo.drop_database, name)

        # 기존 설치에 있는 인덱스를 먼저 만들어 첫 기동 시의 변경도 확인한다.
        for field in ("version", "appliedRequirementId"):
            partial = {field: {"$type": "string"}} if field == "appliedRequirementId" else {}
            options = {"partialFilterExpression": partial} if partial else {}
            cls.db.contracts.create_index([("ownerId", 1), (field, 1)], unique=True, **options)
            cls.db.contracts.create_index(
                [("ownerId", 1), ("projectId", 1), (field, 1)],
                unique=True,
                partialFilterExpression={**partial, "projectId": {"$type": "objectId"}},
            )
        cls.enterClassContext(patch.multiple(main, MONGODB_URL=uri, MONGODB_DB=name))
        cls.enterClassContext(patch.dict(os.environ, SESSION_COOKIE_SECURE="false", SESSION_COOKIE_SAMESITE="lax"))
        cls.client = cls.enterClassContext(TestClient(main.app, client=("127.0.0.1", 51000)))

    def signup(self):
        response = self.client.post("/api/auth/signup", json={
            "email": f"{uuid4().hex}@example.com",
            "name": "계약 담당",
            "phoneNumber": "010-0000-0000",
            "password": secrets.token_urlsafe(16),
        })
        self.assertEqual(200, response.status_code)
        return ObjectId(response.json()["data"]["user"]["userId"])

    def project(self):
        created = self.client.post("/api/projects", json={"name": "주문 관리", "clientName": "고객"})
        self.assertEqual(200, created.status_code)
        return created.json()["data"]["projectId"]

    def setUp(self):
        self.client.cookies.clear()
        self.owner = self.signup()
        self.project_id = self.project()
        self.path = f"/api/projects/{self.project_id}/contract"
        self.assertEqual(200, self.client.post(self.path, json=INITIAL).status_code)

    def requirement(self, *, personal=False, **overrides):
        doc = {
            "ownerId": self.owner,
            "projectId": None if personal else ObjectId(self.project_id),
            "status": "합의",
            "title": "엑셀 내보내기",
            "basis": {"kind": "없음"},
            "evidence": [{"utteranceIndex": 0, "quote": "내보내기도 부탁드립니다."}],
            "aiProposedDecision": {**DECISION, "amountDelta": 999},
            "decision": DECISION,
            **overrides,
        }
        return str(self.db.requirements.insert_one(doc).inserted_id)

    def preview(self, rid, path=None):
        response = self.client.post(f"{path or self.path}/preview", json={"requirementId": rid})
        self.assertEqual(200, response.status_code)
        self.assertIn("no-store", response.headers["cache-control"])
        data = response.json()["data"]
        return {
            "requirementId": rid,
            "expectedVersion": data["expectedVersion"],
            "approvalToken": data["approvalToken"],
        }, data

    def apply(self, body):
        return self.client.post(self.path + "/apply", json=body)

    def version(self):
        return self.client.get(self.path).json()["data"]["version"]

    def test_demo_identity_cannot_replace_registered_account(self):
        demo = f"{uuid4().hex}@agreed.local"
        existing = self.db.users.find_one({"_id": self.owner})
        self.db.users.update_one({"_id": self.owner}, {"$set": {"email": demo}})
        with patch.dict(os.environ, DEMO_SESSION_ENABLED="true"):
            for email in (demo, existing["email"]):
                response = self.client.post("/api/auth/demo-session", json={"email": email})
                self.assertEqual(403, response.status_code)
                self.assertNotIn("set-cookie", response.headers)
            first = self.client.post("/api/auth/demo-session", json={})
            second = self.client.post("/api/auth/demo-session", json={})
            self.assertEqual(200, first.status_code)
            self.assertEqual(200, second.status_code)
            self.assertEqual(first.json()["data"]["user"]["userId"], second.json()["data"]["user"]["userId"])
            self.assertNotIn("isDemo", first.text)

    def test_session_cookie_hash_expiration_and_logout(self):
        raw = self.client.cookies.get("agreed_session")
        stored = self.db.sessions.find_one({"userId": self.owner})
        self.assertNotIn(raw, str(stored))
        self.assertEqual(200, self.client.get("/api/auth/me").status_code)
        response = self.client.post("/api/auth/logout")
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIsNone(self.db.sessions.find_one({"_id": stored["_id"]}))
        self.assertEqual(401, self.client.get("/api/auth/me").status_code)
        owner = self.signup()
        self.db.sessions.update_one(
            {"userId": owner}, {"$set": {"expiresAt": datetime(2000, 1, 1, tzinfo=timezone.utc)}}
        )
        self.assertEqual(401, self.client.get("/api/auth/me").status_code)

    def test_human_decision_preview_then_apply_and_retry_after_cleanup(self):
        rid = self.requirement(status="제안", decision=None)
        self.assertEqual(400, self.client.post(self.path + "/preview", json={"requirementId": rid}).status_code)
        response = self.client.post(
            f"/api/projects/{self.project_id}/requirements/{rid}/transition",
            json={"to": "합의", "decision": DECISION},
        )
        self.assertEqual(200, response.status_code)
        body, data = self.preview(rid)
        self.assertEqual(1, self.version())
        self.assertEqual(1, data["current"]["version"])
        self.assertEqual(1200000, data["proposed"]["amount"])
        self.assertEqual(["엑셀 내보내기"], data["diff"]["scopeAdded"])
        self.assertEqual("2026-10-05", data["diff"]["dueDateChanged"]["after"])
        self.assertNotIn("aiProposedDecision", data["requirement"])
        receipt = self.db.contract_previews.find_one({"requirementId": ObjectId(rid)})
        self.assertNotIn(body["approvalToken"], str(receipt))
        other, _ = self.preview(rid)
        response = self.apply(body)
        self.assertEqual(200, response.status_code)
        self.assertEqual(data["diff"], response.json()["data"]["diff"])
        self.assertEqual(2, self.version())
        self.assertNotIn("approval", response.text)
        self.assertNotIn("ownerId", response.text)
        self.assertNotIn(body["approvalToken"], response.text)
        self.db.contract_previews.delete_many({"requirementId": ObjectId(rid)})
        self.assertEqual(response.json(), self.apply(body).json())
        self.assertEqual(409, self.apply(other).status_code)
        self.assertEqual(409, self.client.post(self.path + "/preview", json={"requirementId": rid}).status_code)
        self.assertEqual(2, self.version())

    def test_ai_draft_and_missing_decision_cannot_be_applied(self):
        for status in ("요청", "합의"):
            rid = self.requirement(status=status, decision=None)
            self.assertEqual(400, self.client.post(self.path + "/preview", json={"requirementId": rid}).status_code)
        self.assertEqual(1, self.version())

    def test_expiration_wrong_version_token_and_extra_fields(self):
        rid = self.requirement()
        body, _ = self.preview(rid)
        self.assertEqual(422, self.apply({"requirementId": rid}).status_code)
        self.assertEqual(422, self.apply({**body, "amount": 0}).status_code)
        self.assertEqual(409, self.apply({**body, "expectedVersion": 3}).status_code)
        self.assertEqual(409, self.apply({**body, "approvalToken": secrets.token_urlsafe(32)}).status_code)
        self.assertEqual(409, self.apply({**body, "requirementId": self.requirement()}).status_code)
        self.db.contract_previews.update_one(
            {"requirementId": ObjectId(rid)},
            {"$set": {"expiresAt": datetime(2000, 1, 1, tzinfo=timezone.utc)}},
        )
        self.assertEqual(409, self.apply(body).status_code)
        self.assertEqual(1, self.version())

    def test_changed_review_requires_new_preview(self):
        rid = self.requirement()
        for key, changed in (
            ("decision.amountDelta", 1), ("decision.dueDate", "2026-10-08"),
            ("decision.note", "수정 합의"), ("title", "삭제"), ("evidence.0.quote", "다른 요청"),
        ):
            body, _ = self.preview(rid)
            self.db.requirements.update_one({"_id": ObjectId(rid)}, {"$set": {key: changed}})
            self.assertEqual(409, self.apply(body).status_code)
        self.assertEqual(1, self.version())

    def test_same_owner_personal_and_project_contracts_are_separate(self):
        second = f"/api/projects/{self.project()}/contract"
        rid = self.requirement()
        body, _ = self.preview(rid)
        for path in (second, "/api/contract"):
            self.assertEqual(200, self.client.post(path, json=INITIAL).status_code)
            self.assertEqual(409, self.client.post(path, json=INITIAL).status_code)
            self.assertEqual(404, self.client.post(path + "/preview", json={"requirementId": rid}).status_code)
            self.assertEqual(404, self.client.post(path + "/apply", json=body).status_code)
        personal, _ = self.preview(self.requirement(personal=True), "/api/contract")
        self.assertEqual(404, self.apply(personal).status_code)
        self.assertEqual(200, self.client.post("/api/contract/apply", json=personal).status_code)
        self.assertEqual(1, self.version())
        self.assertEqual(200, self.apply(body).status_code)
        self.assertEqual(1, self.client.get(second).json()["data"]["version"])

    def test_login_and_owner_required_even_with_token(self):
        rid = self.requirement()
        body, _ = self.preview(rid)
        self.client.cookies.clear()
        self.assertEqual(401, self.apply(body).status_code)
        self.signup()
        self.assertEqual(404, self.apply(body).status_code)
        self.assertEqual(404, self.client.post(self.path + "/preview", json={"requirementId": rid}).status_code)

    def test_project_list_counts_only_unanswered_inbound_messages_in_scope(self):
        second = ObjectId(self.project())
        first = ObjectId(self.project_id)
        common = {"ownerId": self.owner, "projectId": first}
        for number, direction in ((1, "RECEIVED"), (2, "RECEIVED"), (3, "SENT")):
            message = self.db.source_messages.insert_one({
                **common, "sourceKey": str(number), "direction": direction,
                "occurredAt": datetime(2026, 8, number), "rawText": f"메시지 {number}",
            }).inserted_id
            # 첫 원문에만 발송 완료가 있다. 두 번째의 발송 표시는 다른 사용자나 프로젝트다.
            for owner, project, sent in (
                (self.owner, first, None),
                (self.owner, first, datetime.now(timezone.utc) if number == 1 else None),
                (ObjectId(), first, datetime.now(timezone.utc)),
                (self.owner, second, datetime.now(timezone.utc)),
            ):
                self.db.ticket_decisions.insert_one({
                    "ownerId": owner, "projectId": project, "sentAt": sent,
                    "sourceMessageId": message, "requestId": ObjectId(),
                })
        for status in ("active", "active", "closed"):
            self.db.client_requests.insert_one({
                **common, "sourceMessageId": ObjectId(), "ticketStatus": status,
            })
        cards = {c["projectId"]: c for c in self.client.get("/api/projects").json()["data"]}
        self.assertEqual(1, cards[str(first)]["unansweredMessageCount"])
        self.assertEqual(2, cards[str(first)]["activeTicketCount"])
        self.assertEqual("메시지 2", cards[str(first)]["lastMessage"])
        self.assertEqual(0, cards[str(second)]["unansweredMessageCount"])
        self.assertEqual("", cards[str(second)]["lastMessage"])

    def test_material_search_limits_ticket_visibility_and_centers_literal_keyword(self):
        ticket = ObjectId()
        project = ObjectId(self.project_id)
        keyword = "요청[금액]"
        for label, ticket_id, content in (
            ("공용", None, keyword),
            ("현재 티켓", ticket, "가" * 1000 + keyword),
            ("다른 티켓", ObjectId(), keyword),
            ("유사 단어", None, "요청금"),
        ):
            self.db.project_materials.insert_one({
                "ownerId": self.owner, "projectId": project, "ticketId": ticket_id,
                "fileName": label, "extractedText": content, "communicatedAt": datetime.now(timezone.utc),
            })

        async def search(ticket_id):
            tools, _ = contract_match._build_tools(self.owner, project, ticket_id)
            return await tools[1].run({"keyword": keyword})

        shared = self.client.portal.call(search, None)
        self.assertIn("공용", shared)
        self.assertNotIn("현재 티켓", shared)
        self.assertNotIn("다른 티켓", shared)
        self.assertNotIn("유사 단어", shared)
        result = self.client.portal.call(search, ticket)
        self.assertIn("현재 티켓", result)
        self.assertNotIn("다른 티켓", result)
        self.assertEqual(2, result.count(keyword))

    def test_concurrent_retries_return_one_version(self):
        body, _ = self.preview(self.requirement())
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(self.apply, [body] * 4))
        self.assertEqual([200] * 4, [r.status_code for r in responses])
        self.assertEqual(1, len({r.json()["data"]["contract"]["id"] for r in responses}))
        self.assertEqual(2, self.version())

    def test_two_changes_competing_for_same_version_need_review(self):
        bodies = [self.preview(self.requirement(title=title))[0] for title in ("필터", "정렬")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(self.apply, bodies))
        self.assertEqual([200, 409], sorted(r.status_code for r in responses))
        self.assertEqual(2, self.version())
        loser = next(body for body, response in zip(bodies, responses) if response.status_code == 409)
        self.assertEqual(409, self.apply(loser).status_code)
        fresh, _ = self.preview(loser["requirementId"])
        self.assertEqual(200, self.apply(fresh).status_code)
        self.assertEqual(3, self.version())
