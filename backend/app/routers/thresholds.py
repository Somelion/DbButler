"""Severity thresholds (Settings → Thresholds, app/thresholds.py).

Everyone can read them — they explain why a finding is critical or not;
only an admin can change them. A save re-checks every database's live and
Table Health findings in the background, so findings the new thresholds no
longer support are resolved straight away."""

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException

from app import thresholds
from app.auth import requires_role
from app.db.store import store_conn
from app.logging_setup import audit
from app.schemas import ThresholdOut, ThresholdsOut, ThresholdsUpdate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/thresholds", tags=["thresholds"])


def _out() -> ThresholdsOut:
    values = thresholds.current()
    return ThresholdsOut(
        thresholds=[
            ThresholdOut(
                key=t.key,
                group=t.group,
                value=values[t.key],
                default=t.default,
                minimum=t.minimum,
                maximum=t.maximum,
                unit=t.unit,
            )
            for t in thresholds.THRESHOLDS
        ]
    )


def _recheck_findings() -> None:
    # Imported here: the scheduler pulls in most of the app.
    from app.scheduler import recheck_findings_now

    try:
        recheck_findings_now()
    except Exception:  # noqa: BLE001 — the next regular cycle re-checks anyway
        logger.exception("Re-checking findings after a threshold change failed")


@router.get("", response_model=ThresholdsOut)
def get_thresholds():
    return _out()


@router.put("", response_model=ThresholdsOut)
@requires_role("admin")
def update_thresholds(payload: ThresholdsUpdate, background_tasks: BackgroundTasks):
    """Changes the thresholds sent (others are left as they are). A value
    equal to its default goes back to following the default."""
    changes = payload.values
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to update — send at least one threshold.")
    unknown = sorted(set(changes) - set(thresholds.BY_KEY))
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown threshold(s): {', '.join(unknown)}.")
    proposed = {**thresholds.current(), **changes}
    problems = thresholds.validate(proposed)
    if problems:
        raise HTTPException(status_code=400, detail=" ".join(problems))

    with store_conn() as conn, conn.cursor() as cur:
        thresholds.save(cur, changes)
        conn.commit()
    thresholds.apply_saved(changes)
    audit("change thresholds", None, ", ".join(f"{key}={value:g}" for key, value in sorted(changes.items())))
    background_tasks.add_task(_recheck_findings)
    return _out()
