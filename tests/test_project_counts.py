from datetime import datetime
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from app.api.projects import _project_cards


class ProjectCardCountTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.projects = [SimpleNamespace(id=n, clientEmail=None) for n in range(30)]
        self.queries = []
        for model, rows in (
            ("ClientRequest", [{"_id": 1, "active": 2}]),
            ("ProjectSourceLink", [{"_id": 1, "repo": "sample/project"}]),
            ("SourceMessage", [{"_id": 1, "unanswered": 5, "last": " 확인 ", "occurred": datetime(2026, 8, 26)}]),
        ):
            aggregate = self.enterContext(patch(f"app.api.projects.{model}.aggregate"))
            aggregate.return_value.to_list = AsyncMock(return_value=rows)
            self.queries.append(aggregate)
        self.enterContext(patch(
            "app.api.projects.public_project",
            side_effect=lambda p, count: {"id": p.id, "updatedAt": "최근 변경", "unansweredRequestCount": count},
        ))

    async def test_empty_list_skips_aggregations(self):
        self.assertEqual([], await _project_cards([], "owner"))
        for query in self.queries:
            query.assert_not_called()

    async def test_thirty_projects_use_three_scoped_aggregations_in_input_order(self):
        cards = await _project_cards(self.projects, "owner")
        self.assertEqual(list(range(30)), [c["id"] for c in cards])
        for query in self.queries:
            query.assert_called_once()
            match = query.call_args.args[0][0]["$match"]
            self.assertEqual("owner", match["ownerId"])
            self.assertEqual(list(range(30)), match["projectId"]["$in"])

    async def test_counts_and_latest_inbound_message(self):
        card = (await _project_cards(self.projects, "owner"))[1]
        self.assertEqual(2, card["activeTicketCount"])
        self.assertEqual(2, card["unansweredRequestCount"])
        self.assertEqual(5, card["unansweredMessageCount"])
        self.assertEqual("확인", card["lastMessage"])
        self.assertEqual("2026-08-26T00:00:00Z", card["lastMessageAt"])
        self.assertEqual("sample/project", card["githubRepo"])

    async def test_no_data_uses_updated_at_and_zero_counts(self):
        card = (await _project_cards(self.projects, "owner"))[0]
        self.assertEqual(0, card["activeTicketCount"])
        self.assertEqual(0, card["unansweredMessageCount"])
        self.assertEqual("최근 변경", card["lastMessageAt"])
        self.assertEqual("", card["lastMessage"])
        self.assertIsNone(card["githubRepo"])
