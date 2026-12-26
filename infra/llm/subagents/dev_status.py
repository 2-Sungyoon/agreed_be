"""개발 현황 확인 에이전트.

연결된 저장소를 읽기 전용으로 clone해 "이 요청이 건드릴 기능이 지금 어디까지
되어 있는가"를 구조화해 돌려준다. `/git/ask`가 자유 질문에 문장으로 답하는
반면, 여기는 솔루션 파이프라인이 쓸 수 있게 필드로 답한다.

도구는 git_explore와 같은 것을 쓴다(list_files/read_file/grep). 프롬프트와
출력 스키마만 다르다. 도구를 두 벌 만들면 경로 escape 방어도 두 벌이 된다.
"""

from pathlib import PurePosixPath

from beanie import PydanticObjectId

from core.project_data import DevelopmentStatus
from infra.integrations.git_workspace import cloned_repo
from infra.llm.client import has_api_key
from infra.llm.harness import run_agent
from infra.llm.prompts import DEVELOPMENT_STATUS_SYSTEM_PROMPT
from infra.llm.schemas import DevelopmentStatusResult
from infra.llm.subagents.git_explore import _build_tools
from infra.security.provider_tokens import (
    TokenEncryptionError, decrypt_provider_token,
)
from models.integration import IntegrationConnection
from models.source_link import ProjectSourceLink


async def _repo_for_project(
    owner_id: PydanticObjectId, project_id: PydanticObjectId
) -> tuple[str | None, str | None]:
    """프로젝트에 연결된 저장소와, 그 소유자의 GitHub 토큰을 찾는다."""
    link = await ProjectSourceLink.find_one(
        ProjectSourceLink.ownerId == owner_id,
        ProjectSourceLink.projectId == project_id,
        ProjectSourceLink.sourceChannel == "GITHUB",
    )
    if link is None or not link.repoFullName:
        return None, None

    # 사용자가 등록한 PAT를 먼저 쓰고 없으면 서버 기본 토큰으로 떨어진다.
    connection = (
        await IntegrationConnection.find(
            IntegrationConnection.ownerId == str(owner_id),
            IntegrationConnection.provider == "github",
        )
        .sort(-IntegrationConnection.updatedAt)
        .first_or_none()
    )
    if connection is None:
        return link.repoFullName, None
    try:
        token = decrypt_provider_token(connection.accessTokenEncrypted)
    except TokenEncryptionError:
        return link.repoFullName, None
    return link.repoFullName, token


async def build_development_status(
    *,
    owner_id: PydanticObjectId,
    project_id: PydanticObjectId,
    summary_title: str,
    requirement: str = "",
) -> DevelopmentStatus:
    """저장소 미연결, 조회 실패, 근거 부족을 구분해 후속 단계에 전달한다."""

    try:
        repo, token = await _repo_for_project(owner_id, project_id)
    except Exception:
        return DevelopmentStatus.unavailable('lookup_failed', '저장소 연결 정보를 조회하지 못했습니다.')
    if repo is None:
        return DevelopmentStatus.unavailable('not_linked', '연결된 저장소가 없습니다.')
    if not has_api_key():
        return DevelopmentStatus.unavailable('lookup_failed', '개발 현황 분석을 실행할 수 없습니다.')

    task = (
        f"## 클라이언트 요청\n{summary_title}\n"
        f"{requirement}\n\n"
        f"저장소: {repo}\n"
        "이 요청이 건드릴 기능이 지금 어디까지 구현되어 있는지 확인해라. "
        "근거 파일은 read_file로 직접 읽은 뒤 relatedPaths에 넣어라."
    )

    read_paths: set[str] = set()
    try:
        async with cloned_repo(repo, token) as workspace:
            result = await run_agent(
                system_prompt=DEVELOPMENT_STATUS_SYSTEM_PROMPT,
                task=task,
                tools=_build_tools(workspace, read_paths=read_paths),
                schema=DevelopmentStatusResult,
            )
    except Exception:
        return DevelopmentStatus.unavailable('lookup_failed', '연결된 저장소의 개발 현황을 조회하지 못했습니다.')

    if result is None:
        return DevelopmentStatus.unavailable('lookup_failed', '개발 현황 분석을 완료하지 못했습니다.')
    related_paths = list(dict.fromkeys(
        str(PurePosixPath(path.strip())) for path in result.relatedPaths
        if str(PurePosixPath(path.strip())) in read_paths
    ))
    if not result.currentState.strip() or not related_paths:
        return DevelopmentStatus.unavailable('insufficient', '저장소를 조회했지만 구현 상태를 확인할 파일 근거가 부족합니다.')
    return DevelopmentStatus(
        lookupStatus='confirmed',
        targetFeature=result.targetFeature,
        currentState=result.currentState,
        relatedPaths=related_paths,
        relatedRefs=result.relatedRefs,
    )
