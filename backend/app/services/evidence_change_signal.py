"""Wake the local evidence synchronizer after committed consultant edits.

The durable database remains the source of truth: startup and periodic scans
cover missed events, separate workers, crashes and edits outside this process.
No network pings, permanent credentials or paid service are required.
"""
from __future__ import annotations

import asyncio

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models.capability import PersonCertification, PersonEducation, PersonSkill
from app.models.experience import EmploymentExperience, ProjectExperience
from app.models.person import Person

_EVIDENCE_MODELS = (
    Person, PersonSkill, PersonEducation, PersonCertification,
    EmploymentExperience, ProjectExperience,
)
_DIRTY_KEY = "_consultant_evidence_changed"
_waiter: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def register_sync_wakeup(wakeup: asyncio.Event) -> None:
    global _waiter
    _waiter = (asyncio.get_running_loop(), wakeup)


def unregister_sync_wakeup(wakeup: asyncio.Event) -> None:
    global _waiter
    if _waiter is not None and _waiter[1] is wakeup:
        _waiter = None


def signal_evidence_sync() -> None:
    if _waiter is not None:
        loop, wakeup = _waiter
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(wakeup.set)
            except RuntimeError:
                pass  # shutdown; startup synchronization recovers the work


@event.listens_for(Session, "before_flush")
def _mark_evidence_change(session: Session, _context: object, _instances: object) -> None:
    if any(isinstance(obj, _EVIDENCE_MODELS)
           for collection in (session.new, session.dirty, session.deleted) for obj in collection):
        session.info[_DIRTY_KEY] = True


@event.listens_for(Session, "after_commit")
def _notify_committed_change(session: Session) -> None:
    if session.info.pop(_DIRTY_KEY, False):
        signal_evidence_sync()


@event.listens_for(Session, "after_rollback")
def _forget_rolled_back_change(session: Session) -> None:
    session.info.pop(_DIRTY_KEY, None)
