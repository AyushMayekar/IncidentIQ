from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from incidentiq.api.dependencies import get_db
from incidentiq.models import Incident
from incidentiq.observability.context import bind_context
from incidentiq.observability.task_names import TaskRoute
from incidentiq.schemas.incidents import IncidentCreate, IncidentListRead, IncidentRead, IncidentUpdate

import logging
from incidentiq.observability.logging import log_event

logger = logging.getLogger("incidentiq.api.incidents")
router = APIRouter(prefix="/incidents", tags=["incidents"], route_class=TaskRoute)


@router.get("", response_model=IncidentListRead)
def list_incidents(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> IncidentListRead:
    total = db.scalar(select(func.count()).select_from(Incident)) or 0
    statement = select(Incident).order_by(
        Incident.created_at.desc(), Incident.id.desc()
    ).limit(limit).offset(offset)
    return IncidentListRead(items=list(db.scalars(statement).all()), total=total, limit=limit, offset=offset)


@router.post("", response_model=IncidentRead, status_code=status.HTTP_201_CREATED)
def create_incident(payload: IncidentCreate, db: Session = Depends(get_db)) -> Incident:
    incident = Incident(
        title=payload.title,
        description=payload.description,
        service=payload.service,
        severity=payload.severity,
        status="open",
        occurred_at=payload.occurred_at,
    )
    db.add(incident)
    db.commit()
    db.refresh(incident)

    with bind_context(incident_id=str(incident.id)):
        log_event(
            logger,
            event="incident.created",
            message="Incident created",
            incident_id=str(incident.id),
            severity=str(incident.severity),
            level=logging.INFO,
            outcome="success",
        )

    return incident


@router.get("/{incident_id}", response_model=IncidentRead)
def get_incident(incident_id: UUID, db: Session = Depends(get_db)) -> Incident:
    with bind_context(incident_id=str(incident_id)):
        incident = db.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        return incident


@router.patch("/{incident_id}", response_model=IncidentRead)
def update_incident(
    incident_id: UUID, payload: IncidentUpdate, db: Session = Depends(get_db)
) -> Incident:
    with bind_context(incident_id=str(incident_id)):
        incident = db.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found.")

        updated_fields = list(
            payload.model_dump(exclude_unset=True).keys()
        )
        for field, value in payload.model_dump(exclude_unset=True).items():
            setattr(incident, field, value)

        incident.updated_at = datetime.now(timezone.utc)

        db.commit()
        db.refresh(incident)

        log_event(
            logger,
            event="incident.updated",
            message="Incident updated",
            incident_id=str(incident.id),
            updated_fields=updated_fields,
            level=logging.INFO,
            outcome="success",
        )

        return incident

@router.delete("/{incident_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_incident(incident_id: UUID, db: Session = Depends(get_db)) -> Response:
    with bind_context(incident_id=str(incident_id)):
        incident = db.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found.")
        db.delete(incident)
        db.commit()
        log_event(
            logger,
            event="incident.deleted",
            message="Incident deleted",
            incident_id=str(incident_id),
            level=logging.INFO,
            outcome="success",
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)
