"""Preserve the historical service-day attachment kinds in the fresh schema."""

from pathlib import Path


def test_scheduling_attachment_schema_admits_baby_and_meal_photo_kinds():
    schema = Path("db/schema_parts/213_scheduling_service_day_attachment_kind.sql").read_text(
        encoding="utf-8"
    )
    assert "attachment_kind ENUM('meal_photo','baby_log_photo') NOT NULL" in schema
