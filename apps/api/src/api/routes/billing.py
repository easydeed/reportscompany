"""LR-014 checkout/management; blocking DB/provider work stays off the event loop."""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from .reports import require_account_id
from ..services import billing_purchase

router = APIRouter(prefix='/v1/billing', tags=['billing'])


class CheckoutRequest(BaseModel):
    plan_slug: str


class CheckoutResponse(BaseModel):
    url: str


@router.post('/checkout', response_model=CheckoutResponse)
def create_checkout_session(body: CheckoutRequest, request: Request,
                            account_id: str = Depends(require_account_id)):
    return billing_purchase.checkout(account_id, body.plan_slug)


@router.get('/portal', response_model=CheckoutResponse)
def create_portal_session(request: Request, account_id: str = Depends(require_account_id)):
    return billing_purchase.portal(account_id)
