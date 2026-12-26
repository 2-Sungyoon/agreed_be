import os
from contextlib import asynccontextmanager

from beanie import init_beanie
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pymongo import AsyncMongoClient
from pymongo.errors import OperationFailure

from app.api import (
    analyze, auth, contract, email, github, projects, requirement_analysis, requirements, slack,
    tickets,
)
from app.auth import SESSION_COOKIE_NAME
from app.openapi import API_DESCRIPTION, OPENAPI_TAGS, configure_openapi
from app.response import fail, ok
from models import Contract, DOCUMENT_MODELS

load_dotenv()

MONGODB_URL = os.environ.get("MONGODB_URL", "mongodb://localhost:27017")
MONGODB_DB = os.environ.get("MONGODB_DB", "agreed")
FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "http://localhost:3000")
FRONTEND_ORIGIN = FRONTEND_ORIGIN.rstrip("/")
CORS_ORIGINS = list(
    dict.fromkeys(
        [
            FRONTEND_ORIGIN,
            *(
                origin.strip().rstrip("/")
                for origin in os.environ.get("CORS_ORIGINS", "").split(",")
                if origin.strip()
            ),
        ]
    )
)
if "*" in CORS_ORIGINS:
    raise RuntimeError("쿠키 인증을 사용하므로 CORS origin에 *를 쓸 수 없습니다.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    """init_beanie가 반드시 먼저 돌아야 한다.

    Beanie Document는 init_beanie 전에는 인스턴스 생성조차 되지 않고
    CollectionWasNotInitialized를 던진다. 모듈을 불러오는 시점에 Document를
    만드는 코드(예: 전역 목 데이터)를 두면 앱이 아예 뜨지 않는다.
    """
    # 서버 선택 타임아웃을 짧게 둔다. 기본값(30초)이면 MongoDB가 안 떠 있을 때
    # 기동 중에 아무 메시지 없이 멈춰 있는 것처럼 보인다.
    client = AsyncMongoClient(MONGODB_URL, serverSelectionTimeoutMS=3000)
    try:
        database = client[MONGODB_DB]
        # 새 고유 인덱스 생성에 성공한 뒤 기존의 더 넓은 제약만 해제한다.
        await init_beanie(database=database, document_models=DOCUMENT_MODELS)
        contracts = database[Contract.Settings.name]
        existing_indexes = await (await contracts.list_indexes()).to_list()
        legacy_indexes = {
            "ownerId_1_version_1": ("ownerId", "version"),
            "ownerId_1_appliedRequirementId_1": ("ownerId", "appliedRequirementId"),
        }
        for index in existing_indexes:
            key = tuple(index["key"])
            if not index.get("unique") or legacy_indexes.get(index["name"]) != key:
                continue
            if "projectId" in index.get("partialFilterExpression", {}):
                continue
            try:
                await contracts.drop_index(index["name"])
            except OperationFailure as error:
                if error.code != 27:  # 다른 서버가 먼저 정리한 경우만 허용한다.
                    raise
    except Exception as error:
        # Atlas URI에는 비밀번호가 포함될 수 있으므로 연결 문자열을 로그에 쓰지 않는다.
        raise RuntimeError(
            "MongoDB에 연결하지 못했습니다. 연결 정보와 서버 상태를 확인해 주세요."
        ) from error
    yield
    await client.close()


app = FastAPI(
    title="Agreed API",
    description=API_DESCRIPTION,
    version="0.2.0",
    lifespan=lifespan,
    openapi_tags=OPENAPI_TAGS,
    servers=[
        {"url": "/", "description": "현재 FastAPI 서버"},
        {"url": "http://localhost:8000", "description": "로컬"},
    ],
)

# 프론트엔드(3000)와 API(8000)가 다른 출처라 CORS가 없으면 브라우저가 전부 막는다.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def request_validation_error(_: Request, __: RequestValidationError):
    # FastAPI 기본 detail은 요청 input 전체를 포함할 수 있어 비밀번호를 반사한다.
    return fail("입력값 형식을 확인해 주세요.", 422)


@app.middleware("http")
async def reject_cross_origin_cookie_writes(request: Request, call_next):
    """SameSite=None 배포에서도 다른 사이트의 cookie-auth 변경 요청을 막는다."""

    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.cookies.get(
        SESSION_COOKIE_NAME
    ):
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") not in CORS_ORIGINS:
            return fail("허용되지 않은 출처의 요청입니다.", 403)
    return await call_next(request)

app.include_router(auth.router, prefix="/api")
app.include_router(analyze.router, prefix="/api")
app.include_router(contract.router, prefix="/api")
app.include_router(projects.router, prefix="/api")
app.include_router(tickets.router, prefix="/api")
app.include_router(requirement_analysis.router, prefix="/api")
app.include_router(email.router, prefix="/api")
app.include_router(github.router, prefix="/api")
app.include_router(requirements.router, prefix="/api")
app.include_router(slack.router, prefix="/api")


@app.get("/api/health")
async def health():
    """배포가 살아 있는지 확인하는 용도다. 도메인 로직을 여기에 넣지 않는다."""
    return ok({"status": "up"})


configure_openapi(app)
