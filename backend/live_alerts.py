"""In-app auto-detect vibration alert notifications with MariaDB history."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Literal
from uuid import UUID, uuid4

import pymysql
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response

from database import get_connection


router = APIRouter(prefix="/api/live/alerts/demo", tags=["Live alert notifications"])
logger = logging.getLogger("uvicorn.error")

SOURCE = "simulation"
ENGINEERING_UNIT = "µm p-p"
FAIL_THRESHOLD = 50
ALERT_THRESHOLD = 250
ALARM_THRESHOLD = 350
TRIP_THRESHOLD = 400
MAX_AGE_SECONDS = 90
PAGE_SIZE = 20

VALID_UNITS = frozenset(
    {"LRN-01", "LRN-02", "LRN-03", "BLB-01", "BLB-02", "KRB-01", "KRB-02"}
)

Level = Literal["fail", "alert", "alarm", "trip"]
LEVEL_RANK: dict[str, int] = {"fail": 1, "alert": 2, "alarm": 3, "trip": 4}
DB_ERRORS = (pymysql.MySQLError, KeyError, ValueError, OSError)


@dataclass
class ActiveAlert:
    id: str
    unit_id: str
    channel: str
    level: Level
    threshold: int
    first_value: float
    peak_value: float
    last_value: float
    measured_at: datetime
    last_measured_at: datetime


def _to_utc_naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _from_utc_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_before(before: str | None) -> int | None:
    if before is None or before.strip() == "":
        return None
    raw = before.strip()
    if not raw.isdigit() or int(raw) <= 0:
        raise HTTPException(422, "Parameter cursor 'before' tidak valid.")
    return int(raw)


def _normalize_unit_filter(unit_id: str | None) -> str | None:
    if unit_id is None:
        return None
    cleaned = unit_id.strip().upper()
    if cleaned == "" or cleaned == "ALL":
        return None
    if cleaned not in VALID_UNITS:
        raise HTTPException(422, f"Unit '{unit_id}' tidak dikenali.")
    return cleaned


def _is_vibration_unit(unit_text: str | None) -> bool:
    u = (unit_text or "").lower()
    return "µm" in u or "um" in u


def _classify_threshold(val: float) -> tuple[Level, int] | None:
    if val < FAIL_THRESHOLD:
        return "fail", FAIL_THRESHOLD
    if val < ALERT_THRESHOLD:
        return None
    if val < ALARM_THRESHOLD:
        return "alert", ALERT_THRESHOLD
    if val < TRIP_THRESHOLD:
        return "alarm", ALARM_THRESHOLD
    return "trip", TRIP_THRESHOLD


class AlertHistory:
    def list_events(
        self,
        before: int | None = None,
        unit_id: str | None = None,
        limit: int = PAGE_SIZE,
    ) -> tuple[list[dict], str | None]:
        connection = None
        try:
            connection = get_connection()
            with connection.cursor() as cursor:
                where_parts = ["source = %s"]
                params: list[object] = [SOURCE]

                if unit_id is not None:
                    where_parts.append("unit_id = %s")
                    params.append(unit_id)
                if before is not None:
                    where_parts.append("sequence_id < %s")
                    params.append(before)

                params.append(limit + 1)
                where_sql = " AND ".join(where_parts)

                cursor.execute(
                    f"""
                    SELECT
                        sequence_id,
                        event_id,
                        unit_id,
                        channel,
                        engineering_unit,
                        level,
                        threshold,
                        first_value,
                        peak_value,
                        last_value,
                        measured_at,
                        last_measured_at,
                        acknowledged_at
                    FROM live_alert_notifications
                    WHERE {where_sql}
                    ORDER BY sequence_id DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = cursor.fetchall()
        finally:
            if connection is not None:
                connection.close()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_before = (
            str(page_rows[-1]["sequence_id"]) if has_more and page_rows else None
        )

        events = [
            {
                "id": row["event_id"],
                "unit_id": row["unit_id"],
                "channel": row["channel"],
                "level": row["level"],
                "threshold": int(row["threshold"]),
                "first_value": float(row["first_value"]),
                "peak_value": float(row["peak_value"]),
                "last_value": float(row["last_value"]),
                "measured_at": _from_utc_naive(row["measured_at"]),
                "last_measured_at": _from_utc_naive(row["last_measured_at"]),
                "acknowledged_at": _from_utc_naive(row["acknowledged_at"]),
            }
            for row in page_rows
        ]
        return events, next_before

    def insert_event(self, event: ActiveAlert) -> None:
        connection = None
        try:
            connection = get_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO live_alert_notifications (
                        event_id,
                        source,
                        unit_id,
                        channel,
                        engineering_unit,
                        level,
                        threshold,
                        first_value,
                        peak_value,
                        last_value,
                        measured_at,
                        last_measured_at,
                        acknowledged_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL
                    )
                    """,
                    (
                        event.id,
                        SOURCE,
                        event.unit_id,
                        event.channel,
                        ENGINEERING_UNIT,
                        event.level,
                        event.threshold,
                        event.first_value,
                        event.peak_value,
                        event.last_value,
                        _to_utc_naive(event.measured_at),
                        _to_utc_naive(event.last_measured_at),
                    ),
                )
        finally:
            if connection is not None:
                connection.close()

    def update_event(self, event: ActiveAlert) -> None:
        connection = None
        try:
            connection = get_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE live_alert_notifications
                    SET peak_value = %s,
                        last_value = %s,
                        last_measured_at = %s
                    WHERE event_id = %s
                      AND source = %s
                    """,
                    (
                        event.peak_value,
                        event.last_value,
                        _to_utc_naive(event.last_measured_at),
                        event.id,
                        SOURCE,
                    ),
                )
        finally:
            if connection is not None:
                connection.close()

    def acknowledge(self, event_id: str, acknowledged_at: datetime) -> bool:
        connection = None
        try:
            connection = get_connection()
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT event_id, acknowledged_at
                    FROM live_alert_notifications
                    WHERE event_id = %s
                      AND source = %s
                    LIMIT 1
                    """,
                    (event_id, SOURCE),
                )
                row = cursor.fetchone()
                if row is None:
                    return False

                if row["acknowledged_at"] is None:
                    cursor.execute(
                        """
                        UPDATE live_alert_notifications
                        SET acknowledged_at = %s
                        WHERE event_id = %s
                          AND source = %s
                          AND acknowledged_at IS NULL
                        """,
                        (_to_utc_naive(acknowledged_at), event_id, SOURCE),
                    )
                return True
        finally:
            if connection is not None:
                connection.close()


class AlertMonitor:
    """Stateful real-time threshold detector across all 7 hydro units."""

    def __init__(self, history: AlertHistory | None = None) -> None:
        self.instance_id = str(uuid4())
        self.history = history or AlertHistory()
        self.active_incidents: dict[tuple[str, str], ActiveAlert] = {}
        self.last_peak_reading: dict[str, Any] | None = None
        self.last_peak_unit_id: str = "LRN-01"
        self.last_peak_channel: str = "UGB X"
        self.revision = 0
        self.run_failed = False
        self._lock = asyncio.Lock()

    async def ingest_live_units(self, units_payload: list[dict[str, Any]]) -> None:
        """Automatically evaluate every vibration channel from live telemetry."""
        async with self._lock:
            now = datetime.now(timezone.utc)
            highest_val = -1.0
            highest_meta: tuple[str, str, datetime] | None = None

            for unit_item in units_payload:
                unit_id = str(unit_item.get("unit_id") or "")
                if not unit_id:
                    continue
                for reading in unit_item.get("readings") or []:
                    if not _is_vibration_unit(reading.get("unit")):
                        continue
                    if reading.get("quality") != "good" or not reading.get("fresh", True):
                        continue
                    raw_val = reading.get("value")
                    if raw_val is None or not isfinite(float(raw_val)):
                        continue

                    val = float(raw_val)
                    if val < 0:
                        continue

                    measured_at = reading.get("measured_at")
                    if isinstance(measured_at, str):
                        try:
                            measured_at = datetime.fromisoformat(
                                measured_at.replace("Z", "+00:00")
                            )
                        except ValueError:
                            measured_at = now
                    elif not isinstance(measured_at, datetime):
                        measured_at = now

                    if measured_at.tzinfo is None:
                        measured_at = measured_at.replace(tzinfo=timezone.utc)

                    age = (now - measured_at).total_seconds()
                    if not -5 <= age <= MAX_AGE_SECONDS:
                        continue

                    channel = str(reading.get("channel") or "Getaran")
                    if val > highest_val:
                        highest_val = val
                        highest_meta = (unit_id, channel, measured_at)

                    key = (unit_id, channel)
                    active = self.active_incidents.get(key)
                    classified = _classify_threshold(val)

                    if classified is None:
                        if active is not None:
                            self.active_incidents.pop(key, None)
                        continue

                    level, threshold = classified
                    try:
                        same_or_higher_active = (
                            active is not None
                            and (
                                active.level == level
                                or (
                                    active.level != "fail"
                                    and level != "fail"
                                    and LEVEL_RANK[active.level] >= LEVEL_RANK[level]
                                )
                            )
                        )
                        if same_or_higher_active and active is not None:
                            active.last_value = val
                            active.peak_value = (
                                min(active.peak_value, val)
                                if active.level == "fail"
                                else max(active.peak_value, val)
                            )
                            active.last_measured_at = measured_at
                            await asyncio.to_thread(self.history.update_event, active)
                        else:
                            event = ActiveAlert(
                                id=str(uuid4()),
                                unit_id=unit_id,
                                channel=channel,
                                level=level,
                                threshold=threshold,
                                first_value=val,
                                peak_value=val,
                                last_value=val,
                                measured_at=measured_at,
                                last_measured_at=measured_at,
                            )
                            await asyncio.to_thread(self.history.insert_event, event)
                            self.active_incidents[key] = event
                        self.run_failed = False
                        self.revision += 1
                    except DB_ERRORS as error:
                        self.run_failed = True
                        logger.error("Gagal menyimpan notifikasi otomatis: %s", error)

            if highest_meta is not None:
                self.last_peak_unit_id, self.last_peak_channel, peak_ts = highest_meta
                self.last_peak_reading = {
                    "value": round(highest_val, 2),
                    "measured_at": peak_ts,
                    "unit_id": self.last_peak_unit_id,
                    "channel": self.last_peak_channel,
                }

    async def snapshot(
        self,
        before: int | None = None,
        unit_id: str | None = None,
    ) -> dict:
        history_unavailable = False
        events: list[dict] = []
        next_before: str | None = None

        try:
            events, next_before = await asyncio.to_thread(
                self.history.list_events,
                before,
                unit_id,
                PAGE_SIZE,
            )
        except DB_ERRORS as error:
            logger.error("Gagal membaca riwayat notifikasi: %s", error)
            history_unavailable = True

        return {
            "enabled": True,
            "auto_detect": True,
            "instance_id": self.instance_id,
            "revision": self.revision,
            "running": len(self.active_incidents) > 0,
            "active_count": len(self.active_incidents),
            "history_unavailable": history_unavailable,
            "run_failed": self.run_failed,
            "unit_id": self.last_peak_unit_id,
            "channel": self.last_peak_channel,
            "unit": ENGINEERING_UNIT,
            "reading": self.last_peak_reading,
            "events": events,
            "next_before": next_before,
        }

    async def acknowledge(self, event_id: UUID) -> None:
        try:
            found = await asyncio.to_thread(
                self.history.acknowledge,
                str(event_id),
                datetime.now(timezone.utc),
            )
        except DB_ERRORS as error:
            logger.error("Gagal menyimpan ACK notifikasi: %s", error)
            raise HTTPException(
                503,
                "Status sudah dilihat belum dapat disimpan. Periksa koneksi database.",
            ) from None

        if not found:
            raise HTTPException(404, "Notifikasi tidak ditemukan.")
        self.revision += 1


@asynccontextmanager
async def live_alert_lifespan(app: FastAPI):
    enabled = (
        os.getenv("HYDRO_LIVE_ALERT_DEMO", "").strip() == "1"
        or bool(os.getenv("HYDRO_LIVE_FEED_URL", "").strip())
    )
    app.state.live_alert_demo = AlertMonitor() if enabled else None
    yield


def require_monitor(request: Request) -> AlertMonitor:
    monitor = getattr(request.app.state, "live_alert_demo", None)
    if monitor is None:
        raise HTTPException(404, "Pemantauan notifikasi belum diaktifkan.")
    return monitor


@router.get("")
async def get_alerts(
    request: Request,
    response: Response,
    before: str | None = Query(default=None),
    unit_id: str | None = Query(default=None),
):
    response.headers["Cache-Control"] = "no-store"
    before_seq = _parse_before(before)
    unit_filter = _normalize_unit_filter(unit_id)
    monitor = getattr(request.app.state, "live_alert_demo", None)
    return (
        await monitor.snapshot(before=before_seq, unit_id=unit_filter)
        if monitor
        else {"enabled": False}
    )


@router.post("/{event_id}/ack")
async def acknowledge_alert(
    event_id: UUID,
    request: Request,
    response: Response,
    before: str | None = Query(default=None),
    unit_id: str | None = Query(default=None),
):
    response.headers["Cache-Control"] = "no-store"
    before_seq = _parse_before(before)
    unit_filter = _normalize_unit_filter(unit_id)
    monitor = require_monitor(request)
    await monitor.acknowledge(event_id)
    return await monitor.snapshot(before=before_seq, unit_id=unit_filter)