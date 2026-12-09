"""Database helpers for SyncBot attendance tracking."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from db import DbManager, close_session, get_session, schemas
from db.schemas import AttendanceEntry, AttendanceEvent


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def create_attendance_event(
    *,
    workspace_id: int,
    source_channel_id: str,
    source_message_ts: str,
    event_date: datetime,
    ao_name: str | None = None,
    event_type: str = "local",
    q_slack_user_id: str | None = None,
) -> AttendanceEvent:
    """Create a workout/backblast attendance event.

    If the Slack source message was already recorded, return the existing
    attendance event instead of creating a duplicate.
    """

    session = get_session()

    try:
        existing = (
            session.query(AttendanceEvent)
            .filter(
                AttendanceEvent.workspace_id == workspace_id,
                AttendanceEvent.source_channel_id == source_channel_id,
                AttendanceEvent.source_message_ts == source_message_ts,
            )
            .one_or_none()
        )

        if existing is not None:
            session.expunge(existing)
            return existing

        event = AttendanceEvent(
            workspace_id=workspace_id,
            source_channel_id=source_channel_id,
            source_message_ts=source_message_ts,
            event_date=event_date,
            ao_name=ao_name,
            event_type=event_type,
            q_slack_user_id=q_slack_user_id,
            created_at=_utcnow(),
        )

        session.add(event)
        session.flush()
        session.expunge(event)
        session.commit()

        return event

    except IntegrityError:
        session.rollback()

        existing = (
            session.query(AttendanceEvent)
            .filter(
                AttendanceEvent.workspace_id == workspace_id,
                AttendanceEvent.source_channel_id == source_channel_id,
                AttendanceEvent.source_message_ts == source_message_ts,
            )
            .one()
        )

        session.expunge(existing)
        return existing

    except Exception:
        session.rollback()
        raise

    finally:
        close_session(session)


def add_attendance_entry(
    *,
    attendance_event_id: int,
    workspace_id: int,
    slack_user_id: str,
    display_name: str | None = None,
    is_q: bool = False,
) -> AttendanceEntry:
    """Add one PAX to an attendance event.

    If the PAX is already recorded for this event, return the existing
    attendance entry instead of creating a duplicate.
    """

    session = get_session()

    try:
        existing = (
            session.query(AttendanceEntry)
            .filter(
                AttendanceEntry.attendance_event_id == attendance_event_id,
                AttendanceEntry.slack_user_id == slack_user_id,
            )
            .one_or_none()
        )

        if existing is not None:
            session.expunge(existing)
            return existing

        entry = AttendanceEntry(
            attendance_event_id=attendance_event_id,
            workspace_id=workspace_id,
            slack_user_id=slack_user_id,
            display_name=display_name,
            is_q=is_q,
            created_at=_utcnow(),
        )

        session.add(entry)
        session.flush()
        session.expunge(entry)
        session.commit()

        return entry

    except IntegrityError:
        session.rollback()

        existing = (
            session.query(AttendanceEntry)
            .filter(
                AttendanceEntry.attendance_event_id == attendance_event_id,
                AttendanceEntry.slack_user_id == slack_user_id,
            )
            .one()
        )

        session.expunge(existing)
        return existing

    except Exception:
        session.rollback()
        raise

    finally:
        close_session(session)

def get_attendance_for_user(
    *,
    workspace_id: int,
    slack_user_id: str,
    limit: int = 10,
) -> list[tuple[AttendanceEntry, AttendanceEvent]]:
    """Return a PAX's most recent attendance records."""

    session = get_session()

    try:
        records = (
            session.query(AttendanceEntry, AttendanceEvent)
            .join(
                AttendanceEvent,
                AttendanceEntry.attendance_event_id == AttendanceEvent.id,
            )
            .filter(
                AttendanceEntry.workspace_id == workspace_id,
                AttendanceEntry.slack_user_id == slack_user_id,
            )
            .order_by(AttendanceEvent.event_date.desc())
            .limit(limit)
            .all()
        )

        session.expunge_all()
        return records

    except Exception:
        session.rollback()
        raise

    finally:
        close_session(session)


def get_attendance_leaderboard(
    *,
    workspace_id: int,
    limit: int = 10,
) -> list[tuple[str, str | None, int]]:
    """Return the top PAX by attendance count for a workspace."""

    from sqlalchemy import func

    session = get_session()

    try:
        records = (
            session.query(
                AttendanceEntry.slack_user_id,
                AttendanceEntry.display_name,
                func.count(AttendanceEntry.id).label("post_count"),
            )
            .filter(
                AttendanceEntry.workspace_id == workspace_id,
            )
            .group_by(
                AttendanceEntry.slack_user_id,
                AttendanceEntry.display_name,
            )
            .order_by(
                func.count(AttendanceEntry.id).desc(),
                AttendanceEntry.display_name.asc(),
            )
            .limit(limit)
            .all()
        )

        return [
            (slack_user_id, display_name, int(post_count))
            for slack_user_id, display_name, post_count in records
        ]

    except Exception:
        session.rollback()
        raise

    finally:
        close_session(session)

def get_attendance_stats(
    *,
    workspace_id: int,
) -> dict[str, int]:
    """Return workspace-wide attendance statistics."""

    from sqlalchemy import func

    session = get_session()

    try:
        total_events = (
            session.query(func.count(AttendanceEvent.id))
            .filter(AttendanceEvent.workspace_id == workspace_id)
            .scalar()
            or 0
        )

        total_entries = (
            session.query(func.count(AttendanceEntry.id))
            .filter(AttendanceEntry.workspace_id == workspace_id)
            .scalar()
            or 0
        )

        unique_pax = (
            session.query(func.count(func.distinct(AttendanceEntry.slack_user_id)))
            .filter(AttendanceEntry.workspace_id == workspace_id)
            .scalar()
            or 0
        )

        q_posts = (
            session.query(func.count(AttendanceEntry.id))
            .filter(
                AttendanceEntry.workspace_id == workspace_id,
                AttendanceEntry.is_q.is_(True),
            )
            .scalar()
            or 0
        )

        downrange_entries = (
            session.query(func.count(AttendanceEntry.id))
            .join(
                AttendanceEvent,
                AttendanceEntry.attendance_event_id == AttendanceEvent.id,
            )
            .filter(
                AttendanceEntry.workspace_id == workspace_id,
                AttendanceEvent.event_type == "dr",
            )
            .scalar()
            or 0
        )

        return {
            "total_events": int(total_events),
            "total_entries": int(total_entries),
            "unique_pax": int(unique_pax),
            "q_posts": int(q_posts),
            "downrange_entries": int(downrange_entries),
        }

    except Exception:
        session.rollback()
        raise

    finally:
        close_session(session)


def get_downrange_attendance(
    *,
    workspace_id: int,
    limit: int = 10,
) -> list[tuple[AttendanceEntry, AttendanceEvent]]:
    """Return the most recent Downrange attendance records for a workspace."""

    session = get_session()

    try:
        records = (
            session.query(AttendanceEntry, AttendanceEvent)
            .join(
                AttendanceEvent,
                AttendanceEntry.attendance_event_id == AttendanceEvent.id,
            )
            .filter(
                AttendanceEntry.workspace_id == workspace_id,
                AttendanceEvent.event_type == "dr",
            )
            .order_by(AttendanceEvent.event_date.desc())
            .limit(limit)
            .all()
        )

        session.expunge_all()
        return records

    except Exception:
        session.rollback()
        raise

    finally:
        close_session(session)


def find_workspace_pax(
    *,
    workspace_id: int,
    pax_name: str,
) -> schemas.UserDirectory | None:
    """Resolve a backblast PAX name to an active workspace member."""

    normalized_name = pax_name.strip()
    if not normalized_name:
        return None

    records = DbManager.find_records(
        schemas.UserDirectory,
        [
            schemas.UserDirectory.workspace_id == workspace_id,
            schemas.UserDirectory.normalized_name == normalized_name,
            schemas.UserDirectory.deleted_at.is_(None),
        ],
    )

    if records:
        return records[0]

    return None


def parse_downrange_post(text: str) -> dict | None:
    """Parse attendance fields from a SyncBot/F3 Downrange backblast."""

    if not text or "Cross-posted from" not in text:
        return None

    fields: dict[str, str] = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()

        if ":" in line:
            key, value = line.split(":", 1)
            key = key.strip().upper()

            if key in {"DATE", "REGION", "AO", "Q", "PAX"}:
                fields[key] = value.strip()

        if line.lower().startswith("cross-posted from ") and " for pax:" in line.lower():
            prefix, pax_value = line.rsplit(":", 1)
            fields["CROSS_POSTED_PAX"] = pax_value.strip()

    required = {"DATE", "REGION", "AO", "CROSS_POSTED_PAX"}
    if not required.issubset(fields):
        return None

    try:
        event_date = datetime.strptime(fields["DATE"], "%Y-%m-%d")
    except ValueError:
        return None

    q_names = {
        name.strip()
        for name in fields.get("Q", "").split(",")
        if name.strip()
    }

    return {
        "event_date": event_date,
        "region": fields["REGION"],
        "ao_name": fields["AO"],
        "pax_name": fields["CROSS_POSTED_PAX"],
        "is_q": fields["CROSS_POSTED_PAX"] in q_names,
        "event_type": "dr",
    }


def parse_local_backblast(text: str) -> dict | None:
    """Parse attendance fields from a local F3 backblast."""

    if not text or "Backblast!" not in text:
        return None

    fields: dict[str, str] = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()

        if ":" not in line:
            continue

        key, value = line.split(":", 1)
        key = key.strip().upper()

        if key in {"DATE", "AO", "Q", "PAX"}:
            fields[key] = value.strip()

    required = {"DATE", "AO", "PAX"}
    if not required.issubset(fields):
        return None

    try:
        event_date = datetime.strptime(fields["DATE"], "%Y-%m-%d")
    except ValueError:
        return None

    import re

    pax_user_ids = re.findall(r"<@(U[A-Z0-9]+)(?:\|[^>]+)?>", fields["PAX"])
    q_user_ids = set(
        re.findall(r"<@(U[A-Z0-9]+)(?:\|[^>]+)?>", fields.get("Q", ""))
    )

    if not pax_user_ids:
        return None

    return {
        "event_date": event_date,
        "ao_name": fields["AO"],
        "pax_user_ids": pax_user_ids,
        "q_user_ids": q_user_ids,
        "event_type": "local",
    }
