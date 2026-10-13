import os
from decimal import Decimal
from typing import Optional

from dotenv import load_dotenv

from fastapi import (
    APIRouter,
    HTTPException,
)

from pydantic import BaseModel

from sqlalchemy import create_engine

from app.pos_service import (
    list_tables,
    list_menu,
    open_sale,
    add_order_item,
    confirm_order,
    set_order_item_status,
    cancel_order,
    get_order_detail,
    get_session_bill,
    pay_session,
)


load_dotenv(
    "/opt/thip/.env"
)

DATABASE_URL = os.environ[
    "DATABASE_URL"
]

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
)

router = APIRouter(
    prefix="/api/v1/pos",
    tags=["POS"],
)


class OpenSessionRequest(BaseModel):
    actor_user_id: int
    branch_id: int
    table_id: Optional[int] = None
    takeaway: bool = False
    note: Optional[str] = None


class OptionRequest(BaseModel):
    option_id: int
    quantity: Decimal = Decimal("1")


class AddItemRequest(BaseModel):
    actor_user_id: int
    product_id: int
    quantity: Decimal
    variant_id: Optional[int] = None
    options: list[OptionRequest] = []
    note: Optional[str] = None


class ConfirmOrderRequest(BaseModel):
    actor_user_id: int
    warehouse_id: int


class ItemStatusRequest(BaseModel):
    actor_user_id: int
    target_status: str
    note: Optional[str] = None


class PaymentRequest(BaseModel):
    actor_user_id: int
    method: str
    amount: Decimal
    request_id: str
    reference: Optional[str] = None


class CancelOrderRequest(BaseModel):
    actor_user_id: int
    note: Optional[str] = None


def _execute(fn):
    try:
        with engine.begin() as conn:
            return fn(conn)

    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail=str(exc),
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )


@router.get("/tables")
def api_pos_tables(
    branch_id: int,
    actor_user_id: int,
):
    data = _execute(
        lambda conn:
            list_tables(
                conn,
                actor_user_id=
                    actor_user_id,
                branch_id=
                    branch_id,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.get("/menu")
def api_pos_menu(
    branch_id: int,
    actor_user_id: int,
):
    data = _execute(
        lambda conn:
            list_menu(
                conn,
                actor_user_id=
                    actor_user_id,
                branch_id=
                    branch_id,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.post("/sessions/open")
def api_pos_open_session(
    payload: OpenSessionRequest,
):
    data = _execute(
        lambda conn:
            open_sale(
                conn,
                actor_user_id=
                    payload.actor_user_id,
                branch_id=
                    payload.branch_id,
                table_id=
                    payload.table_id,
                takeaway=
                    payload.takeaway,
                note=
                    payload.note,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.get("/sessions/{session_id}")
def api_pos_session(
    session_id: int,
    actor_user_id: int,
):
    data = _execute(
        lambda conn:
            get_session_bill(
                conn,
                actor_user_id=
                    actor_user_id,
                session_id=
                    session_id,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.post("/orders/{order_id}/items")
def api_pos_add_item(
    order_id: int,
    payload: AddItemRequest,
):
    data = _execute(
        lambda conn:
            add_order_item(
                conn,
                actor_user_id=
                    payload.actor_user_id,
                order_id=
                    order_id,
                product_id=
                    payload.product_id,
                quantity=
                    payload.quantity,
                variant_id=
                    payload.variant_id,
                options=[
                    x.model_dump()
                    for x in payload.options
                ],
                note=
                    payload.note,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.post("/orders/{order_id}/confirm")
def api_pos_confirm_order(
    order_id: int,
    payload: ConfirmOrderRequest,
):
    data = _execute(
        lambda conn:
            confirm_order(
                conn,
                actor_user_id=
                    payload.actor_user_id,
                order_id=
                    order_id,
                warehouse_id=
                    payload.warehouse_id,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.get("/orders/{order_id}")
def api_pos_order(
    order_id: int,
    actor_user_id: int,
):
    data = _execute(
        lambda conn:
            get_order_detail(
                conn,
                actor_user_id=
                    actor_user_id,
                order_id=
                    order_id,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.post("/items/{order_item_id}/status")
def api_pos_item_status(
    order_item_id: int,
    payload: ItemStatusRequest,
):
    data = _execute(
        lambda conn:
            set_order_item_status(
                conn,
                actor_user_id=
                    payload.actor_user_id,
                order_item_id=
                    order_item_id,
                target_status=
                    payload.target_status,
                note=
                    payload.note,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.post("/orders/{order_id}/cancel")
def api_pos_cancel_order(
    order_id: int,
    payload: CancelOrderRequest,
):
    data = _execute(
        lambda conn:
            cancel_order(
                conn,
                actor_user_id=
                    payload.actor_user_id,
                order_id=
                    order_id,
                note=
                    payload.note,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }


@router.post("/sessions/{session_id}/payments")
def api_pos_payment(
    session_id: int,
    payload: PaymentRequest,
):
    data = _execute(
        lambda conn:
            pay_session(
                conn,
                actor_user_id=
                    payload.actor_user_id,
                session_id=
                    session_id,
                method=
                    payload.method,
                amount=
                    payload.amount,
                request_id=
                    payload.request_id,
                reference=
                    payload.reference,
            )
    )

    return {
        "status": "ok",
        "data": data,
    }
