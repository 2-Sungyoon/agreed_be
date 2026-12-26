"""Git 코드 탐색 서브 에이전트.

레포를 질문마다 얕게 clone해 임시 워크스페이스를 만들고, 그 안에서만 동작하는
읽기 전용 도구(list_files/read_file/grep)로 답한다. 계약 대조 에이전트와 같은
하네스(infra/llm/harness.py)를 쓴다 — 도구를 스스로 골라 확신이 설 때까지
반복 호출하는 Agentic RAG 패턴이다. 벡터 인덱스를 두지 않는 이유는 어떤
파일을 봐야 할지 미리 알 수 없어서다.

코드를 고치거나 커밋·PR을 만들지 않는다. 질문에 답하는 것까지만 한다.
"""

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

from infra.integrations.git_workspace import GitWorkspaceError, cloned_repo
from infra.llm.harness import AgentTool, run_agent
from infra.llm.prompts import GIT_EXPLORE_SYSTEM_PROMPT
from infra.llm.schemas import GitExploreResult

MAX_FILES_LISTED = 200
MAX_READ_CHARS = 6000
MAX_GREP_MATCHES = 30


MAX_FILE_BYTES = 256 * 1024
MAX_SEARCH_BYTES = 8 * 1024 * 1024
MAX_SEARCH_FILES = 1000
_PRIVATE_NAMES = {
    ".git", ".ssh", ".aws", ".npmrc", ".netrc", ".pypirc", ".docker", ".kube", ".gnupg",
    "credentials", "credentials.json", "secrets", "secrets.json", "id_rsa", "id_ed25519",
}
_PRIVATE_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".jks", ".keystore", ".tfstate")


def _allowed_name(name: str) -> bool:
    name = name.casefold()
    return (
        name not in _PRIVATE_NAMES
        and not name.startswith((".env", "credentials.", "secrets.", "service-account."))
        and not name.endswith(_PRIVATE_SUFFIXES)
    )


def _safe_path(root: str, relative: str) -> Path | None:
    """목록, 읽기, 검색 모두 동일한 작업 디렉터리 안의 일반 파일만 사용한다."""
    try:
        target = Path(root).resolve()
        path = Path(relative)
        if path.is_absolute() or "\x00" in relative:
            return None
        for part in path.parts:
            if part == ".." or not _allowed_name(part):
                return None
            target = target / part
            if target.is_symlink():
                return None
        return target
    except (OSError, ValueError):
        return None


def _files(base: Path) -> Iterator[Path]:
    for folder, directories, files in os.walk(base, followlinks=False):
        parent = Path(folder)
        directories[:] = sorted(
            name for name in directories
            if _allowed_name(name) and not (parent / name).is_symlink()
        )
        for name in sorted(files):
            path = parent / name
            if _allowed_name(name) and not path.is_symlink() and path.is_file():
                yield path


def _list_files(root: str, sub_path: str) -> str:
    base = _safe_path(root, sub_path or ".")
    if base is None or not base.is_dir():
        return "경로를 찾을 수 없습니다."
    entries: list[str] = []
    root_path = Path(root).resolve()
    for path in _files(base):
        if len(entries) >= MAX_FILES_LISTED:
            entries.append("... (생략)")
            break
        entries.append(path.relative_to(root_path).as_posix())
    return "\n".join(entries) if entries else "파일이 없습니다."


def _read_file(root: str, path: str, *, read_paths: set[str] | None = None) -> str:
    target = _safe_path(root, path)
    if target is None or not target.is_file():
        return "파일을 찾을 수 없습니다."
    try:
        with target.open("rb") as source:
            data = source.read(MAX_READ_CHARS * 4)
    except OSError:
        return "파일을 읽지 못했습니다."
    if b"\x00" in data:
        return "텍스트 파일만 읽을 수 있습니다."
    text = data.decode("utf-8", errors="replace")[:MAX_READ_CHARS]
    if text.strip() and read_paths is not None:
        read_paths.add(target.relative_to(Path(root).resolve()).as_posix())
    return text


def _grep(root: str, pattern: str) -> str:
    if not pattern.strip() or len(pattern) > 200:
        return "검색어는 1자에서 200자까지 입력해 주세요."
    root_path = Path(root).resolve()
    matches: list[str] = []
    remaining = MAX_SEARCH_BYTES
    for index, path in enumerate(_files(root_path)):
        if index >= MAX_SEARCH_FILES or remaining <= 0:
            matches.append("검색 한도에 도달했습니다.")
            break
        try:
            with path.open("rb") as source:
                data = source.read(min(remaining, MAX_FILE_BYTES))
        except OSError:
            continue
        remaining -= len(data)
        if b"\x00" in data:
            continue
        for line_no, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), start=1):
            if pattern in line:
                matches.append(f"{path.relative_to(root_path)}:{line_no}: {line.strip()[:200]}")
                if len(matches) >= MAX_GREP_MATCHES:
                    return "\n".join(matches)
    return "\n".join(matches) if matches else "검색한 구간에서 일치하는 결과가 없습니다."


def _build_tools(workspace: str, *, read_paths: set[str] | None = None) -> list[AgentTool]:
    async def list_files_tool(arguments: dict) -> str:
        return await asyncio.to_thread(_list_files, workspace, str(arguments.get("path", ".")))

    async def read_file_tool(arguments: dict) -> str:
        return await asyncio.to_thread(_read_file, workspace, str(arguments.get("path", "")), read_paths=read_paths)

    async def grep_tool(arguments: dict) -> str:
        return await asyncio.to_thread(_grep, workspace, str(arguments.get("pattern", "")))

    return [
        AgentTool(
            name="list_files",
            description="워크스페이스의 파일 목록을 본다. path를 생략하면 루트부터 본다.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {"path": {"type": "string", "maxLength": 512, "description": "하위 디렉토리 상대 경로"}},
            },
            run=list_files_tool,
        ),
        AgentTool(
            name="read_file",
            description="파일 하나의 내용을 읽는다.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {"path": {"type": "string", "maxLength": 512, "description": "레포 루트 기준 상대 경로"}},
                "required": ["path"],
            },
            run=read_file_tool,
        ),
        AgentTool(
            name="grep",
            description="텍스트 파일에서 입력 문자열과 정확히 일치하는 구간을 찾는다.",
            parameters={
                "type": "object",
                "additionalProperties": False,
                "properties": {"pattern": {"type": "string", "maxLength": 200, "description": "검색할 문자열"}},
                "required": ["pattern"],
            },
            run=grep_tool,
        ),
    ]


async def ask_repository(
    *, repo_full_name: str, question: str, token: str | None = None
) -> str:
    """레포에서 질문에 답한다. 클론·탐색·정리를 한 호출 안에서 마친다."""
    try:
        async with cloned_repo(repo_full_name, token) as workspace:
            result = await run_agent(
                system_prompt=GIT_EXPLORE_SYSTEM_PROMPT,
                task=f"저장소: {repo_full_name}\n질문: {question}",
                tools=_build_tools(workspace),
                schema=GitExploreResult,
            )
    except GitWorkspaceError as error:
        return str(error)

    if result is None:
        return "저장소에서 답을 찾지 못했습니다."
    return result.answer
