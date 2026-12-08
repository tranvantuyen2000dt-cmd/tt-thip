import os
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from telegram import Bot

from app.daily_report import build_daily_loss_report

load_dotenv("/opt/thip/.env")

engine = create_engine(
    os.environ["DATABASE_URL"],
    pool_pre_ping=True
)

bot = Bot(
    token=os.environ["THIP_TELEGRAM_BOT_TOKEN"]
)


async def run_once():
    with engine.connect() as conn:
        schedules = conn.execute(
            text("""
                SELECT *
                FROM report_schedules
                WHERE is_active=true
                ORDER BY id
            """)
        ).mappings().all()

    for s in schedules:
        tz = ZoneInfo(s["timezone"])
        now = datetime.now(tz)

        if now.hour != s["send_hour"]:
            continue

        if now.minute != s["send_minute"]:
            continue

        if s["last_sent_date"] == now.date():
            continue

        start = now.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        )
        end = start + timedelta(days=1)

        with engine.connect() as conn:
            report = build_daily_loss_report(
                conn=conn,
                branch_id=s["branch_id"],
                warehouse_id=s["warehouse_id"],
                start_time=start,
                end_time=end,
            )

        if s["only_when_anomaly"] and not report["has_anomaly"]:
            with engine.begin() as conn:
                conn.execute(
                    text("""
                        UPDATE report_schedules
                        SET last_sent_date=:d
                        WHERE id=:id
                    """),
                    {"d": now.date(), "id": s["id"]},
                )
            continue

        await bot.send_message(
            chat_id=s["telegram_chat_id"],
            text=report["text"],
        )

        with engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE report_schedules
                    SET last_sent_date=:d
                    WHERE id=:id
                """),
                {"d": now.date(), "id": s["id"]},
            )


if __name__ == "__main__":
    try:
        asyncio.run(run_once())
    finally:
        # THIP_POS_MINI_V5: báo cáo cuối ngày của Mini App POS (lỗi ở đây không ảnh hưởng báo cáo cũ)
        try:
            from app.pos_mini_report import run_due
            run_due(engine)
        except Exception as _e:
            print("pos_mini report error", _e)
