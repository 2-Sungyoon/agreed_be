import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.domain import Evidence, Utterance
from core.grounding import is_grounded
from core.project_data import DevelopmentStatus
from infra.llm import solution
from infra.llm.schemas import ContractMatchResult, DevelopmentStatusResult
from infra.llm.subagents import contract_match, dev_status


QUOTE = '계약 범위에는 회원 관리 화면이 포함됩니다.'
IN_SCOPE = 'IN_SCOPE_ACTION_REQUIRED'
EXTRA = 'EXTRA_REQUEST'
REVIEW = contract_match.FALLBACK_DECISION


class ContractEvidenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_outside_scope_requires_full_current_contract_and_its_quote(self):
        result = ContractMatchResult(decision=EXTRA, documentId='contract', documentQuote=QUOTE)
        evidence = contract_match.ContractEvidence(shown={'contract': [QUOTE]}, contract_id='contract')
        for state in ('not_read', 'missing', 'failed', 'partial'):
            with self.subTest(state=state):
                evidence.contract_state = state
                self.assertEqual(contract_match._verify(result, evidence).decision, REVIEW)
        evidence.contract_state = 'read'
        self.assertEqual(contract_match._verify(result, evidence).decision, EXTRA)
        self.assertEqual(contract_match._verify(result.model_copy(update={'documentQuote': ''}), evidence).decision, REVIEW)

    async def test_material_validation_uses_only_returned_excerpt(self):
        hidden = '본문 발췌 뒤에만 있는 계약 문장입니다.'
        material = SimpleNamespace(id='material', fileName='자료', documentType=None,
                                   extractedText=QUOTE + '가' * 650 + hidden)
        with patch.object(contract_match, 'ProjectMaterial') as store:
            store.find.return_value.sort.return_value.limit.return_value.to_list = AsyncMock(return_value=[material])
            tools, evidence = contract_match._build_tools(None, None)
            output = await tools[1].run({'keyword': ''})
        self.assertNotIn(hidden, output)
        def verdict(quote):
            original = ContractMatchResult(decision=IN_SCOPE, documentId='material', documentQuote=quote)
            return contract_match._verify(original, evidence).decision
        self.assertEqual(verdict(QUOTE), IN_SCOPE)
        self.assertEqual(verdict(hidden), REVIEW)
        self.assertEqual(verdict('계약'), REVIEW)

    def test_evidence_cannot_cross_separate_excerpts(self):
        evidence = contract_match.ContractEvidence(shown={"doc": ["첫 번째 조항", "두 번째 조항"]})
        result = ContractMatchResult(
            decision=IN_SCOPE, documentId="doc", documentQuote="첫 번째 조항 두 번째 조항"
        )
        self.assertEqual(REVIEW, contract_match._verify(result, evidence).decision)

    def test_empty_normalized_utterance_quote_is_rejected(self):
        source = Utterance(index=0, channel="이메일", speaker="고객", text="신규 요청입니다.")
        self.assertFalse(is_grounded([source], Evidence(utteranceIndex=0, quote="  ' ' ")))

    async def test_long_contract_read_remains_partial(self):
        with patch.object(contract_match, '_current_contract', AsyncMock(return_value=SimpleNamespace(
                id='contract', version=1, dueDate=None, amount=0, scope=[QUOTE + '가' * 5000]))):
            tools, evidence = contract_match._build_tools(None, None)
            output = await tools[0].run({})
        self.assertLessEqual(len(output), contract_match.DEFAULT_AGENT_POLICY.max_tool_result_chars)
        self.assertEqual(evidence.contract_state, 'partial')

    async def test_missing_and_failed_lookups_give_different_next_actions(self):
        async def model_after_read(**kwargs):
            try:
                await kwargs['tools'][0].run({})
            except OSError:
                pass
            return None

        async def review(contract):
            with patch.object(contract_match, '_current_contract', contract), patch.object(
                    contract_match, 'run_agent', model_after_read):
                return await contract_match.match_against_contract(
                    owner_id=None, project_id=None, summary_title='회원 관리', request_quote='', raw_text='',
                )

        missing = await review(AsyncMock(return_value=None))
        failed = await review(AsyncMock(side_effect=OSError))
        self.assertEqual(missing.decision, REVIEW)
        self.assertEqual(failed.decision, REVIEW)
        self.assertIn('등록', missing.reason)
        self.assertIn('다시 시도', failed.reason)


class DevelopmentEvidenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_files_actually_read_support_development_status(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'actual.py').write_text('confirmed_revision = 3', encoding='utf-8')

            @asynccontextmanager
            async def workspace(*_args):
                yield folder

            async def analyze(**kwargs):
                await kwargs['tools'][1].run({'path': './actual.py'})
                return DevelopmentStatusResult(currentState='구현됨', relatedPaths=['actual.py', 'unread.py'])

            with patch.object(dev_status, '_repo_for_project', AsyncMock(return_value=('sample/work', None))), \
                 patch.object(dev_status, 'has_api_key', return_value=True), \
                 patch.object(dev_status, 'cloned_repo', workspace), \
                 patch.object(dev_status, 'run_agent', analyze):
                result = await dev_status.build_development_status(owner_id=None, project_id=None, summary_title='확인')
        self.assertEqual(result.lookupStatus, 'confirmed')
        self.assertEqual(result.relatedPaths, ['actual.py'])

    async def test_review_keeps_reason_and_does_not_create_an_unsupported_reply(self):
        with patch.object(solution, 'match_against_contract', AsyncMock(return_value=ContractMatchResult(
                decision=REVIEW, reason='계약 조회를 다시 시도해 주세요.'))), \
             patch.object(solution, 'build_development_status', AsyncMock(return_value=DevelopmentStatus.unavailable(
                'lookup_failed', '연결된 저장소를 읽지 못했습니다.'))), \
             patch.object(solution, 'run_json', AsyncMock()) as synthesis:
            result = await solution.build_solution(owner_id=None, project_id=None, summary_title='확인')
        synthesis.assert_not_awaited()
        self.assertEqual(result.scopeDecision, REVIEW)
        self.assertEqual(result.developmentStatus.lookupStatus, 'lookup_failed')
        self.assertIn('읽지 못했습니다', result.feasibility.reason)
        self.assertIn('다시 시도', result.adviceReason)
        self.assertEqual(result.replyDraft, '')
