from fastapi import File, Form, UploadFile
import html
import os

from decimal import Decimal
from typing import Optional

from dotenv import load_dotenv

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)

from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
)

from pydantic import (
    BaseModel,
    Field,
)

from sqlalchemy import (
    create_engine,
    text,
)

from app.pos_service import (
    list_tables,
    list_menu,
    add_order_item,
    confirm_order,
    set_order_item_status,
    get_order_detail,
    get_session_bill,
)

from app.web_auth import (
    login_user,
    authenticate_session,
    revoke_token,
    user_access_profile,
    require_branch_access,
)

import app.pos_ops_v3 as ops
import app.ai_data_entry_v1 as ai_entry
import app.ai_recipe_prep_v18 as ai_recipe_prep
import app.menu_manager_v2 as menu_v2
import app.payment_print_v1 as pp
import app.crm_v1 as crm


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
    tags=["WEB POS"]
)

COOKIE_NAME = "thip_session"

COOKIE_SECURE = (
    os.getenv(
        "THIP_WEB_COOKIE_SECURE",
        "1",
    )
    != "0"
)

CLIENT_HEADER = "web-pos-v1"


# ======================================================================
# MODELS
# ======================================================================

class LoginRequest(BaseModel):
    identifier: str
    pin: str


class OpenSaleRequest(BaseModel):
    branch_id: int
    table_id: Optional[int] = None
    takeaway: bool = False
    note: Optional[str] = None


class OptionRequest(BaseModel):
    option_id: int
    quantity: Decimal = Decimal("1")


class AddItemRequest(BaseModel):
    product_id: int
    quantity: Decimal
    variant_id: Optional[int] = None

    options: list[OptionRequest] = Field(
        default_factory=list
    )

    note: Optional[str] = None


class QuantityRequest(BaseModel):
    quantity: Decimal


class StatusRequest(BaseModel):
    target_status: str
    note: Optional[str] = None


class CancelRequest(BaseModel):
    note: Optional[str] = None


class PaymentRequest(BaseModel):
    method: str
    amount: Decimal
    request_id: str
    reference: Optional[str] = None


class DiscountRequest(BaseModel):
    discount_type: str
    discount_value: Decimal
    reason: str


class RefundRequest(BaseModel):
    refund_type: str
    amount: Optional[Decimal] = None
    reason: str
    request_id: str


class ShiftOpenRequest(BaseModel):
    branch_id: int
    opening_cash: Decimal


class ShiftCloseRequest(BaseModel):
    branch_id: int
    actual_cash: Decimal
    note: Optional[str] = None


class AreaCreateRequest(BaseModel):
    branch_id: int
    name: str


class TableCreateRequest(BaseModel):
    branch_id: int
    name: str
    code: str
    area_id: Optional[int] = None
    capacity: Optional[int] = None


class TableUpdateRequest(BaseModel):
    branch_id: int
    name: Optional[str] = None
    status: Optional[str] = None


class CategoryCreateRequest(BaseModel):
    branch_id: int
    name: str


class ProductCreateRequest(BaseModel):
    branch_id: int
    name: str
    base_price: Decimal
    category_id: Optional[int] = None
    sku: Optional[str] = None
    production_station: Optional[str] = None


class ProductUpdateRequest(BaseModel):
    branch_id: int
    base_price: Optional[Decimal] = None
    is_active: Optional[bool] = None


class VariantCreateRequest(BaseModel):
    branch_id: int
    name: str
    price_delta: Decimal = Decimal("0")


class OptionGroupCreateRequest(BaseModel):
    branch_id: int
    name: str
    min_select: int = 0
    max_select: int = 1


class OptionCreateRequest(BaseModel):
    branch_id: int
    name: str
    price_delta: Decimal = Decimal("0")


# ======================================================================
# HELPERS
# ======================================================================

def _client_guard(
    request: Request,
):
    if (
        request.headers.get(
            "x-thip-client"
        )
        != CLIENT_HEADER
    ):
        raise HTTPException(
            status_code=403,
            detail=
                "Invalid web client.",
        )


def _auth(
    conn,
    request: Request,
):
    token = request.cookies.get(
        COOKIE_NAME
    )

    user = authenticate_session(
        conn,
        token=
            token,
    )

    if not user:
        raise HTTPException(
            status_code=401,
            detail=
                "Chưa đăng nhập.",
        )

    return user


def _permission_error(exc):
    raise HTTPException(
        status_code=403,
        detail=str(exc),
    )


def _value_error(exc):
    raise HTTPException(
        status_code=409,
        detail=str(exc),
    )


def _default_warehouse(
    conn,
    *,
    branch_id: int,
):
    warehouse_id = conn.execute(
        text("""
            SELECT id
            FROM warehouses
            WHERE branch_id=:branch_id
            ORDER BY id
            LIMIT 1
        """),
        {
            "branch_id":
                branch_id,
        },
    ).scalar_one_or_none()

    if warehouse_id is None:
        raise ValueError(
            "Chi nhánh chưa có kho."
        )

    return int(
        warehouse_id
    )


# ======================================================================
# PAGE
# ======================================================================

@router.get("/pos")
@router.get("/pos/")
def web_pos_page():
    return FileResponse(
        "/opt/thip/web/pos/index.html"
    )


# THIP_POS_MINI_V1: Telegram Mini App (dùng chung API webpos)
@router.get("/pos/mini")
@router.get("/pos/mini/")
def web_pos_mini_page():
    return FileResponse(
        "/opt/thip/web/pos-mini/index.html",
        headers={"Cache-Control": "no-cache"},
    )


# ======================================================================
# AUTH
# ======================================================================

@router.post(
    "/api/v1/web-auth/login"
)
def web_login(
    payload: LoginRequest,
    request: Request,
):
    _client_guard(
        request
    )

    with engine.connect() as conn:

        try:
            result = login_user(
                conn,
                identifier=
                    payload.identifier,
                pin=
                    payload.pin,
                user_agent=
                    request.headers.get(
                        "user-agent"
                    ),
                ip_address=
                    (
                        request.client.host
                        if request.client
                        else None
                    ),
            )

        except PermissionError as exc:

            conn.commit()

            raise HTTPException(
                status_code=401,
                detail=str(exc),
            )

        except Exception:

            conn.rollback()
            raise

        else:
            conn.commit()

    response = JSONResponse({
        "status":
            "ok",

        "user_id":
            result["user_id"],

        "full_name":
            result["full_name"],

        "employee_code":
            result[
                "employee_code"
            ],
    })

    response.set_cookie(
        key=
            COOKIE_NAME,

        value=
            result["token"],

        max_age=
            result[
                "expires_hours"
            ]
            * 3600,

        httponly=True,

        secure=
            COOKIE_SECURE,

        samesite="strict",

        path="/",
    )

    return response


@router.post(
    "/api/v1/web-auth/logout"
)
def web_logout(
    request: Request,
):
    _client_guard(
        request
    )

    token = request.cookies.get(
        COOKIE_NAME
    )

    if token:

        with engine.begin() as conn:
            revoke_token(
                conn,
                token=token,
            )

    response = JSONResponse({
        "status":
            "ok",
    })

    response.delete_cookie(
        key=
            COOKIE_NAME,
        path="/",
    )

    return response


@router.get(
    "/api/v1/web-auth/me"
)
def web_me(
    request: Request,
):
    with engine.begin() as conn:

        user = _auth(
            conn,
            request,
        )

        profile = user_access_profile(
            conn,
            user_id=
                user["user_id"],
        )

    return {
        "status":
            "ok",

        "user": {
            "id":
                user["user_id"],

            "full_name":
                user["full_name"],

            "employee_code":
                user[
                    "employee_code"
                ],

            "phone":
                user["phone"],
        },

        **profile,
    }


# ======================================================================
# CORE POS
# ======================================================================

@router.get(
    "/api/v1/webpos/tables"
)
def web_tables(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            require_branch_access(
                conn,
                user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

            data = list_tables(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.get(
    "/api/v1/webpos/menu"
)
def web_menu(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            require_branch_access(
                conn,
                user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

            data = list_menu(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.get(
    "/api/v1/webpos/products/{product_id}/choices"
)
def web_product_choices(
    product_id: int,
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.product_choices(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
                product_id=
                    product_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.get(
    "/api/v1/webpos/open-sales"
)
def web_open_sales(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            require_branch_access(
                conn,
                user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

            rows = conn.execute(
                text("""
                    SELECT
                        ds.id
                            AS session_id,

                        ds.session_code,

                        t.id
                            AS table_id,

                        t.code
                            AS table_code,

                        t.name
                            AS table_name,

                        o.id
                            AS order_id,

                        o.order_no,

                        o.status
                            AS order_status,

                        o.grand_total,

                        ds.opened_at

                    FROM dining_sessions ds

                    JOIN restaurant_tables t
                      ON t.id=
                         ds.table_id

                    LEFT JOIN LATERAL (
                        SELECT
                            x.id,
                            x.order_no,
                            x.status,
                            x.grand_total

                        FROM orders x

                        WHERE
                            x.dining_session_id=
                                ds.id

                          AND x.source=
                                'POS_V1'

                          AND x.status NOT IN (
                                'cancelled',
                                'void',
                                'paid'
                          )

                        ORDER BY x.id DESC
                        LIMIT 1
                    ) o
                      ON true

                    WHERE
                        ds.branch_id=
                            :branch_id

                      AND ds.source=
                            'POS_V1'

                      AND ds.status=
                            'open'

                    ORDER BY
                        ds.opened_at DESC
                """),
                {
                    "branch_id":
                        branch_id,
                },
            ).mappings().all()

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data": [
            dict(x)
            for x in rows
        ],
    }


@router.post(
    "/api/v1/webpos/sessions/open"
)
def web_open_sale(
    payload: OpenSaleRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.safe_open_sale(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                table_id=
                    payload.table_id,
                takeaway=
                    payload.takeaway,
                note=
                    payload.note,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/webpos/orders/{order_id}"
)
def web_order(
    order_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = get_order_detail(
                conn,
                actor_user_id=
                    user["user_id"],
                order_id=
                    order_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/orders/{order_id}/items"
)
def web_add_item(
    order_id: int,
    payload: AddItemRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = add_order_item(
                conn,
                actor_user_id=
                    user["user_id"],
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
                    for x
                    in payload.options
                ],
                note=
                    payload.note,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/items/{order_item_id}/quantity"
)
def web_item_quantity(
    order_item_id: int,
    payload: QuantityRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.update_draft_quantity(
                conn,
                actor_user_id=
                    user["user_id"],
                order_item_id=
                    order_item_id,
                quantity=
                    payload.quantity,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/items/{order_item_id}/remove"
)
def web_item_remove(
    order_item_id: int,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.remove_draft_item(
                conn,
                actor_user_id=
                    user["user_id"],
                order_item_id=
                    order_item_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/orders/{order_id}/discount"
)
def web_order_discount(
    order_id: int,
    payload: DiscountRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.apply_discount(
                conn,
                actor_user_id=
                    user["user_id"],
                order_id=
                    order_id,
                discount_type=
                    payload.discount_type,
                discount_value=
                    payload.discount_value,
                reason=
                    payload.reason,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/orders/{order_id}/confirm"
)
def web_confirm_order(
    order_id: int,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            branch_id = conn.execute(
                text("""
                    SELECT branch_id
                    FROM orders
                    WHERE id=:id
                """),
                {
                    "id":
                        order_id,
                },
            ).scalar_one_or_none()

            if branch_id is None:
                raise ValueError(
                    "Không tìm thấy order."
                )

            result = confirm_order(
                conn,
                actor_user_id=
                    user["user_id"],
                order_id=
                    order_id,
                warehouse_id=
                    _default_warehouse(
                        conn,
                        branch_id=
                            int(branch_id),
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/items/{order_item_id}/status"
)
def web_item_status(
    order_item_id: int,
    payload: StatusRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = set_order_item_status(
                conn,
                actor_user_id=
                    user["user_id"],
                order_item_id=
                    order_item_id,
                target_status=
                    payload.target_status,
                note=
                    payload.note,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/orders/{order_id}/cancel"
)
def web_cancel_order(
    order_id: int,
    payload: CancelRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.cancel_order_and_close(
                conn,
                actor_user_id=
                    user["user_id"],
                order_id=
                    order_id,
                note=
                    payload.note,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/webpos/sessions/{session_id}"
)
def web_session(
    session_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = get_session_bill(
                conn,
                actor_user_id=
                    user["user_id"],
                session_id=
                    session_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/sessions/{session_id}/payments"
)
def web_payment(
    session_id: int,
    payload: PaymentRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.pay_session_safe(
                conn,
                actor_user_id=
                    user["user_id"],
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

            # CRM_PAYMENT_FINALIZE_V1
            crm_result = crm.finalize_after_payment(
                conn,
                actor_user_id=user["user_id"],
                session_id=session_id,
                request_id=payload.request_id,
            )

            if isinstance(result, dict):
                result = dict(result)
                result["crm"] = crm_result

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


# ======================================================================
# KITCHEN
# ======================================================================

@router.get(
    "/api/v1/webpos/kitchen"
)
def web_kitchen(
    branch_id: int,
    request: Request,
    station: Optional[str] = None,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.kitchen_board(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
                station=
                    station,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


# ======================================================================
# CASHIER SHIFT
# ======================================================================

@router.get(
    "/api/v1/webpos/shift/current"
)
def web_current_shift(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.current_cashier_shift(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/shift/open"
)
def web_open_shift(
    payload: ShiftOpenRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.open_cashier_shift(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                opening_cash=
                    payload.opening_cash,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/shift/close"
)
def web_close_shift(
    payload: ShiftCloseRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.close_cashier_shift(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                actual_cash=
                    payload.actual_cash,
                note=
                    payload.note,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


# ======================================================================
# REFUND
# ======================================================================

@router.post(
    "/api/v1/webpos/payments/{payment_id}/refund"
)
def web_refund(
    payment_id: int,
    payload: RefundRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.refund_payment(
                conn,
                actor_user_id=
                    user["user_id"],
                payment_id=
                    payment_id,
                refund_type=
                    payload.refund_type,
                amount=
                    payload.amount,
                reason=
                    payload.reason,
                request_id=
                    payload.request_id,
            )

            # CRM_REFUND_REVERSAL_V1
            crm_result = crm.reverse_after_refund(
                conn,
                actor_user_id=user["user_id"],
                payment_id=payment_id,
                refund_request_id=payload.request_id,
            )

            if isinstance(result, dict):
                result = dict(result)
                result["crm"] = crm_result

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


# ======================================================================
# HISTORY + RECEIPT
# ======================================================================

@router.get(
    "/api/v1/webpos/history"
)
def web_history(
    branch_id: int,
    business_date: str,
    request: Request,
    search: str = "",
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.history_orders(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
                business_date=
                    business_date,
                search=
                    search,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/webpos/dashboard/today"
)
def web_dashboard_today(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.dashboard_today(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/pos/receipt/{order_id}"
)
def web_receipt(
    order_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = ops.receipt_detail(
                conn,
                actor_user_id=
                    user["user_id"],
                order_id=
                    order_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    o = result["order"]

    item_html = ""

    for item in result["items"]:

        item_html += f"""
        <tr>
          <td>
            {html.escape(str(item['product_name_snapshot']))}
          </td>
          <td class="right">
            {float(item['quantity']):g}
          </td>
          <td class="right">
            {float(item['line_total']):,.0f}
          </td>
        </tr>
        """

    payment_html = ""

    for p in result["payments"]:

        payment_html += f"""
        <div>
          {html.escape(str(p['method']))}:
          {float(p['amount']):,.0f} đ
        </div>
        """

    refund_html = ""

    for r in result["refunds"]:

        refund_html += f"""
        <div>
          Hoàn {html.escape(str(r['method']))}:
          -{float(r['amount']):,.0f} đ
        </div>
        """

    # THIP_RECEIPT_FORMAT_V13
    from zoneinfo import ZoneInfo

    created_value=o.get(
        "created_at"
    )

    if created_value is not None:

        try:
            receipt_time=(
                created_value
                .astimezone(
                    ZoneInfo(
                        "Asia/Ho_Chi_Minh"
                    )
                )
                .strftime(
                    "%d/%m/%Y %H:%M:%S"
                )
            )

        except Exception:

            receipt_time=str(
                created_value
            )

    else:

        receipt_time="-"


    discount_amount=float(
        o.get(
            "discount_total"
        )
        or 0
    )

    discount_text=(
        "0 đ"

        if abs(
            discount_amount
        ) < 0.000001

        else
        f"-{discount_amount:,.0f} đ"
    )


    doc = f"""
<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<title>{html.escape(str(o['order_no']))}</title>

<style>
@page {{
  size: 80mm auto;
  margin: 4mm;
}}

body {{
  width: 72mm;
  margin: 0 auto;
  font-family: Arial, sans-serif;
  font-size: 12px;
  color: #000;
}}

.center {{
  text-align: center;
}}

.right {{
  text-align: right;
}}

h2 {{
  margin: 5px 0;
}}

table {{
  width: 100%;
  border-collapse: collapse;
}}

td {{
  padding: 4px 0;
  border-bottom: 1px dashed #aaa;
}}

.total {{
  margin-top: 8px;
  font-weight: bold;
  font-size: 15px;
}}

.small {{
  font-size: 10px;
}}

.no-print {{
  margin: 15px 0;
}}

@media print {{
  .no-print {{
    display: none;
  }}
}}
</style>
</head>

<body>

<div class="center">
  <h2>{html.escape(str(o['store_name']))}</h2>
  <div>{html.escape(str(o['branch_name']))}</div>
  <div>HÓA ĐƠN BÁN HÀNG</div>
</div>

<hr>

<div>
  Mã đơn: <b>{html.escape(str(o['order_no']))}</b>
</div>

<div>
  Bàn: {html.escape(str(o['table_name']))}
</div>

<div>
  Nhân viên:
  {html.escape(str(o['created_by_name'] or '-'))}
</div>

<div>
  Thời gian:
  {html.escape(receipt_time)}
</div>

<hr>

<table>
  <thead>
    <tr>
      <td>Món</td>
      <td class="right">SL</td>
      <td class="right">Tiền</td>
    </tr>
  </thead>

  <tbody>
    {item_html}
  </tbody>
</table>

<div>
  Tạm tính:
  <span style="float:right">
    {float(o['subtotal']):,.0f} đ
  </span>
</div>

<div>
  Giảm giá:
  <span style="float:right">
    {discount_text}
  </span>
</div>

<div class="total">
  Tổng:
  <span style="float:right">
    {float(o['grand_total']):,.0f} đ
  </span>
</div>

<hr>

{payment_html}
{refund_html}

<div>
  Thực thu:
  <span style="float:right">
    {float(result['net_paid']):,.0f} đ
  </span>
</div>

<hr>

<div class="center">
  Cảm ơn quý khách!
</div>

<button
 class="no-print"
 onclick="window.print()">
 In hóa đơn
</button>

</body>
</html>
"""

    return HTMLResponse(
        doc
    )


# ======================================================================
# TABLE ADMIN
# ======================================================================

@router.get(
    "/api/v1/webpos/admin/layout"
)
def web_admin_layout(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.admin_layout(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/areas"
)
def web_create_area(
    payload: AreaCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_area(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                name=
                    payload.name,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/tables"
)
def web_create_table(
    payload: TableCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_table(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                name=
                    payload.name,
                code=
                    payload.code,
                area_id=
                    payload.area_id,
                capacity=
                    payload.capacity,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.patch(
    "/api/v1/webpos/admin/tables/{table_id}"
)
def web_update_table(
    table_id: int,
    payload: TableUpdateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.update_table(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                table_id=
                    table_id,
                name=
                    payload.name,
                status=
                    payload.status,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


# ======================================================================
# MENU ADMIN
# ======================================================================

@router.get(
    "/api/v1/webpos/admin/menu"
)
def web_admin_menu(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.admin_menu(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/categories"
)
def web_create_category(
    payload: CategoryCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_category(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                name=
                    payload.name,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/products"
)
def web_create_product(
    payload: ProductCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_product(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                name=
                    payload.name,
                base_price=
                    payload.base_price,
                category_id=
                    payload.category_id,
                sku=
                    payload.sku,
                production_station=
                    payload.production_station,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.patch(
    "/api/v1/webpos/admin/products/{product_id}"
)
def web_update_product(
    product_id: int,
    payload: ProductUpdateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.update_product(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                product_id=
                    product_id,
                base_price=
                    payload.base_price,
                is_active=
                    payload.is_active,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/products/{product_id}/variants"
)
def web_create_variant(
    product_id: int,
    payload: VariantCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_variant(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                product_id=
                    product_id,
                name=
                    payload.name,
                price_delta=
                    payload.price_delta,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/products/{product_id}/option-groups"
)
def web_create_option_group(
    product_id: int,
    payload: OptionGroupCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_option_group(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                product_id=
                    product_id,
                name=
                    payload.name,
                min_select=
                    payload.min_select,
                max_select=
                    payload.max_select,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/admin/option-groups/{group_id}/options"
)
def web_create_option(
    group_id: int,
    payload: OptionCreateRequest,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = ops.create_option(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    payload.branch_id,
                group_id=
                    group_id,
                name=
                    payload.name,
                price_delta=
                    payload.price_delta,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }




# ======================================================================
# THIP_SMART_QR_ORDER_V1
# ======================================================================

import app.guest_order as guest


@router.get(
    "/q/{qr_token}"
)
def guest_order_page(
    qr_token: str,
):
    from fastapi.responses import FileResponse

    return FileResponse(
        "/opt/thip/web/guest/index.html"
    )


@router.get(
    "/api/v1/guest/table/{qr_token}"
)
def guest_table_menu(
    qr_token: str,
):
    try:
        with engine.begin() as conn:

            data = guest.guest_menu(
                conn,
                qr_token=
                    qr_token,
            )

    except ValueError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/guest/table/{qr_token}/requests"
)
def guest_submit_order(
    qr_token: str,
    payload: dict,
):
    try:
        with engine.begin() as conn:

            data = guest.submit_request(
                conn,
                qr_token=
                    qr_token,
                payload=
                    payload,
            )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.get(
    "/api/v1/guest/requests/{public_token}"
)
def guest_request_status(
    public_token: str,
):
    try:
        with engine.begin() as conn:

            data = guest.request_status(
                conn,
                public_token=
                    public_token,
            )

    except ValueError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.get(
    "/api/v1/webpos/guest-requests"
)
def staff_guest_requests(
    branch_id: int,
    request: Request,
    status: str = "PENDING",
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = guest.list_requests(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
                status=
                    status.upper(),
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.get(
    "/api/v1/webpos/guest-qr-links"
)
def staff_guest_qr_links(
    branch_id: int,
    request: Request,
):
    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = guest.qr_links(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/guest-requests/{request_id}/approve"
)
def staff_approve_guest_request(
    request_id: int,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = guest.approve_request(
                conn,
                actor_user_id=
                    user["user_id"],
                request_id=
                    request_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }


@router.post(
    "/api/v1/webpos/guest-requests/{request_id}/reject"
)
def staff_reject_guest_request(
    request_id: int,
    payload: dict,
    request: Request,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            data = guest.reject_request(
                conn,
                actor_user_id=
                    user["user_id"],
                request_id=
                    request_id,
                reason=
                    payload.get(
                        "reason"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            data,
    }






# ======================================================================
# THIP_SMART_QR_V11
# ======================================================================

import app.guest_order as guest


@router.get(
    "/q/{qr_token}"
)
def guest_qr_page(
    qr_token: str,
):
    from fastapi.responses import FileResponse

    return FileResponse(
        "/opt/thip/web/guest/index.html"
    )


@router.get(
    "/api/v1/guest/table/{qr_token}"
)
def guest_table(
    qr_token: str,
):
    try:

        with engine.begin() as conn:

            result = guest.guest_menu(
                conn,
                qr_token=qr_token,
            )

    except ValueError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/guest/table/{qr_token}/requests"
)
def guest_submit(
    qr_token: str,
    payload: dict,
):
    try:

        with engine.begin() as conn:

            result = guest.submit_request(
                conn,
                qr_token=qr_token,
                payload=payload,
            )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/guest/requests/{public_token}"
)
def guest_status(
    public_token: str,
):
    try:

        with engine.begin() as conn:

            result = guest.request_status(
                conn,
                public_token=public_token,
            )

    except ValueError as exc:

        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/webpos/guest-requests"
)
def qr_staff_queue(
    branch_id: int,
    request: Request,
    status: str = "PENDING",
):
    try:

        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = guest.list_requests(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
                status=
                    status.upper(),
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/guest-requests/{request_id}/approve"
)
def qr_staff_approve(
    request_id: int,
    request: Request,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = guest.approve_request(
                conn,
                actor_user_id=
                    user["user_id"],
                request_id=
                    request_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.post(
    "/api/v1/webpos/guest-requests/{request_id}/reject"
)
def qr_staff_reject(
    request_id: int,
    payload: dict,
    request: Request,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = guest.reject_request(
                conn,
                actor_user_id=
                    user["user_id"],
                request_id=
                    request_id,
                reason=
                    payload.get(
                        "reason"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/webpos/guest-qr-links"
)
def qr_staff_links(
    branch_id: int,
    request: Request,
):
    try:

        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            result = guest.qr_links(
                conn,
                actor_user_id=
                    user["user_id"],
                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    return {
        "status":
            "ok",

        "data":
            result,
    }


@router.get(
    "/api/v1/webpos/guest-qr-image/{table_id}"
)
def qr_staff_image(
    table_id: int,
    request: Request,
):
    from fastapi.responses import Response

    try:

        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            info = guest.qr_link_for_table(
                conn,
                actor_user_id=
                    user["user_id"],
                table_id=
                    table_id,
            )

            png = guest.qr_png_bytes(
                info["url"]
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return Response(
        content=png,
        media_type="image/png",
        headers={
            "Cache-Control":
                "private, no-store",
        },
    )


@router.get(
    "/pos/guest-qr/{table_id}/print"
)
def qr_staff_print(
    table_id: int,
    request: Request,
):
    from fastapi.responses import HTMLResponse
    import html

    try:

        with engine.begin() as conn:

            user = _auth(
                conn,
                request,
            )

            info = guest.qr_link_for_table(
                conn,
                actor_user_id=
                    user["user_id"],
                table_id=
                    table_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    document = """
<!doctype html>

<html lang="vi">

<head>

<meta charset="utf-8">

<title>QR {code}</title>

<style>

@page {{
 size:A5;
 margin:12mm;
}}

body {{
 font-family:Arial,sans-serif;
 text-align:center;
 color:#111;
 margin:0;
}}

.wrap {{
 border:2px solid #111;
 border-radius:18px;
 padding:25px;
}}

.brand {{
 font-size:30px;
 font-weight:900;
}}

.table {{
 font-size:34px;
 font-weight:900;
 margin-top:16px;
}}

img {{
 width:280px;
 height:280px;
 image-rendering:auto;
 margin-top:18px;
}}

.title {{
 font-size:22px;
 font-weight:700;
 margin-top:10px;
}}

.note {{
 margin-top:10px;
 font-size:15px;
}}

.url {{
 margin-top:15px;
 font-size:10px;
 word-break:break-all;
}}

button {{
 margin-top:20px;
 padding:10px 20px;
}}

@media print {{

 button {{
  display:none;
 }}

}}

</style>

</head>

<body>

<div class="wrap">

 <div class="brand">
  THIP
 </div>

 <div class="table">
  {table}
 </div>

 <img
  src="/api/v1/webpos/guest-qr-image/{table_id}"
  alt="QR">

 <div class="title">
  QUÉT QR ĐỂ GỌI MÓN
 </div>

 <div class="note">
  Chọn món trên điện thoại và gửi yêu cầu.<br>
  Nhân viên sẽ xác nhận trước khi chế biến.
 </div>

 <div class="url">
  {url}
 </div>

</div>

<button onclick="window.print()">
 In QR
</button>

</body>
</html>
""".format(
        code=
            html.escape(
                str(info["code"])
            ),

        table=
            html.escape(
                str(info["name"])
            ),

        table_id=
            int(info["id"]),

        url=
            html.escape(
                info["url"]
            ),
    )

    return HTMLResponse(
        document
    )




# ============================================================
# THIP_WAREHOUSE_BACKOFFICE_V1
# Kho Web dùng lại session auth hiện tại.
# Mọi write bắt buộc client guard + permission trong Core.
# ============================================================

from fastapi import Body as _WhBody
from app import warehouse_backoffice as _wh


def _wh_value_error(exc):
    if isinstance(exc, HTTPException):
        raise exc
    raise HTTPException(
        status_code=400,
        detail=str(exc),
    )


@router.get(
    "/api/v1/webpos/warehouse/overview"
)
def wh_overview(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.connect() as conn:
            auth = _auth(conn, request)

            return {
                "status": "ok",
                "data": _wh.overview(
                    conn,
                    auth=auth,
                    branch_id=branch_id,
                ),
            }
    except Exception as exc:
        return _wh_value_error(exc)


@router.get(
    "/api/v1/webpos/warehouse/master"
)
def wh_master(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.connect() as conn:
            auth = _auth(conn, request)

            return {
                "status": "ok",
                "data": _wh.master_data(
                    conn,
                    auth=auth,
                    branch_id=branch_id,
                ),
            }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/ingredients"
)
def wh_create_ingredient(
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.create_ingredient(
                conn,
                auth=auth,
                branch_id=branch_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.patch(
    "/api/v1/webpos/warehouse/ingredients/{ingredient_id}"
)
def wh_update_ingredient(
    ingredient_id: int,
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.update_ingredient(
                conn,
                auth=auth,
                branch_id=branch_id,
                ingredient_id=ingredient_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/ingredients/{ingredient_id}/packagings"
)
def wh_create_packaging(
    ingredient_id: int,
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.create_packaging(
                conn,
                auth=auth,
                branch_id=branch_id,
                ingredient_id=ingredient_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/ingredients/{ingredient_id}/stock-setting"
)
def wh_stock_setting(
    ingredient_id: int,
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.set_stock_setting(
                conn,
                auth=auth,
                branch_id=branch_id,
                ingredient_id=ingredient_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.get(
    "/api/v1/webpos/warehouse/suppliers"
)
def wh_suppliers(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.connect() as conn:
            auth = _auth(conn, request)

            return {
                "status": "ok",
                "data": _wh.list_suppliers(
                    conn,
                    auth=auth,
                    branch_id=branch_id,
                ),
            }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/suppliers"
)
def wh_create_supplier(
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.create_supplier(
                conn,
                auth=auth,
                branch_id=branch_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.patch(
    "/api/v1/webpos/warehouse/suppliers/{supplier_id}"
)
def wh_update_supplier(
    supplier_id: int,
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.update_supplier(
                conn,
                auth=auth,
                branch_id=branch_id,
                supplier_id=supplier_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.get(
    "/api/v1/webpos/warehouse/purchases"
)
def wh_purchases(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.connect() as conn:
            auth = _auth(conn, request)

            return {
                "status": "ok",
                "data": _wh.list_purchases(
                    conn,
                    auth=auth,
                    branch_id=branch_id,
                ),
            }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/purchase-drafts"
)
def wh_create_purchase(
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.create_purchase(
                conn,
                auth=auth,
                branch_id=branch_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/purchase-drafts/{draft_id}/confirm"
)
def wh_confirm_purchase(
    draft_id: int,
    request: Request,
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.confirm_purchase(
                conn,
                auth=auth,
                branch_id=branch_id,
                draft_id=draft_id,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/purchase-drafts/{draft_id}/cancel"
)
def wh_cancel_purchase(
    draft_id: int,
    request: Request,
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.cancel_purchase(
                conn,
                auth=auth,
                branch_id=branch_id,
                draft_id=draft_id,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.get(
    "/api/v1/webpos/warehouse/recipes"
)
def wh_recipes(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.connect() as conn:
            auth = _auth(conn, request)

            return {
                "status": "ok",
                "data": _wh.list_recipes(
                    conn,
                    auth=auth,
                    branch_id=branch_id,
                ),
            }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/recipes/publish"
)
def wh_publish_recipe(
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.publish_recipe(
                conn,
                auth=auth,
                branch_id=branch_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)


@router.post(
    "/api/v1/webpos/warehouse/stock-count"
)
def wh_stock_count(
    request: Request,
    payload: dict = _WhBody(...),
    branch_id: int = 1,
):
    try:
        _client_guard(request)

        with engine.begin() as conn:
            auth = _auth(conn, request)

            result = _wh.adjust_stock(
                conn,
                auth=auth,
                branch_id=branch_id,
                payload=payload,
            )

        return {
            "status": "ok",
            "data": result,
        }
    except Exception as exc:
        return _wh_value_error(exc)





# ======================================================================
# THIP_CRM_ROUTES_V1
# ======================================================================


@router.get(
    "/api/v1/webpos/crm/overview"
)
def crm_overview(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.overview(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/crm/customers"
)
def crm_customers(
    request: Request,
    branch_id: int = 1,
    search: str = "",
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.list_customers(
                conn,
                auth=user,
                branch_id=branch_id,
                search=search,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/customers"
)
def crm_customer_create(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.create_customer(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/crm/customers/{customer_id}"
)
def crm_customer_detail(
    customer_id: int,
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.customer_detail(
                conn,
                auth=user,
                branch_id=branch_id,
                customer_id=customer_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.patch(
    "/api/v1/webpos/crm/customers/{customer_id}"
)
def crm_customer_update(
    customer_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.update_customer(
                conn,
                auth=user,
                branch_id=branch_id,
                customer_id=customer_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/customers/{customer_id}/points"
)
def crm_points_adjust(
    customer_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.adjust_points(
                conn,
                auth=user,
                branch_id=branch_id,
                customer_id=customer_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/crm/loyalty/settings"
)
def crm_loyalty_settings(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.get_loyalty_settings(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.patch(
    "/api/v1/webpos/crm/loyalty/settings"
)
def crm_loyalty_settings_update(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.update_loyalty_settings(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/sessions/{session_id}/customer"
)
def crm_attach_customer(
    session_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.attach_customer(
                conn,
                auth=user,
                branch_id=branch_id,
                session_id=session_id,
                customer_id=
                    int(
                        payload[
                            "customer_id"
                        ]
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except (
        ValueError,
        KeyError,
    ) as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/orders/{order_id}/points"
)
def crm_order_points(
    order_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.apply_points_to_order(
                conn,
                auth=user,
                branch_id=branch_id,
                order_id=order_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/crm/promotions"
)
def crm_promotions(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.list_promotions(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/promotions"
)
def crm_promotion_create(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.create_promotion(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/crm/vouchers"
)
def crm_vouchers(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.list_vouchers(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/vouchers"
)
def crm_voucher_create(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.create_voucher(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/orders/{order_id}/voucher"
)
def crm_order_voucher(
    order_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.apply_voucher_to_order(
                conn,
                auth=user,
                branch_id=branch_id,
                order_id=order_id,
                code=
                    payload.get(
                        "code"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/crm/reservations"
)
def crm_reservations(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.list_reservations(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/reservations"
)
def crm_reservation_create(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.create_reservation(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/crm/reservations/{reservation_id}/status"
)
def crm_reservation_change_status(
    reservation_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=crm.reservation_status(
                conn,
                auth=user,
                branch_id=branch_id,
                reservation_id=
                    reservation_id,
                status=
                    payload.get(
                        "status"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }






# ======================================================================
# THIP_PAYMENT_PRINT_ROUTES_V1
# ======================================================================


@router.get(
    "/api/v1/webpos/payment-print/settings"
)
def payment_print_settings(
    request: Request,
    branch_id: int = 1,
):
    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.get_settings(
                conn,

                auth=user,

                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.patch(
    "/api/v1/webpos/payment-print/settings"
)
def payment_print_settings_update(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.update_settings(
                conn,

                auth=user,

                branch_id=
                    branch_id,

                payload=
                    payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/payment-print/open-sessions"
)
def payment_print_open_sessions(
    request: Request,
    branch_id: int = 1,
):
    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.open_sessions(
                conn,

                auth=user,

                branch_id=
                    branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/payment-print/intents"
)
def payment_print_create_intent(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.create_intent(
                conn,

                auth=user,

                branch_id=
                    branch_id,

                session_id=
                    int(
                        payload[
                            "session_id"
                        ]
                    ),

                request_id=
                    payload.get(
                        "request_id"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except (
        ValueError,
        KeyError,
    ) as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/payment-print/intents/{intent_id}/qr"
)
def payment_print_qr_image(
    intent_id: int,
    request: Request,
):
    from fastapi.responses import Response

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            png=pp.intent_qr_png(
                conn,

                auth=user,

                intent_id=
                    intent_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return Response(
        content=png,

        media_type=
            "image/png",

        headers={
            "Cache-Control":
                "private, no-store",
        },
    )


@router.post(
    "/api/v1/webpos/payment-print/intents/{intent_id}/pay"
)
def payment_print_pay(
    intent_id: int,
    request: Request,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.pay_intent(
                conn,

                auth=user,

                intent_id=
                    intent_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/payment-print/jobs"
)
def payment_print_jobs(
    request: Request,
    branch_id: int = 1,
    status: str = "PENDING",
):
    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.list_print_jobs(
                conn,

                auth=user,

                branch_id=
                    branch_id,

                status=
                    status,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/payment-print/orders/{order_id}/kitchen"
)
def payment_print_queue_kitchen(
    order_id: int,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.queue_kitchen(
                conn,

                auth=user,

                branch_id=
                    branch_id,

                order_id=
                    order_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/payment-print/jobs/{job_id}/printed"
)
def payment_print_mark_printed(
    job_id: int,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=pp.mark_printed(
                conn,

                auth=user,

                branch_id=
                    branch_id,

                job_id=
                    job_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


def _b80_q(q):  # THIP_MINI_BILL80_V1
    try:
        f = float(q)
        return str(int(f)) if f == int(f) else ("%g" % f)
    except Exception:
        return str(q)


def _b80_m(m):  # THIP_MINI_BILL80_V1
    k = str(m or "")
    return {"CASH": "Tiền mặt", "QR": "Chuyển khoản", "BANK_TRANSFER": "Chuyển khoản", "TRANSFER": "Chuyển khoản",
            "CARD": "Thẻ", "MOMO": "MoMo", "VNPAY": "VNPay"}.get(k.upper(), k)


def _b9_head(m):  # THIP_MINI_BILL9_V1
    out = ""
    if m.get("reopen"):
        out += ("<div class='center' style='font-weight:900;margin-top:4px'>BILL ĐÃ SỬA"
                + (f" lần {m['reopen']}" if m["reopen"] > 1 else "") + f" · {_thip_rcpt_time(m.get('reopen_at'))}</div>")
    if m.get("reprint"):
        out += f"<div class='center' style='font-weight:900;font-size:15px;border:1px solid #111;margin-top:4px;padding:2px'>BẢN IN LẠI lần {int(m['reprint'])}</div>"
    return out


def _b9_refunds(m):  # THIP_MINI_BILL9_V1
    import html as _h
    rows = ""
    for r in m.get("refunds") or []:
        rows += (f"<div class='row'><span>Hoàn ({_h.escape(_b80_m(r.get('method')))})</span><strong>-{float(r['amount']):,.0f}đ</strong></div>"
                 f"<div class='note'>{_h.escape(str(r.get('reason') or ''))}</div>")
    if rows:
        tot = sum(float(r["amount"]) for r in m["refunds"])
        rows += f"<div class='row'><span>Đã hoàn tổng</span><strong>-{tot:,.0f}đ</strong></div>"
    return rows


@router.get(
    "/pos/payment-print/session/{session_id}/receipt"
)
def payment_print_receipt_page(
    session_id: int,
    request: Request,
    autoprint: int = 0,
    reprint: int = 0,
):
    from fastapi.responses import HTMLResponse
    import html

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            data=pp.receipt_data(
                conn,

                auth=user,

                session_id=
                    session_id,
            )

            width=pp.get_settings(
                conn,

                auth=user,

                branch_id=
                    data[
                        "header"
                    ][
                        "branch_id"
                    ],
            )[
                "receipt_width_mm"
            ]

            # THIP_MINI_BILL9_V1
            from app.pos_mini_ext import receipt_marks as _b9_marks, log_reprint as _b9_rep
            if reprint:
                _b9_rep(conn, session_id, user["user_id"])
            b9=_b9_marks(conn, session_id)

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)


    h=data[
        "header"
    ]


    item_html=""


    for item in data[
        "items"
    ]:

        if str(item.get("status") or "") in ("cancelled", "void"):  # THIP_MINI_BILL9_V1
            continue

        unit_price=(
            item.get(
                "unit_price"
            )
            or 0
        )

        line_total=(
            item.get(
                "line_total"
            )
            or 0
        )


        if not line_total:

            line_total=(
                float(
                    item.get(
                        "quantity"
                    )
                    or 0
                )

                *float(
                    unit_price
                    or 0
                )
            )


        variant=(
            " - "
            +html.escape(
                str(
                    item.get(
                        "variant_name"
                    )
                )
            )

            if item.get(
                "variant_name"
            )

            else ""
        )


        note=(
            "<div class='note'>"
            +html.escape(
                str(
                    item.get(
                        "note"
                    )
                )
            )
            +"</div>"

            if item.get(
                "note"
            )

            else ""
        )


        item_html+=f"""
        <tr>
          <td>
            {html.escape(str(item['product_name']))}
            {variant}
            {note}
          </td>

          <td class="qty">
            {_b80_q(item['quantity'])}
          </td>

          <td class="right">
            {float(unit_price or 0):,.0f}
          </td>

          <td class="right">
            <b>{float(line_total):,.0f}</b>
          </td>
        </tr>
        """


    payment_html=""


    for pay in data[
        "payments"
    ]:

        payment_html+=f"""
        <div class="row">
          <span>
            {html.escape(_b80_m(pay['method']))}
          </span>

          <strong>
            {float(pay['amount']):,.0f}đ
          </strong>
        </div>
        """


    auto_js=(
        "window.onload=()=>window.print();"
        if autoprint
        else ""
    )


    page=f"""
<!doctype html>

<html lang="vi">

<head>

<meta charset="utf-8">

<title>
Hóa đơn {html.escape(str(h['session_code']))}
</title>

<style>

@page {{ /* THIP_MINI_BILL80_V1 */
 size:{int(width)}mm auto;
 margin:0;
}}

html, body {{
 -webkit-print-color-adjust:exact;
 print-color-adjust:exact;
}}

body {{
 width:{72 if int(width)>=80 else 48}mm;
 margin:0 auto;
 padding:2mm 0 4mm;
 font-family:
  Arial,
  sans-serif;
 color:#000;
 font-size:{13 if int(width)>=80 else 11}px;
 line-height:1.3;
}}

th {{
 border-bottom:1px solid #000;
 font-size:12px;
}}

td.qty {{
 text-align:center;
 white-space:nowrap;
}}

.center {{
 text-align:center;
}}

.store {{
 font-size:22px;
 font-weight:900;
}}

.branch {{
 font-size:12px;
 margin-top:3px;
}}

.sep {{
 border-top:1px dashed #000;
 margin:6px 0;
}}

table {{
 width:100%;
 border-collapse:collapse;
}}

th,
td {{
 padding:4px 1px;
 vertical-align:top;
}}

.right {{
 text-align:right;
 white-space:nowrap;
}}

.row {{
 display:flex;
 justify-content:space-between;
 gap:10px;
 margin:3px 0;
}}

.total {{
 font-size:20px;
 font-weight:900;
}}

.note {{
 font-size:11px;
 color:#000;
 font-style:italic;
 margin-top:1px;
}}

button {{
 width:100%;
 padding:10px;
 margin-top:12px;
}}

@media print {{

 button {{
  display:none;
 }}

}}

</style>

</head>

<body>

<!-- THIP_STORE_LOGO_V1 -->
<div class="center"><img data-fix="THIP_PUBLIC_PATH_FIX_V1" src="/api/v1/guest/logo/branch/{int(h['branch_id'])}.png" alt="" onerror="this.parentNode.remove()" style="max-width:42mm;max-height:22mm"></div>
<div class="center store">
 {html.escape(str(h['store_name']))}
</div>

<div class="center branch">
 {html.escape(str(h['branch_name']))}
</div>

<div class="sep"></div>

<div>
 <b>Phiên:</b>
 {html.escape(str(h['session_code']))}
</div>

<div>
 <b>Bàn:</b>
 {html.escape(str(h.get('table_name') or 'Mang đi'))}
</div>
<div>
 <b>Giờ vào:</b>
 {_thip_rcpt_time(h.get('opened_at'))}
</div>
<div>
 <b>In lúc:</b>
 {_thip_rcpt_time(None)}
</div>
{_b9_head(b9)}

<div class="sep"></div>

<table>

 <thead>
  <tr>
   <th style="text-align:left">Món</th>
   <th>SL</th>
   <th class="right">Đ.giá</th>
   <th class="right">T.tiền</th>
  </tr>
 </thead>

 <tbody>
  {item_html}
 </tbody>

</table>

<div class="sep"></div>

<div class="row">
 <span>Tạm tính</span>
 <span>
  {float(data['subtotal']):,.0f}đ
 </span>
</div>

<div class="row">
 <span>Giảm giá</span>
 <span>
  -{float(data['discount_total']):,.0f}đ
 </span>
</div>

<div class="row total">
 <span>TỔNG</span>
 <span>
  {float(data['grand_total']):,.0f}đ
 </span>
</div>

<div class="sep"></div>

{payment_html}
{_b9_refunds(b9)}

<div class="sep"></div>

<div class="center">
 Cảm ơn quý khách!
</div>

<button onclick="window.print()">
 In hóa đơn
</button>

<script>
(function(){{ /* THIP_MINI_BILL80_V1 */
 var fit=function(){{
  var bt=document.querySelector('button'), e=bt?bt.previousElementSibling:null;
  var px=e?e.offsetTop+e.offsetHeight:document.body.scrollHeight;
  var h=Math.ceil(px*25.4/96)+8, s=document.getElementById('b80pg');
  if(!s){{ s=document.createElement('style'); s.id='b80pg'; document.head.appendChild(s); }}
  s.textContent='@page{{size:{int(width)}mm '+h+'mm;margin:0}}';
 }};
 fit(); window.addEventListener('load',fit); window.addEventListener('beforeprint',fit);
}})();
{auto_js}
</script>

</body>
</html>
"""

    return HTMLResponse(
        page
    )


@router.get(
    "/pos/payment-print/order/{order_id}/kitchen"
)
def payment_print_kitchen_page(
    order_id: int,
    request: Request,
    autoprint: int = 0,
):
    from fastapi.responses import HTMLResponse
    import html

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            data=pp.kitchen_data(
                conn,

                auth=user,

                order_id=
                    order_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)


    o=data[
        "order"
    ]


    rows=""


    for item in data[
        "items"
    ]:

        note=(
            "<div class='note'>"
            +html.escape(
                str(
                    item.get(
                        "note"
                    )
                )
            )
            +"</div>"

            if item.get(
                "note"
            )

            else ""
        )


        rows+=f"""
        <div class="item">

          <span class="qty">
            {item['quantity']}×
          </span>

          <span>
            {html.escape(str(item['product_name']))}
            {note}
          </span>

        </div>
        """


    auto_js=(
        "window.onload=()=>window.print();"
        if autoprint
        else ""
    )


    page=f"""
<!doctype html>

<html lang="vi">

<head>

<meta charset="utf-8">

<title>
Bếp {html.escape(str(o['order_no']))}
</title>

<style>

@page {{
 size:80mm auto;
 margin:4mm;
}}

body {{
 width:72mm;
 margin:0 auto;
 font-family:
  Arial,
  sans-serif;
 color:#111;
}}

h1 {{
 text-align:center;
 font-size:21px;
}}

.meta {{
 font-size:12px;
 margin:4px 0;
}}

.sep {{
 border-top:2px dashed #333;
 margin:10px 0;
}}

.item {{
 display:flex;
 gap:8px;
 font-weight:800;
 font-size:18px;
 margin:10px 0;
}}

.qty {{
 min-width:35px;
}}

.note {{
 font-size:13px;
 font-weight:400;
 margin-top:3px;
}}

button {{
 width:100%;
 padding:10px;
 margin-top:15px;
}}

@media print {{

 button {{
  display:none;
 }}

}}

</style>

</head>

<body>

<h1>
 BẾP / BAR
</h1>

<div class="meta">
 <b>Order:</b>
 {html.escape(str(o['order_no']))}
</div>

<div class="meta">
 <b>Bàn:</b>
 {html.escape(str(o.get('table_name') or 'Mang đi'))}
</div>

<div class="sep"></div>

{rows}

<div class="sep"></div>

<button onclick="window.print()">
 In phiếu Bếp/Bar
</button>

<script>
{auto_js}
</script>

</body>
</html>
"""

    return HTMLResponse(
        page
    )




# ======================================================================
# THIP_PRINT_AGENT_ROUTES_V1
# ======================================================================

def _thip_print_agent_auth(
    conn,
    request,
):
    from fastapi import HTTPException

    token=request.headers.get(
        "x-thip-print-token"
    )

    try:

        return pp.print_agent_auth(
            conn,
            token,
        )

    except PermissionError:

        raise HTTPException(
            status_code=401,
            detail=
                "Print Agent không được phép.",
        )


@router.get(
    "/api/v1/print-agent/jobs"
)
def thip_print_agent_jobs(
    request: Request,
):
    with engine.begin() as conn:

        agent=_thip_print_agent_auth(
            conn,
            request,
        )

        result=pp.print_agent_jobs(
            conn,
            agent=agent,
        )

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/print-agent/jobs/{job_id}/document"
)
def thip_print_agent_document(
    job_id: int,
    request: Request,
):
    try:

        with engine.begin() as conn:

            agent=_thip_print_agent_auth(
                conn,
                request,
            )

            result=pp.print_agent_document(
                conn,
                agent=agent,
                job_id=job_id,
            )

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/print-agent/jobs/{job_id}/printed"
)
def thip_print_agent_printed(
    job_id: int,
    request: Request,
):
    try:

        with engine.begin() as conn:

            agent=_thip_print_agent_auth(
                conn,
                request,
            )

            result=pp.print_agent_mark_printed(
                conn,
                agent=agent,
                job_id=job_id,
            )

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/print-agent/jobs/{job_id}/failed"
)
async def thip_print_agent_failed(
    job_id: int,
    request: Request,
):
    try:

        payload=await request.json()

    except Exception:

        payload={}


    try:

        with engine.begin() as conn:

            agent=_thip_print_agent_auth(
                conn,
                request,
            )

            result=pp.print_agent_mark_failed(
                conn,
                agent=agent,
                job_id=job_id,
                error=
                    payload.get(
                        "error"
                    )
                    or "UNKNOWN",
            )

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/pos/print-agent/download"
)
def thip_print_agent_download(
    request: Request,
    branch_id: int = 1,
):
    from fastapi.responses import FileResponse

    with engine.begin() as conn:

        user=_auth(
            conn,
            request,
        )

        pp.permit(
            conn,

            user_id=
                user["user_id"],

            branch_id=
                branch_id,

            permission=
                "pos.print.manage",
        )

    return FileResponse(
        "/opt/thip/print-agent/THIP-Print-Agent.zip",

        media_type=
            "application/zip",

        filename=
            "THIP-Print-Agent.zip",
    )




# ======================================================================
# THIP_AI_DATA_ENTRY_ROUTES_V1
# ======================================================================


@router.get(
    "/api/v1/webpos/ai-data/config"
)
def ai_data_config(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            ai_entry.permit(
                conn,
                auth=user,
                branch_id=branch_id,
                permission=
                    "ai.data_entry.view",
            )

            result=ai_entry.config()

            result[
                "recipe_approval_supported"
            ]=(
                ai_entry
                .recipe_approval_supported()
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/ai-data/imports"
)
def ai_data_import_list(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.list_imports(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.get(
    "/api/v1/webpos/ai-data/imports/{import_id}"
)
def ai_data_import_detail(
    import_id: int,
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.get_import(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/ai-data/imports"
)
async def ai_data_import_create(
    request: Request,

    branch_id: int = Form(1),

    kind: str = Form("AUTO"),

    text_input: str = Form(""),

    request_id: str = Form(""),

    file: UploadFile | None = File(None),
):
    _client_guard(
        request
    )

    try:

        file_name=None
        file_path=None

        if file is not None:

            content=await file.read()

            if content:

                file_name=file.filename

                file_path=ai_entry.save_upload(
                    file_name=file.filename,
                    content=content,
                )

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.create_import(
                conn,
                auth=user,
                branch_id=branch_id,
                kind=kind,
                text_input=text_input,
                file_name=file_name,
                file_path=file_path,
                request_id=request_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/ai-data/imports/{import_id}/analyze"
)
def ai_data_import_analyze(
    import_id: int,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.analyze_import(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.patch(
    "/api/v1/webpos/ai-data/imports/{import_id}"
)
def ai_data_import_update(
    import_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.update_normalized(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
                normalized_data=
                    payload.get(
                        "normalized_data"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/ai-data/imports/{import_id}/approve"
)
def ai_data_import_approve(
    import_id: int,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.approve_import(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/ai-data/imports/{import_id}/reject"
)
def ai_data_import_reject(
    import_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_entry.reject_import(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
                reason=
                    payload.get(
                        "reason"
                    ),
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }





# ======================================================================
# THIP_MENU_MANAGER_V2_ROUTES
# ======================================================================

@router.get(
    "/api/v1/webpos/menu-v2/products"
)
def menu_v2_products(
    request: Request,
    branch_id: int = 1,
):
    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=menu_v2.list_products(
                conn,
                auth=user,
                branch_id=branch_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.patch(
    "/api/v1/webpos/menu-v2/products/bulk"
)
def menu_v2_bulk(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:
        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=menu_v2.bulk_update(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }





# ======================================================================
# THIP_AI_RECIPE_PREP_ROUTES_V18
# ======================================================================

@router.get(
    "/api/v1/webpos/ai-data/imports/{import_id}/recipe-prep"
)
def ai_recipe_prep_plan(
    import_id: int,
    request: Request,
    branch_id: int = 1,
):
    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_recipe_prep.plan(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/ai-data/recipe-units"
)
def ai_recipe_create_unit(
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_recipe_prep.create_unit(
                conn,
                auth=user,
                branch_id=branch_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }


@router.post(
    "/api/v1/webpos/ai-data/imports/{import_id}/recipe-prep/apply"
)
def ai_recipe_prep_apply(
    import_id: int,
    payload: dict,
    request: Request,
    branch_id: int = 1,
):
    _client_guard(
        request
    )

    try:

        with engine.begin() as conn:

            user=_auth(
                conn,
                request,
            )

            result=ai_recipe_prep.apply_master_data(
                conn,
                auth=user,
                branch_id=branch_id,
                import_id=import_id,
                payload=payload,
            )

    except PermissionError as exc:
        _permission_error(exc)

    except ValueError as exc:
        _value_error(exc)

    return {
        "status":"ok",
        "data":result,
    }



# ======================================================================
# THIP_KITCHEN_ROUTING_V1_1_ROUTES
# ======================================================================
from app import kitchen_routing_v1 as kitchen_routing_v1

class KitchenRoutingStationRequest(BaseModel):
    code: str
    name: str
    is_active: bool = True

class KitchenRoutingUpdateRequest(BaseModel):
    branch_id: int
    enabled: bool
    stations: list[KitchenRoutingStationRequest]

@router.get('/api/v1/webpos/kitchen-routing')
def web_kitchen_routing_get(branch_id: int, request: Request):
    try:
        with engine.begin() as conn:
            user=_auth(conn,request)
            result=kitchen_routing_v1.get_config(
                conn,actor_user_id=user['user_id'],branch_id=branch_id
            )
    except PermissionError as exc:
        _permission_error(exc)
    except ValueError as exc:
        _value_error(exc)
    return {'status':'ok','data':result}

@router.patch('/api/v1/webpos/kitchen-routing')
def web_kitchen_routing_update(payload: KitchenRoutingUpdateRequest, request: Request):
    _client_guard(request)
    try:
        with engine.begin() as conn:
            user=_auth(conn,request)
            result=kitchen_routing_v1.update_config(
                conn,
                actor_user_id=user['user_id'],
                branch_id=payload.branch_id,
                enabled=payload.enabled,
                stations=[x.model_dump() if hasattr(x,'model_dump') else x.dict() for x in payload.stations],
            )
    except PermissionError as exc:
        _permission_error(exc)
    except ValueError as exc:
        _value_error(exc)
    return {'status':'ok','data':result}


def _thip_rcpt_time(v):  # THIP_RECEIPT_TIME_V1
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    try:
        v = v or datetime.now(timezone.utc)
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%d/%m/%Y %H:%M")
    except Exception:
        return "-"
