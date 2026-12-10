from fastapi import FastAPI
from app.shift_finance import build_shift_financial_report
from sqlalchemy import create_engine, text
from dotenv import load_dotenv
import os

load_dotenv("/opt/thip/.env")

DATABASE_URL = os.environ["DATABASE_URL"]
engine = create_engine(DATABASE_URL, pool_pre_ping=True)

app = FastAPI(title="THIP API", version="0.1.0")

# THIP_POS_API_V1
from app.pos_routes import router as pos_router
# THIP_POS_INTERNAL_API_DISABLED_V1

# THIP_WEB_POS_ROUTER_V1
from app.web_pos_routes import router as web_pos_router
app.include_router(web_pos_router)
# THIP_POS_MINI_EXT_V1: API bổ sung cho Mini App
from app.pos_mini_ext import router as pos_mini_ext_router
app.include_router(pos_mini_ext_router)
from app.pos_admin import router as pos_admin_router  # THIP_POS_MODEL_V1
app.include_router(pos_admin_router)
from app.pos_print_wt32 import router as pos_print_wt32_router  # THIP_PRINT_WT32_V1
app.include_router(pos_print_wt32_router)
from app.pos13_ext import router as pos13_router, Pos13FeatureGuard  # THIP_POS13_V1
app.include_router(pos13_router)
app.add_middleware(Pos13FeatureGuard)
# Legacy actor_user_id routes disabled

@app.get("/health")
def health():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {
        "status": "ok",
        "service": "thip-api",
        "version": "0.1.0"
    }

@app.get("/")
def root():
    return {
        "name": "THIP",
        "message": "AI quản lý quán",
        "status": "running"
    }

from decimal import Decimal
from pydantic import BaseModel
from fastapi import HTTPException
from app.inventory_cost_bridge import confirm_inventory_detection


class InventoryConfirmRequest(BaseModel):
    ingredient_id: int
    quantity: Decimal
    unit_id: int
    user_id: int


@app.post("/api/v1/inventory/detections/{detection_id}/confirm")
def confirm_detection(detection_id: int, payload: InventoryConfirmRequest):
    try:
        with engine.begin() as conn:
            result = confirm_inventory_detection(
                conn=conn,
                detection_id=detection_id,
                ingredient_id=payload.ingredient_id,
                quantity=payload.quantity,
                unit_id=payload.unit_id,
                user_id=payload.user_id,
            )
        return {
            "status": "ok",
            "data": result,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Inventory confirmation failed: {type(exc).__name__}"
        )

from typing import Optional
from app.inventory_capture import (
    create_capture_session,
    create_ai_detection,
    list_pending_detections,
)


class CaptureSessionRequest(BaseModel):
    branch_id: int
    warehouse_id: int
    capture_type: str
    source: str = "web"
    user_id: Optional[int] = None
    telegram_chat_id: Optional[str] = None
    telegram_message_id: Optional[str] = None


class AIDetectionRequest(BaseModel):
    capture_session_id: int
    ingredient_id: Optional[int] = None
    detected_name: Optional[str] = None
    detected_quantity: Optional[Decimal] = None
    detected_unit_id: Optional[int] = None
    confidence: Optional[Decimal] = None


@app.post("/api/v1/inventory/capture-sessions")
def api_create_capture_session(payload: CaptureSessionRequest):
    with engine.begin() as conn:
        session_id = create_capture_session(
            conn=conn,
            branch_id=payload.branch_id,
            warehouse_id=payload.warehouse_id,
            capture_type=payload.capture_type,
            source=payload.source,
            user_id=payload.user_id,
            telegram_chat_id=payload.telegram_chat_id,
            telegram_message_id=payload.telegram_message_id,
        )

    return {
        "status": "ok",
        "capture_session_id": session_id,
    }


@app.post("/api/v1/inventory/ai-detections")
def api_create_ai_detection(payload: AIDetectionRequest):
    with engine.begin() as conn:
        detection_id = create_ai_detection(
            conn=conn,
            capture_session_id=payload.capture_session_id,
            ingredient_id=payload.ingredient_id,
            detected_name=payload.detected_name,
            detected_quantity=payload.detected_quantity,
            detected_unit_id=payload.detected_unit_id,
            confidence=payload.confidence,
        )

    return {
        "status": "ok",
        "detection_id": detection_id,
    }


@app.get("/api/v1/inventory/warehouses/{warehouse_id}/pending")
def api_pending_inventory(warehouse_id: int):
    with engine.connect() as conn:
        rows = list_pending_detections(conn, warehouse_id)

    return {
        "status": "ok",
        "count": len(rows),
        "data": rows,
    }

from datetime import datetime, date
from typing import Optional
from app.recipe_engine import create_recipe_version, recipe_for_datetime


class RecipeItemRequest(BaseModel):
    ingredient_id: int
    quantity: Decimal
    unit_id: Optional[int] = None
    waste_percent: Decimal = Decimal("0")


class RecipeVersionRequest(BaseModel):
    product_id: int
    name: str
    effective_from: datetime
    variant_id: Optional[int] = None
    user_id: Optional[int] = None
    reason: Optional[str] = None
    items: list[RecipeItemRequest]


@app.post("/api/v1/recipes/versions")
def api_create_recipe_version(payload: RecipeVersionRequest):
    with engine.begin() as conn:
        result = create_recipe_version(
            conn=conn,
            product_id=payload.product_id,
            name=payload.name,
            effective_from=payload.effective_from,
            variant_id=payload.variant_id,
            user_id=payload.user_id,
            reason=payload.reason,
            items=[x.model_dump() for x in payload.items],
        )

    return {"status": "ok", "data": result}


@app.get("/api/v1/products/{product_id}/recipe")
def api_get_recipe(
    product_id: int,
    at_time: datetime,
    variant_id: Optional[int] = None,
):
    with engine.connect() as conn:
        result = recipe_for_datetime(
            conn,
            product_id=product_id,
            variant_id=variant_id,
            at_time=at_time,
        )

    return {"status": "ok", "data": result}

from app.consumption_engine import theoretical_consumption_for_range


@app.get("/api/v1/reports/theoretical-consumption")
def api_theoretical_consumption(
    branch_id: int,
    start_time: datetime,
    end_time: datetime,
):
    with engine.connect() as conn:
        data = theoretical_consumption_for_range(
            conn=conn,
            branch_id=branch_id,
            start_time=start_time,
            end_time=end_time,
        )

    return {
        "status": "ok",
        "data": data,
    }

from app.daily_variance import daily_inventory_variance


@app.get("/api/v1/reports/daily-inventory-variance")
def api_daily_inventory_variance(
    branch_id: int,
    warehouse_id: int,
    start_time: datetime,
    end_time: datetime,
):
    with engine.connect() as conn:
        data = daily_inventory_variance(
            conn=conn,
            branch_id=branch_id,
            warehouse_id=warehouse_id,
            start_time=start_time,
            end_time=end_time,
        )

    return {
        "status": "ok",
        "data": data,
    }

from app.daily_report import build_daily_loss_report


@app.get("/api/v1/reports/daily-loss")
def api_daily_loss_report(
    branch_id: int,
    warehouse_id: int,
    start_time: datetime,
    end_time: datetime,
):
    with engine.connect() as conn:
        report = build_daily_loss_report(
            conn=conn,
            branch_id=branch_id,
            warehouse_id=warehouse_id,
            start_time=start_time,
            end_time=end_time,
        )

    return {
        "status": "ok",
        "has_anomaly": report["has_anomaly"],
        "text": report["text"],
        "data": report["rows"],
    }

from app.loss_investigator import investigate_loss


@app.get("/api/v1/control/investigate")
def api_investigate_loss(
    branch_id: int,
    warehouse_id: int,
    ingredient_id: int,
    start_time: datetime,
    end_time: datetime,
):
    with engine.begin() as conn:
        data = investigate_loss(
            conn=conn,
            branch_id=branch_id,
            warehouse_id=warehouse_id,
            ingredient_id=ingredient_id,
            start_time=start_time,
            end_time=end_time,
            persist=True,
        )

    return {
        "status": "ok",
        "data": data,
    }


# THIP_SHIFT_FINANCE_API_V1
@app.get("/api/v1/reports/shift-finance")
def shift_finance_report(
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date: str,
):
    from datetime import date

    parsed_date = date.fromisoformat(
        business_date
    )

    with engine.begin() as conn:
        result = build_shift_financial_report(
            conn,
            branch_id=branch_id,
            warehouse_id=warehouse_id,
            shift_id=shift_id,
            business_date=parsed_date,
        )

    return {
        "status": "ok",
        "data": result,
    }


# THIP_PURCHASE_API_V1
from app.purchase_service import (
    purchase_preview,
    receive_purchase_safe,
    list_recent_purchases,
)


class PurchasePreviewRequest(BaseModel):
    warehouse_id: int
    ingredient_id: int
    quantity: Decimal
    unit_id: int
    unit_price: Decimal


class PurchaseReceiveRequest(BaseModel):
    warehouse_id: int
    ingredient_id: int
    quantity: Decimal
    unit_id: int
    unit_price: Decimal
    supplier_name: Optional[str] = None
    invoice_no: Optional[str] = None
    note: Optional[str] = None
    created_by: Optional[int] = None


def _json_decimal(value):
    if isinstance(value, Decimal):
        return str(value)

    if isinstance(value, dict):
        return {
            k: _json_decimal(v)
            for k, v in value.items()
        }

    if isinstance(value, list):
        return [
            _json_decimal(v)
            for v in value
        ]

    return value


@app.post("/api/v1/purchases/preview")
def api_purchase_preview(
    payload: PurchasePreviewRequest
):
    try:
        with engine.connect() as conn:
            result = purchase_preview(
                conn,
                warehouse_id=
                    payload.warehouse_id,
                ingredient_id=
                    payload.ingredient_id,
                quantity=
                    payload.quantity,
                unit_id=
                    payload.unit_id,
                unit_price=
                    payload.unit_price,
            )

        return {
            "status": "ok",
            "data": _json_decimal(
                result
            ),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@app.post("/api/v1/purchases/receive")
def api_receive_purchase(
    payload: PurchaseReceiveRequest
):
    # THIP_DIRECT_PURCHASE_DISABLED_V22
    raise HTTPException(
        status_code=409,
        detail=(
            "Nhập hàng trực tiếp đã bị khóa. "
            "Hãy tạo purchase draft rồi xác nhận."
        ),
    )

    try:
        with engine.begin() as conn:
            result = receive_purchase_safe(
                conn,
                warehouse_id=
                    payload.warehouse_id,
                ingredient_id=
                    payload.ingredient_id,
                quantity=
                    payload.quantity,
                unit_id=
                    payload.unit_id,
                unit_price=
                    payload.unit_price,
                supplier_name=
                    payload.supplier_name,
                invoice_no=
                    payload.invoice_no,
                note=
                    payload.note,
                created_by=
                    payload.created_by,
            )

        return {
            "status": "ok",
            "data": _json_decimal(
                result
            ),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@app.get("/api/v1/purchases/recent")
def api_recent_purchases(
    warehouse_id: int,
    limit: int = 20,
):
    with engine.connect() as conn:
        rows = list_recent_purchases(
            conn,
            warehouse_id=warehouse_id,
            limit=min(
                max(limit, 1),
                100
            ),
        )

    return {
        "status": "ok",
        "count": len(rows),
        "data": _json_decimal(rows),
    }


# THIP_PURCHASE_API_V2

from app.purchase_v2 import (
    create_supplier,
    list_suppliers,
    get_draft,
    update_pending_draft,
    draft_preview,
    purchase_receipt_detail,
    purchase_summary,
)


class SupplierCreateRequest(BaseModel):
    store_id: Optional[int] = None
    code: Optional[str] = None
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    tax_code: Optional[str] = None
    note: Optional[str] = None


class PurchaseDraftUpdateRequest(BaseModel):
    quantity: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    invoice_no: Optional[str] = None
    note: Optional[str] = None
    actor_id: Optional[int] = None


@app.post("/api/v1/suppliers")
def api_create_supplier(
    payload: SupplierCreateRequest
):
    try:
        with engine.begin() as conn:
            row = create_supplier(
                conn,
                store_id=payload.store_id,
                code=payload.code,
                name=payload.name,
                phone=payload.phone,
                email=payload.email,
                address=payload.address,
                tax_code=payload.tax_code,
                note=payload.note,
            )

        return {
            "status": "ok",
            "data": _json_decimal(row),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@app.get("/api/v1/suppliers")
def api_list_suppliers(
    store_id: Optional[int] = None,
    limit: int = 50,
):
    with engine.connect() as conn:
        rows = list_suppliers(
            conn,
            store_id=store_id,
            limit=limit,
        )

    return {
        "status": "ok",
        "count": len(rows),
        "data": _json_decimal(rows),
    }


@app.get("/api/v1/purchase-drafts/{draft_id}")
def api_purchase_draft(
    draft_id: int
):
    with engine.connect() as conn:
        row = get_draft(
            conn,
            draft_id,
        )

    if not row:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy draft.",
        )

    return {
        "status": "ok",
        "data": _json_decimal(row),
    }


@app.patch("/api/v1/purchase-drafts/{draft_id}")
def api_update_purchase_draft(
    draft_id: int,
    payload: PurchaseDraftUpdateRequest
):
    try:
        with engine.begin() as conn:
            row = update_pending_draft(
                conn,
                draft_id=draft_id,
                quantity=payload.quantity,
                unit_price=payload.unit_price,
                supplier_id=payload.supplier_id,
                supplier_name=payload.supplier_name,
                invoice_no=payload.invoice_no,
                note=payload.note,
                actor_id=payload.actor_id,
            )

        return {
            "status": "ok",
            "data": _json_decimal(row),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )


@app.get("/api/v1/purchase-drafts/{draft_id}/preview")
def api_purchase_draft_preview(
    draft_id: int
):
    try:
        with engine.connect() as conn:
            result = draft_preview(
                conn,
                draft_id,
            )

        return {
            "status": "ok",
            "data": _json_decimal(result),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail=str(exc),
        )


@app.get("/api/v1/purchases/{receipt_id}")
def api_purchase_receipt_detail(
    receipt_id: int
):
    with engine.connect() as conn:
        result = purchase_receipt_detail(
            conn,
            receipt_id,
        )

    if not result:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy phiếu nhập.",
        )

    return {
        "status": "ok",
        "data": _json_decimal(result),
    }


@app.get("/api/v1/reports/purchases")
def api_purchase_summary(
    warehouse_id: int,
    start_date: str,
    end_date: str,
):
    try:
        sd = date.fromisoformat(
            start_date
        )

        ed = date.fromisoformat(
            end_date
        )

    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Ngày phải theo YYYY-MM-DD.",
        )

    if ed < sd:
        raise HTTPException(
            status_code=400,
            detail="end_date nhỏ hơn start_date.",
        )

    with engine.connect() as conn:
        result = purchase_summary(
            conn,
            warehouse_id=warehouse_id,
            start_date=sd,
            end_date=ed,
        )

    return {
        "status": "ok",
        "data": _json_decimal(result),
    }



# THIP_PURCHASE_SAFE_API_V22

from app.purchase_draft import (
    create_purchase_draft,
)

from app.purchase_v2 import (
    confirm_draft_v2,
    cancel_draft_v2,
)


class PurchaseDraftCreateV22Request(BaseModel):
    warehouse_id: int
    ingredient_id: int
    quantity: Decimal
    unit_id: int
    unit_price: Decimal

    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    invoice_no: Optional[str] = None
    note: Optional[str] = None

    created_by: Optional[int] = None


class PurchaseDraftActionV22Request(BaseModel):
    actor_id: Optional[int] = None


@app.post("/api/v1/purchase-drafts")
def api_create_purchase_draft_v22(
    payload: PurchaseDraftCreateV22Request
):
    try:
        with engine.begin() as conn:

            internal_user = None

            if payload.created_by is not None:
                exists = conn.execute(
                    text("""
                        SELECT id
                        FROM users
                        WHERE id=:id
                    """),
                    {
                        "id": payload.created_by,
                    },
                ).scalar()

                if exists:
                    internal_user = int(exists)

            supplier_name = (
                payload.supplier_name
            )

            if payload.supplier_id is not None:

                supplier = conn.execute(
                    text("""
                        SELECT id, name
                        FROM suppliers
                        WHERE id=:id
                          AND is_active=true
                    """),
                    {
                        "id":
                            payload.supplier_id,
                    },
                ).mappings().first()

                if not supplier:
                    raise ValueError(
                        "Nhà cung cấp không tồn tại."
                    )

                supplier_name = (
                    supplier["name"]
                )

            created = create_purchase_draft(
                conn,
                warehouse_id=
                    payload.warehouse_id,
                ingredient_id=
                    payload.ingredient_id,
                quantity=
                    payload.quantity,
                unit_id=
                    payload.unit_id,
                unit_price=
                    payload.unit_price,
                supplier_name=
                    supplier_name,
                invoice_no=
                    payload.invoice_no,
                note=
                    payload.note,
                created_by=
                    internal_user,
            )

            draft_id = (
                created["draft"]["id"]
            )

            if payload.supplier_id is not None:

                update_pending_draft(
                    conn,
                    draft_id=draft_id,
                    supplier_id=
                        payload.supplier_id,
                    actor_id=None,
                )

            result = draft_preview(
                conn,
                draft_id,
            )

        return {
            "status": "ok",
            "message":
                "Draft đã tạo. Tồn kho chưa thay đổi.",
            "data":
                _json_decimal(result),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )


@app.post(
    "/api/v1/purchase-drafts/{draft_id}/confirm"
)
def api_confirm_purchase_draft_v22(
    draft_id: int,
    payload: PurchaseDraftActionV22Request
):
    try:
        with engine.begin() as conn:

            result = confirm_draft_v2(
                conn,
                draft_id=draft_id,
                actor_id=payload.actor_id,
            )

        return {
            "status": "ok",
            "data":
                _json_decimal(result),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )


@app.post(
    "/api/v1/purchase-drafts/{draft_id}/cancel"
)
def api_cancel_purchase_draft_v22(
    draft_id: int,
    payload: PurchaseDraftActionV22Request
):
    try:
        with engine.begin() as conn:

            result = cancel_draft_v2(
                conn,
                draft_id=draft_id,
                actor_id=payload.actor_id,
            )

        return {
            "status": "ok",
            "data":
                _json_decimal(result),
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        )

