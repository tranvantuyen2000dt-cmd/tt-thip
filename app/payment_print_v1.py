from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
from decimal import Decimal
from io import BytesIO

import html
import inspect
import json
import re
import secrets
import unicodedata

import qrcode

from sqlalchemy import text

from app.pos_service import (
    POS_SOURCE,
    _actor,
    _audit,
)

import app.pos_ops_v3 as ops


ZERO=Decimal("0")


def D(value):
    if value is None:
        return ZERO

    if isinstance(
        value,
        Decimal,
    ):
        return value

    return Decimal(
        str(value)
    )


def actor_id(auth):
    if isinstance(
        auth,
        dict,
    ):
        for key in (
            "user_id",
            "id",
        ):
            value=auth.get(
                key
            )

            if value is not None:
                return int(value)

    for key in (
        "user_id",
        "id",
    ):
        value=getattr(
            auth,
            key,
            None,
        )

        if value is not None:
            return int(value)

    raise ValueError(
        "Không xác định được người dùng."
    )


def branch_ctx(
    conn,
    branch_id,
):
    row=conn.execute(
        text("""
            SELECT
                b.id AS branch_id,
                b.name AS branch_name,
                b.store_id,

                s.name AS store_name,
                s.organization_id

            FROM branches b

            JOIN stores s
              ON s.id=b.store_id

            WHERE b.id=:branch_id
        """),
        {
            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy chi nhánh."
        )

    return dict(row)


def permit(
    conn,
    *,
    user_id,
    branch_id,
    permission,
):
    return _actor(
        conn,
        actor_user_id=
            int(user_id),

        permission_code=
            permission,

        branch_id=
            int(branch_id),
    )


def audit(
    conn,
    *,
    actor,
    branch_id,
    action,
    entity_type,
    entity_id,
    after=None,
):
    return _audit(
        conn,
        actor=actor,

        branch_id=
            int(branch_id),

        action=action,

        entity_type=
            entity_type,

        entity_id=
            entity_id,

        after=
            after,
    )


def _setting_row(
    conn,
    branch_id,
):
    conn.execute(
        text("""
            INSERT INTO pos_payment_settings(
                branch_id
            )
            VALUES(
                :branch_id
            )

            ON CONFLICT(branch_id)
            DO NOTHING
        """),
        {
            "branch_id":
                int(branch_id),
        },
    )

    conn.execute(
        text("""
            INSERT INTO pos_print_settings(
                branch_id
            )
            VALUES(
                :branch_id
            )

            ON CONFLICT(branch_id)
            DO NOTHING
        """),
        {
            "branch_id":
                int(branch_id),
        },
    )

    return dict(
        conn.execute(
            text("""
                SELECT
                    p.*,

                    pr.receipt_width_mm,
                    pr.receipt_auto_open,
                    pr.kitchen_mode

                FROM pos_payment_settings p

                JOIN pos_print_settings pr
                  ON pr.branch_id=
                     p.branch_id

                WHERE p.branch_id=
                      :branch_id
            """),
            {
                "branch_id":
                    int(branch_id),
            },
        ).mappings().one()
    )


def get_settings(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="pos.pay",
    )

    result=_setting_row(
        conn,
        branch_id,
    )

    result["configured"]=bool(
        result.get(
            "bank_bin"
        )
        and result.get(
            "bank_account"
        )
    )

    return result


def update_settings(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=actor_id(
        auth
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission=
            "pos.payment.settings",
    )

    bank_bin=str(
        payload.get(
            "bank_bin"
        )
        or ""
    ).strip()

    account=str(
        payload.get(
            "bank_account"
        )
        or ""
    ).strip()

    account_name=str(
        payload.get(
            "bank_account_name"
        )
        or ""
    ).strip()

    prefix=str(
        payload.get(
            "qr_note_prefix"
        )
        or "THIP"
    ).strip().upper()

    enabled=bool(
        payload.get(
            "qr_enabled",
            True,
        )
    )

    if bank_bin:

        if not re.fullmatch(
            r"\d{6,12}",
            bank_bin,
        ):
            raise ValueError(
                "BIN ngân hàng phải là 6-12 chữ số."
            )

    if account:

        if not re.fullmatch(
            r"[A-Za-z0-9]{4,50}",
            account,
        ):
            raise ValueError(
                "Số tài khoản không hợp lệ."
            )

    if enabled and (
        not bank_bin
        or not account
    ):
        raise ValueError(
            "Muốn bật VietQR phải có BIN và số tài khoản."
        )

    if len(prefix) > 20:
        raise ValueError(
            "Tiền tố nội dung chuyển khoản quá dài."
        )

    conn.execute(
        text("""
            UPDATE pos_payment_settings

            SET
                qr_enabled=
                    :enabled,

                bank_bin=
                    :bank_bin,

                bank_account=
                    :bank_account,

                bank_account_name=
                    :bank_account_name,

                qr_note_prefix=
                    :prefix,

                updated_by=
                    :user_id,

                updated_at=
                    now()

            WHERE branch_id=
                  :branch_id
        """),
        {
            "branch_id":
                int(branch_id),

            "enabled":
                enabled,

            "bank_bin":
                bank_bin
                or None,

            "bank_account":
                account
                or None,

            "bank_account_name":
                account_name
                or None,

            "prefix":
                prefix
                or "THIP",

            "user_id":
                uid,
        },
    )

    width=int(
        payload.get(
            "receipt_width_mm",
            80,
        )
    )

    if width not in (
        58,
        80,
    ):
        raise ValueError(
            "Khổ bill chỉ hỗ trợ 58 hoặc 80 mm."
        )

    conn.execute(
        text("""
            UPDATE pos_print_settings

            SET
                receipt_width_mm=
                    :width,

                receipt_auto_open=
                    :auto_open,

                kitchen_mode=
                    :kitchen_mode,

                updated_by=
                    :user_id,

                updated_at=
                    now()

            WHERE branch_id=
                  :branch_id
        """),
        {
            "branch_id":
                int(branch_id),

            "width":
                width,

            "auto_open":
                bool(
                    payload.get(
                        "receipt_auto_open",
                        True,
                    )
                ),

            "kitchen_mode":
                str(
                    payload.get(
                        "kitchen_mode"
                    )
                    or "BROWSER"
                ).upper(),

            "user_id":
                uid,
        },
    )

    result=_setting_row(
        conn,
        branch_id,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action=
            "POS_PAYMENT_PRINT_SETTINGS_UPDATED",
        entity_type=
            "pos_payment_settings",
        entity_id=
            branch_id,
        after={
            "qr_enabled":
                result[
                    "qr_enabled"
                ],

            "bank_bin":
                result[
                    "bank_bin"
                ],

            "bank_account":
                result[
                    "bank_account"
                ],

            "receipt_width_mm":
                result[
                    "receipt_width_mm"
                ],
        },
    )

    return result


# ======================================================================
# VIETQR
# ======================================================================

def _tlv(
    tag,
    value,
):
    value=str(
        value
    )

    if len(value) > 99:
        raise ValueError(
            "VietQR field quá dài."
        )

    return (
        str(tag)
        +f"{len(value):02d}"
        +value
    )


def _ascii_note(
    value,
):
    value=unicodedata.normalize(
        "NFKD",
        str(value or ""),
    )

    value="".join(
        c
        for c in value
        if not unicodedata.combining(
            c
        )
    )

    value=re.sub(
        r"[^A-Za-z0-9 ]+",
        "",
        value,
    )

    value=re.sub(
        r"\s+",
        " ",
        value,
    ).strip().upper()

    return value[:25]


def _crc16_ccitt(
    payload: bytes,
):
    crc=0xFFFF

    for byte in payload:

        crc ^= (
            byte << 8
        )

        for _ in range(8):

            if crc & 0x8000:
                crc=(
                    (crc << 1)
                    ^0x1021
                ) & 0xFFFF

            else:
                crc=(
                    crc << 1
                ) & 0xFFFF

    return f"{crc:04X}"


def amount_text(
    amount,
):
    amount=D(
        amount
    ).quantize(
        Decimal("0.01")
    )

    txt=format(
        amount,
        "f",
    )

    if "." in txt:
        txt=txt.rstrip(
            "0"
        ).rstrip(
            "."
        )

    return txt


def vietqr_payload(
    *,
    bank_bin,
    bank_account,
    amount,
    content,
):
    account_info=(
        _tlv(
            "00",
            bank_bin,
        )
        +_tlv(
            "01",
            bank_account,
        )
    )

    merchant=(
        _tlv(
            "00",
            "A000000727",
        )
        +_tlv(
            "01",
            account_info,
        )
        +_tlv(
            "02",
            "QRIBFTTA",
        )
    )

    additional=_tlv(
        "08",
        _ascii_note(
            content
        ),
    )

    payload=(
        _tlv(
            "00",
            "01",
        )
        +_tlv(
            "01",
            "12",
        )
        +_tlv(
            "38",
            merchant,
        )
        +_tlv(
            "53",
            "704",
        )
        +_tlv(
            "54",
            amount_text(
                amount
            ),
        )
        +_tlv(
            "58",
            "VN",
        )
        +_tlv(
            "62",
            additional,
        )
        +"6304"
    )

    return (
        payload
        +_crc16_ccitt(
            payload.encode(
                "ascii"
            )
        )
    )


def qr_png(
    payload,
):
    qr=qrcode.QRCode(
        version=None,

        error_correction=
            qrcode.constants.ERROR_CORRECT_M,

        box_size=10,

        border=4,
    )

    qr.add_data(
        payload
    )

    qr.make(
        fit=True
    )

    image=qr.make_image(
        fill_color="black",
        back_color="white",
    )

    buffer=BytesIO()

    image.save(
        buffer,
        format="PNG",
    )

    return buffer.getvalue()


# ======================================================================
# SESSION / PAYMENT
# ======================================================================

def open_sessions(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="pos.pay",
    )

    rows=conn.execute(
        text("""
            SELECT
                ds.id AS session_id,
                ds.session_code,
                ds.status,
                ds.opened_at,

                t.name AS table_name,
                t.code AS table_code,

                COUNT(o.id)
                    FILTER(
                        WHERE o.status
                              NOT IN (
                                  'cancelled',
                                  'paid'
                              )
                    )
                    AS active_order_count,

                COALESCE(
                    SUM(
                        CASE
                            WHEN o.status
                                 NOT IN (
                                     'cancelled',
                                     'paid'
                                 )

                            THEN o.grand_total

                            ELSE 0
                        END
                    ),
                    0
                ) AS amount_due,

                ARRAY_REMOVE(
                    ARRAY_AGG(
                        o.id
                        ORDER BY o.id
                    )
                    FILTER(
                        WHERE o.status
                              NOT IN (
                                  'cancelled',
                                  'paid'
                              )
                    ),
                    NULL
                ) AS order_ids

            FROM dining_sessions ds

            LEFT JOIN restaurant_tables t
              ON t.id=ds.table_id

            LEFT JOIN orders o
              ON o.dining_session_id=
                 ds.id

            WHERE ds.branch_id=
                  :branch_id

              AND ds.status='open'

              AND ds.source=
                  :source

            GROUP BY
                ds.id,
                t.id

            ORDER BY
                ds.opened_at,
                ds.id
        """),
        {
            "branch_id":
                int(branch_id),

            "source":
                POS_SOURCE,
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def _session_due(
    conn,
    *,
    branch_id,
    session_id,
):
    # THIP_PAYMENT_SESSION_LOCK_FIX_V11
    #
    # PostgreSQL does not allow FOR UPDATE on
    # an aggregate/GROUP BY query.
    #
    # Lock the session row first, then calculate
    # the amount in a separate aggregate query.

    session=conn.execute(
        text("""
            SELECT
                id,
                session_code,
                status,
                source

            FROM dining_sessions

            WHERE id=:session_id
              AND branch_id=:branch_id

            FOR UPDATE
        """),
        {
            "session_id":
                int(session_id),

            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not session:
        raise ValueError(
            "Không tìm thấy phiên bán hàng."
        )

    if session["status"] != "open":
        raise ValueError(
            "Phiên không còn mở."
        )

    if session["source"] != POS_SOURCE:
        raise ValueError(
            "Chỉ hỗ trợ phiên POS hiện hành."
        )

    amount=conn.execute(
        text("""
            SELECT
                COALESCE(
                    SUM(grand_total),
                    0
                )

            FROM orders

            WHERE dining_session_id=
                  :session_id

              AND status NOT IN (
                  'cancelled',
                  'paid'
              )
        """),
        {
            "session_id":
                int(session_id),
        },
    ).scalar_one()

    amount=D(amount)

    if amount <= 0:
        raise ValueError(
            "Phiên không có số tiền cần thanh toán."
        )

    return {
        **dict(session),
        "amount_due":
            amount,
    }


def create_intent(
    conn,
    *,
    auth,
    branch_id,
    session_id,
    request_id,
):
    uid=actor_id(
        auth
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="pos.pay",
    )

    request_id=str(
        request_id
        or ""
    ).strip()

    if not request_id:
        raise ValueError(
            "Thiếu request_id."
        )

    existing=conn.execute(
        text("""
            SELECT *
            FROM pos_payment_intents

            WHERE branch_id=
                  :branch_id

              AND request_id=
                  :request_id
        """),
        {
            "branch_id":
                int(branch_id),

            "request_id":
                request_id,
        },
    ).mappings().first()

    if existing:
        return {
            **dict(existing),

            "idempotent":
                True,
        }

    settings=_setting_row(
        conn,
        branch_id,
    )

    if not settings[
        "qr_enabled"
    ]:
        raise ValueError(
            "VietQR chưa được bật."
        )

    if (
        not settings[
            "bank_bin"
        ]
        or not settings[
            "bank_account"
        ]
    ):
        raise ValueError(
            "Chưa cấu hình ngân hàng."
        )

    session=_session_due(
        conn,
        branch_id=branch_id,
        session_id=session_id,
    )

    suffix=secrets.token_hex(
        2
    ).upper()

    prefix=_ascii_note(
        settings[
            "qr_note_prefix"
        ]
        or "THIP"
    )

    transfer_content=_ascii_note(
        f"{prefix} "
        f"{session['session_code']} "
        f"{suffix}"
    )

    row=conn.execute(
        text("""
            INSERT INTO pos_payment_intents(
                branch_id,
                dining_session_id,
                request_id,
                method,
                amount,
                transfer_content,
                status,
                expires_at,
                created_by
            )
            VALUES(
                :branch_id,
                :session_id,
                :request_id,
                'QR',
                :amount,
                :transfer_content,
                'PENDING',
                now()
                + interval '15 minutes',
                :created_by
            )
            RETURNING *
        """),
        {
            "branch_id":
                int(branch_id),

            "session_id":
                int(session_id),

            "request_id":
                request_id,

            "amount":
                session[
                    "amount_due"
                ],

            "transfer_content":
                transfer_content,

            "created_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action=
            "POS_QR_PAYMENT_INTENT_CREATED",
        entity_type=
            "pos_payment_intent",
        entity_id=
            row["id"],
        after={
            "session_id":
                int(session_id),

            "amount":
                str(
                    row[
                        "amount"
                    ]
                ),

            "transfer_content":
                transfer_content,
        },
    )

    return {
        **dict(row),

        "bank_bin":
            settings[
                "bank_bin"
            ],

        "bank_account":
            settings[
                "bank_account"
            ],

        "bank_account_name":
            settings[
                "bank_account_name"
            ],

        "idempotent":
            False,
    }


def intent(
    conn,
    *,
    auth,
    intent_id,
):
    uid=actor_id(
        auth
    )

    row=conn.execute(
        text("""
            SELECT *
            FROM pos_payment_intents
            WHERE id=:id
        """),
        {
            "id":
                int(intent_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy yêu cầu QR."
        )

    permit(
        conn,
        user_id=uid,
        branch_id=
            row["branch_id"],
        permission="pos.pay",
    )

    return dict(row)


def intent_qr_png(
    conn,
    *,
    auth,
    intent_id,
):
    row=intent(
        conn,
        auth=auth,
        intent_id=intent_id,
    )

    settings=_setting_row(
        conn,
        row["branch_id"],
    )

    payload=vietqr_payload(
        bank_bin=
            settings[
                "bank_bin"
            ],

        bank_account=
            settings[
                "bank_account"
            ],

        amount=
            row[
                "amount"
            ],

        content=
            row[
                "transfer_content"
            ],
    )

    return qr_png(
        payload
    )


def _call(
    func,
    conn,
    values,
):
    sig=inspect.signature(
        func
    )

    kwargs={}

    for param in sig.parameters.values():

        if param.name in (
            "conn",
            "connection",
            "db",
        ):
            continue

        if param.name in values:
            kwargs[
                param.name
            ]=values[
                param.name
            ]

            continue

        if (
            param.default
            is inspect._empty

            and param.kind
            not in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            )
        ):
            raise RuntimeError(
                "Không map được tham số bắt buộc "
                f"{func.__name__}.{param.name}"
            )

    return func(
        conn,
        **kwargs,
    )


def enqueue_print_job(
    conn,
    *,
    branch_id,
    job_type,
    reference_type,
    reference_id,
    request_id,
    created_by=None,
    payload=None,
):
    row=conn.execute(
        text("""
            INSERT INTO pos_print_jobs(
                branch_id,
                job_type,
                reference_type,
                reference_id,
                request_id,
                payload,
                status,
                created_by
            )
            VALUES(
                :branch_id,
                :job_type,
                :reference_type,
                :reference_id,
                :request_id,
                CAST(
                    :payload
                    AS JSONB
                ),
                'PENDING',
                :created_by
            )

            ON CONFLICT(
                branch_id,
                request_id
            )

            DO UPDATE SET
                request_id=
                    EXCLUDED.request_id

            RETURNING *
        """),
        {
            "branch_id":
                int(branch_id),

            "job_type":
                job_type,

            "reference_type":
                reference_type,

            "reference_id":
                int(reference_id),

            "request_id":
                request_id,

            "payload":
                json.dumps(
                    payload or {},
                    ensure_ascii=False,
                    default=str,
                ),

            "created_by":
                created_by,
        },
    ).mappings().one()

    return dict(row)


def pay_intent(
    conn,
    *,
    auth,
    intent_id,
):
    uid=actor_id(
        auth
    )

    row=conn.execute(
        text("""
            SELECT *
            FROM pos_payment_intents

            WHERE id=:id

            FOR UPDATE
        """),
        {
            "id":
                int(intent_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy yêu cầu QR."
        )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=
            row["branch_id"],
        permission="pos.pay",
    )

    if row["status"] == "PAID":
        return {
            **dict(row),

            "idempotent":
                True,
        }

    if row["status"] != "PENDING":
        raise ValueError(
            "Yêu cầu QR không còn chờ thanh toán."
        )

    now=conn.execute(
        text(
            "SELECT now()"
        )
    ).scalar_one()

    if (
        row["expires_at"]
        and now > row[
            "expires_at"
        ]
    ):
        raise ValueError(
            "QR đã hết hạn. Hãy tạo QR mới."
        )

    current=_session_due(
        conn,
        branch_id=
            row["branch_id"],
        session_id=
            row[
                "dining_session_id"
            ],
    )

    if D(
        current[
            "amount_due"
        ]
    ) != D(
        row["amount"]
    ):
        raise ValueError(
            "Số tiền đơn đã thay đổi. "
            "Hãy tạo lại QR."
        )

    result=_call(
        ops.pay_session_safe,
        conn,
        {
            "actor_user_id":
                uid,

            "user_id":
                uid,

            "created_by":
                uid,

            "session_id":
                int(
                    row[
                        "dining_session_id"
                    ]
                ),

            "dining_session_id":
                int(
                    row[
                        "dining_session_id"
                    ]
                ),

            "method":
                "QR",

            "payment_method":
                "QR",

            "amount":
                D(
                    row[
                        "amount"
                    ]
                ),

            "request_id":
                row[
                    "request_id"
                ],

            "idempotency_key":
                row[
                    "request_id"
                ],

            "note":
                row[
                    "transfer_content"
                ],
        },
    )

    payment=conn.execute(
        text("""
            SELECT *
            FROM payments

            WHERE dining_session_id=
                  :session_id

              AND request_id=
                  :request_id

              AND status='completed'

            ORDER BY id DESC
            LIMIT 1
        """),
        {
            "session_id":
                int(
                    row[
                        "dining_session_id"
                    ]
                ),

            "request_id":
                row[
                    "request_id"
                ],
        },
    ).mappings().first()

    if not payment:
        raise RuntimeError(
            "Payment Core đã chạy nhưng "
            "không tìm thấy payment completed."
        )

    crm_result=None

    crm_table=conn.execute(
        text("""
            SELECT to_regclass(
                'public.customers'
            )
        """)
    ).scalar_one()

    if crm_table:

        try:
            import app.crm_v1 as crm

            crm_result=(
                crm.finalize_after_payment(
                    conn,

                    actor_user_id=
                        uid,

                    session_id=
                        int(
                            row[
                                "dining_session_id"
                            ]
                        ),

                    request_id=
                        row[
                            "request_id"
                        ],
                )
            )

        except ImportError:
            crm_result=None

    updated=conn.execute(
        text("""
            UPDATE pos_payment_intents

            SET
                status='PAID',

                payment_id=
                    :payment_id,

                paid_at=
                    now()

            WHERE id=:id

            RETURNING *
        """),
        {
            "payment_id":
                payment["id"],

            "id":
                row["id"],
        },
    ).mappings().one()

    print_job=enqueue_print_job(
        conn,

        branch_id=
            row["branch_id"],

        job_type=
            "RECEIPT",

        reference_type=
            "DINING_SESSION",

        reference_id=
            row[
                "dining_session_id"
            ],

        request_id=
            (
                "RECEIPT-PAYMENT-"
                +str(
                    payment[
                        "id"
                    ]
                )
            ),

        created_by=
            uid,

        payload={
            "payment_id":
                payment[
                    "id"
                ],

            "amount":
                str(
                    payment[
                        "amount"
                    ]
                ),
        },
    )

    audit(
        conn,
        actor=actor,
        branch_id=
            row["branch_id"],
        action=
            "POS_QR_PAYMENT_CONFIRMED",
        entity_type=
            "payment",
        entity_id=
            payment["id"],
        after={
            "intent_id":
                row["id"],

            "amount":
                str(
                    row[
                        "amount"
                    ]
                ),

            "transfer_content":
                row[
                    "transfer_content"
                ],
        },
    )

    return {
        "intent":
            dict(updated),

        "payment":
            dict(payment),

        "payment_core":
            result,

        "crm":
            crm_result,

        "print_job":
            print_job,

        "idempotent":
            False,
    }


# ======================================================================
# RECEIPT / KITCHEN DATA
# ======================================================================

def _table_columns(
    conn,
    table_name,
):
    return {
        x
        for x in conn.execute(
            text("""
                SELECT column_name

                FROM information_schema.columns

                WHERE table_schema='public'
                  AND table_name=:table_name
            """),
            {
                "table_name":
                    table_name,
            },
        ).scalars()
    }


def receipt_data(
    conn,
    *,
    auth=None,
    session_id,
):
    # THIP_PRINT_INTERNAL_AUTH_V1
    uid=(
        actor_id(auth)
        if auth is not None
        else None
    )

    header=conn.execute(
        text("""
            SELECT
                ds.id AS session_id,
                ds.session_code,
                ds.status,
                ds.opened_at,
                ds.closed_at,

                ds.branch_id,

                t.name AS table_name,
                t.code AS table_code,

                b.name AS branch_name,

                s.name AS store_name

            FROM dining_sessions ds

            JOIN branches b
              ON b.id=ds.branch_id

            JOIN stores s
              ON s.id=b.store_id

            LEFT JOIN restaurant_tables t
              ON t.id=ds.table_id

            WHERE ds.id=:session_id
        """),
        {
            "session_id":
                int(session_id),
        },
    ).mappings().first()

    if not header:
        raise ValueError(
            "Không tìm thấy phiên."
        )

    if auth is not None:

        permit(
            conn,
            user_id=uid,
            branch_id=
                header[
                    "branch_id"
                ],
            permission="pos.view",
        )

    orders=conn.execute(
        text("""
            SELECT
                id,
                order_no,
                status,
                subtotal,
                discount_total,
                grand_total,
                created_at

            FROM orders

            WHERE dining_session_id=
                  :session_id

              AND status<>'cancelled'

            ORDER BY id
        """),
        {
            "session_id":
                int(session_id),
        },
    ).mappings().all()

    order_ids=[
        int(
            x["id"]
        )
        for x in orders
    ]

    items=[]

    if order_ids:

        cols=_table_columns(
            conn,
            "order_items",
        )

        extras=[]

        if "variant_id" in cols:
            extras.append(
                """
                pv.name
                    AS variant_name
                """
            )

        else:
            extras.append(
                """
                NULL::text
                    AS variant_name
                """
            )

        if "unit_price" in cols:
            extras.append(
                "oi.unit_price"
            )

        else:
            extras.append(
                """
                NULL::numeric
                    AS unit_price
                """
            )

        if "line_total" in cols:
            extras.append(
                "oi.line_total"
            )

        else:
            extras.append(
                """
                NULL::numeric
                    AS line_total
                """
            )

        if "note" in cols:
            extras.append(
                "oi.note"
            )

        else:
            extras.append(
                """
                NULL::text
                    AS note
                """
            )

        if "status" in cols:
            extras.append(
                "oi.status"
            )

        else:
            extras.append(
                """
                NULL::text
                    AS status
                """
            )

        variant_join=(
            """
            LEFT JOIN product_variants pv
              ON pv.id=oi.variant_id
            """
            if "variant_id"
            in cols
            else ""
        )

        sql=f"""
            SELECT
                oi.id,
                oi.order_id,
                oi.product_id,

                p.name
                    AS product_name,

                oi.quantity,

                {','.join(extras)}

            FROM order_items oi

            JOIN products p
              ON p.id=
                 oi.product_id

            {variant_join}

            WHERE oi.order_id=
                  ANY(
                      CAST(
                          :order_ids
                          AS BIGINT[]
                      )
                  )

            ORDER BY
                oi.order_id,
                oi.id
        """

        items=conn.execute(
            text(sql),
            {
                "order_ids":
                    order_ids,
            },
        ).mappings().all()

    payments=conn.execute(
        text("""
            SELECT
                id,
                method,
                amount,
                status

                -- THIP_PAYMENT_RECEIPT_QUERY_FIX_V12
                -- payments table does not have created_at.
                -- Receipt currently does not use a payment timestamp.

            FROM payments

            WHERE dining_session_id=
                  :session_id

              AND status='completed'

            ORDER BY id
        """),
        {
            "session_id":
                int(session_id),
        },
    ).mappings().all()

    subtotal=sum(
        (
            D(
                x[
                    "subtotal"
                ]
            )
            for x in orders
        ),
        ZERO,
    )

    discount=sum(
        (
            D(
                x[
                    "discount_total"
                ]
            )
            for x in orders
        ),
        ZERO,
    )

    total=sum(
        (
            D(
                x[
                    "grand_total"
                ]
            )
            for x in orders
        ),
        ZERO,
    )

    paid=sum(
        (
            D(
                x[
                    "amount"
                ]
            )
            for x in payments
        ),
        ZERO,
    )

    return {
        "header":
            dict(header),

        "orders":
            [
                dict(x)
                for x in orders
            ],

        "items":
            [
                dict(x)
                for x in items
            ],

        "payments":
            [
                dict(x)
                for x in payments
            ],

        "subtotal":
            subtotal,

        "discount_total":
            discount,

        "grand_total":
            total,

        "paid":
            paid,
    }


def kitchen_data(
    conn,
    *,
    auth=None,
    order_id,
):
    uid=(
        actor_id(auth)
        if auth is not None
        else None
    )

    order=conn.execute(
        text("""
            SELECT
                o.id,
                o.order_no,
                o.status,
                o.created_at,
                o.branch_id,

                ds.session_code,

                t.name AS table_name,

                b.name AS branch_name

            FROM orders o

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN branches b
              ON b.id=
                 o.branch_id

            LEFT JOIN restaurant_tables t
              ON t.id=
                 ds.table_id

            WHERE o.id=:order_id
        """),
        {
            "order_id":
                int(order_id),
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy order."
        )

    if auth is not None:

        permit(
            conn,
            user_id=uid,
            branch_id=
                order[
                    "branch_id"
                ],
            permission="pos.prepare",
        )

    cols=_table_columns(
        conn,
        "order_items",
    )

    note_sql=(
        "oi.note"
        if "note" in cols
        else "NULL::text"
    )

    status_sql=(
        "oi.status"
        if "status" in cols
        else "NULL::text"
    )

    items=conn.execute(
        text(f"""
            SELECT
                oi.id,
                oi.quantity,

                p.name
                    AS product_name,

                {note_sql}
                    AS note,

                {status_sql}
                    AS status

            FROM order_items oi

            JOIN products p
              ON p.id=
                 oi.product_id

            WHERE oi.order_id=
                  :order_id

            ORDER BY oi.id
        """),
        {
            "order_id":
                int(order_id),
        },
    ).mappings().all()

    return {
        "order":
            dict(order),

        "items":
            [
                dict(x)
                for x in items
            ],
    }


# ======================================================================
# PRINT JOBS
# ======================================================================

def list_print_jobs(
    conn,
    *,
    auth,
    branch_id,
    status="PENDING",
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission=
            "pos.print.manage",
    )

    rows=conn.execute(
        text("""
            SELECT *
            FROM pos_print_jobs

            WHERE branch_id=
                  :branch_id

              AND (
                    :status='ALL'
                    OR status=:status
                  )

            ORDER BY id DESC

            LIMIT 100
        """),
        {
            "branch_id":
                int(branch_id),

            "status":
                str(
                    status
                    or "PENDING"
                ).upper(),
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def queue_kitchen(
    conn,
    *,
    auth,
    branch_id,
    order_id,
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="pos.prepare",
    )

    exists=conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1
                FROM orders

                WHERE id=:order_id
                  AND branch_id=
                      :branch_id
            )
        """),
        {
            "order_id":
                int(order_id),

            "branch_id":
                int(branch_id),
        },
    ).scalar_one()

    if not exists:
        raise ValueError(
            "Order không hợp lệ."
        )

    return enqueue_print_job(
        conn,

        branch_id=
            branch_id,

        job_type=
            "KITCHEN",

        reference_type=
            "ORDER",

        reference_id=
            order_id,

        request_id=
            (
                "KITCHEN-ORDER-"
                +str(
                    order_id
                )
            ),

        created_by=
            uid,

        payload={
            "order_id":
                int(order_id),
        },
    )


def mark_printed(
    conn,
    *,
    auth,
    branch_id,
    job_id,
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission=
            "pos.print.manage",
    )

    row=conn.execute(
        text("""
            UPDATE pos_print_jobs

            SET
                status='PRINTED',

                printed_at=
                    COALESCE(
                        printed_at,
                        now()
                    )

            WHERE id=:id
              AND branch_id=
                  :branch_id

            RETURNING *
        """),
        {
            "id":
                int(job_id),

            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy print job."
        )

    return dict(row)


# ======================================================================
# THIP_PRINT_AGENT_CORE_V1
# ======================================================================

def _print_token_hash(
    token,
):
    import hashlib

    return hashlib.sha256(
        str(
            token
            or ""
        ).encode()
    ).hexdigest()


def print_agent_auth(
    conn,
    token,
):
    import hmac

    token=str(
        token
        or ""
    ).strip()

    if not token:
        raise PermissionError(
            "Thiếu Print Agent token."
        )

    target=_print_token_hash(
        token
    )

    rows=conn.execute(
        text("""
            SELECT *
            FROM pos_print_agents

            WHERE status='ACTIVE'
        """)
    ).mappings().all()

    agent=None

    for row in rows:

        if hmac.compare_digest(
            str(
                row[
                    "token_hash"
                ]
            ),
            target,
        ):
            agent=dict(row)
            break

    if not agent:
        raise PermissionError(
            "Print Agent token không hợp lệ."
        )

    conn.execute(
        text("""
            UPDATE pos_print_agents

            SET
                last_seen_at=now(),
                updated_at=now()

            WHERE id=:id
        """),
        {
            "id":
                agent[
                    "id"
                ],
        },
    )

    return agent


def print_agent_jobs(
    conn,
    *,
    agent,
):
    rows=conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                job_type,
                reference_type,
                reference_id,
                request_id,
                payload,
                status,
                attempt_count,
                created_at

            FROM pos_print_jobs

            WHERE branch_id=
                  :branch_id

              AND status='PENDING'

            ORDER BY id

            LIMIT 20
        """),
        {
            "branch_id":
                int(
                    agent[
                        "branch_id"
                    ]
                ),
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def print_agent_document(
    conn,
    *,
    agent,
    job_id,
):
    job=conn.execute(
        text("""
            SELECT *
            FROM pos_print_jobs

            WHERE id=:id
              AND branch_id=:branch_id
        """),
        {
            "id":
                int(job_id),

            "branch_id":
                int(
                    agent[
                        "branch_id"
                    ]
                ),
        },
    ).mappings().first()

    if not job:
        raise ValueError(
            "Không tìm thấy print job."
        )

    if job[
        "job_type"
    ] == "RECEIPT":

        data=receipt_data(
            conn,

            auth=None,

            session_id=
                job[
                    "reference_id"
                ],
        )

    elif job[
        "job_type"
    ] == "KITCHEN":

        data=kitchen_data(
            conn,

            auth=None,

            order_id=
                job[
                    "reference_id"
                ],
        )

    else:

        raise ValueError(
            "Loại print job chưa hỗ trợ."
        )

    return {
        "job":
            dict(job),

        "document":
            data,
    }


def print_agent_mark_printed(
    conn,
    *,
    agent,
    job_id,
):
    row=conn.execute(
        text("""
            UPDATE pos_print_jobs

            SET
                status='PRINTED',

                printed_at=
                    COALESCE(
                        printed_at,
                        now()
                    ),

                agent_id=
                    :agent_id,

                claimed_at=
                    COALESCE(
                        claimed_at,
                        now()
                    ),

                last_error=NULL

            WHERE id=:id
              AND branch_id=:branch_id

            RETURNING *
        """),
        {
            "agent_id":
                agent[
                    "id"
                ],

            "id":
                int(job_id),

            "branch_id":
                agent[
                    "branch_id"
                ],
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy print job."
        )

    return dict(row)


def print_agent_mark_failed(
    conn,
    *,
    agent,
    job_id,
    error,
):
    row=conn.execute(
        text("""
            UPDATE pos_print_jobs

            SET
                attempt_count=
                    attempt_count+1,

                last_error=
                    LEFT(
                        :error,
                        2000
                    ),

                agent_id=
                    :agent_id,

                claimed_at=
                    now()

            WHERE id=:id
              AND branch_id=:branch_id

            RETURNING *
        """),
        {
            "error":
                str(
                    error
                    or "UNKNOWN"
                ),

            "agent_id":
                agent[
                    "id"
                ],

            "id":
                int(job_id),

            "branch_id":
                agent[
                    "branch_id"
                ],
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy print job."
        )

    return dict(row)
