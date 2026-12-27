"""개인 계약 조회·등록과 승인."""

from fastapi import APIRouter, Depends
from pymongo.errors import DuplicateKeyError

from app.auth import get_current_user
from app.contract_review import ApplyRequest, ContractReview, PreviewRequest
from app.public_data import public_contract
from app.response import fail, ok
from core.domain import ContractState
from models import Contract
from models.user import User

router = APIRouter(tags=["contract"])


@router.get("/contract")
async def get_contract(current_user: User | None = Depends(get_current_user)):
    if current_user is None:
        return fail("로그인이 필요합니다.", 401)

    contract = await ContractReview(current_user.id).current()
    if contract is None:
        return fail("등록된 계약이 없습니다. 최초 계약을 먼저 등록해 주세요.", 404)
    return ok(public_contract(contract))


@router.post("/contract")
async def create_contract(
    body: ContractState,
    current_user: User | None = Depends(get_current_user),
):
    """최초 계약 등록. 시연 세팅용이다."""
    if current_user is None:
        return fail("로그인이 필요합니다.", 401)
    if await ContractReview(current_user.id).current() is not None:
        return fail("이미 등록된 계약이 있습니다.", 409)
    if body.version != 1 or body.appliedRequirementId is not None:
        return fail("최초 계약은 1버전으로 등록해 주세요.")

    contract = Contract(**body.model_dump(), ownerId=current_user.id)
    try:
        await contract.insert()
    except DuplicateKeyError:
        return fail("이미 등록된 계약이 있습니다.", 409)
    return ok(public_contract(contract))


@router.post("/contract/preview")
async def preview(
    body: PreviewRequest,
    current_user: User | None = Depends(get_current_user),
):
    if current_user is None:
        return fail("로그인이 필요합니다.", 401)
    return await ContractReview(current_user.id).review(body)


@router.post("/contract/apply")
async def apply(
    body: ApplyRequest,
    current_user: User | None = Depends(get_current_user),
):
    if current_user is None:
        return fail("로그인이 필요합니다.", 401)
    return await ContractReview(current_user.id).review(body)
