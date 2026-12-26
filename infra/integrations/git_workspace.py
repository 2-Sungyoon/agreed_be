"""사용자별 GitHub 접근 권한으로 요청 하나에만 쓸 저장소를 가져온다."""

import asyncio
import base64
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

CLONE_TIMEOUT_SECONDS = 25
_REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")


class GitWorkspaceError(Exception):
    """사용자가 그대로 읽을 수 있는 문장만 담는다."""


def valid_repository_name(value: str) -> bool:
    return bool(_REPO_NAME.fullmatch(value)) and value.split("/")[1] not in {".", ".."}


def _clone_environment(token: str | None, home: str) -> dict[str, str]:
    # 서버의 계정 설정, credential helper, 다른 서비스의 환경변수는 상속하지 않는다.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": home,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    if token:
        encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env["AGREED_GIT_AUTH"] = f"Authorization: Basic {encoded}"
    return env


@asynccontextmanager
async def cloned_repo(repo_full_name: str, token: str | None = None) -> AsyncIterator[str]:
    """Git 명령 인자와 저장소의 origin URL에 자격증명을 남기지 않는다."""
    if not valid_repository_name(repo_full_name):
        raise GitWorkspaceError("저장소 이름을 owner/repo 형식으로 확인해 주세요.")
    workspace = tempfile.mkdtemp(prefix="agreed-git-")
    try:
        command = ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false"]
        if token:
            command.append("--config-env=http.https://github.com/.extraHeader=AGREED_GIT_AUTH")
        process = await asyncio.create_subprocess_exec(
            *command, "clone", "--depth", "1", "--quiet", "--",
            f"https://github.com/{repo_full_name}.git", workspace,
            env=_clone_environment(token, workspace),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=CLONE_TIMEOUT_SECONDS)
        except (TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise GitWorkspaceError("저장소를 가져오는 데 시간이 너무 걸립니다.") from None
        if process.returncode != 0:
            raise GitWorkspaceError(
                "저장소를 가져오지 못했습니다. 이름(owner/repo)과 접근 권한을 확인해 주세요."
            )
        yield workspace
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
