from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy import func, select

from app.capture import service
from app.capture.models import Capture, CaptureTarget, new_public_id
from app.capture.schemas import (
    REQUEST_ID_PATTERN,
    CaptureDefaults,
    CaptureLinkInfo,
    CaptureOut,
    CaptureResult,
    CaptureSubmit,
    CaptureTargetIn,
    CaptureTargetOut,
)
from app.capture.template import DEFAULT_BODY_TEMPLATE, DEFAULT_ENDPOINT_PATH, PLACEHOLDERS
from app.deps import DbSession, ManagerOnly, OrgId, VerifiedEmail, get_current_user
from app.ifs.client import IfsClient, IfsError
from app.ifs.router import get_org_connection
from app.models import ORG_ACTIVE
from app.tools.catalog import CAPTURE
from app.tools.service import is_enabled, require_tool
from app.ifs.schemas import CheckResult
from app.internal import client_ip
from app.ratelimit import RateLimiter, enforce

# --- Admin: capture page setups and the capture log ---

router = APIRouter(
    prefix="/api/capture",
    tags=["capture"],
    # The tool check comes after sign-in, so a missing token still answers 401.
    dependencies=[Depends(get_current_user), require_tool(CAPTURE)],
)


def _target_out(t: CaptureTarget) -> CaptureTargetOut:
    return CaptureTargetOut(
        id=t.id,
        public_id=t.public_id,
        name=t.name,
        connection_id=t.connection_id,
        connection_name=t.connection.name,
        endpoint_path=t.endpoint_path,
        http_method=t.http_method,  # type: ignore[arg-type]
        body_template=t.body_template,
        enabled=t.enabled,
        name_only=t.name_only,
        return_url=t.return_url,
        created_at=t.created_at,
        updated_at=t.updated_at,
    )


def _capture_out(c: Capture) -> CaptureOut:
    return CaptureOut(
        id=c.id,
        target_id=c.target_id,
        target_name=c.target.name,
        request_id=c.request_id,
        status=c.status,
        latitude=c.latitude,
        longitude=c.longitude,
        accuracy=c.accuracy,
        location_error=c.location_error,
        ip=c.ip,
        user_agent=c.user_agent,
        platform=c.platform,
        screen=c.screen,
        captured_at=c.captured_at,
        writeback_status=c.writeback_status,
        writeback_error=c.writeback_error,
        writeback_detail=c.writeback_detail,
        sent_at=c.sent_at,
    )


def _get_target(db: DbSession, org_id: int, target_id: int) -> CaptureTarget:
    target = db.get(CaptureTarget, target_id)
    if target is None or target.organization_id != org_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Location page not found")
    return target


def _apply(db: DbSession, org_id: int, target: CaptureTarget, body: CaptureTargetIn) -> None:
    # Only this organization's connections: another customer's would mean
    # writing to their IFS with their service user.
    connection = get_org_connection(db, org_id, body.connection_id)
    if connection is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Pick an existing IFS connection.")
    target.name = body.name.strip()
    target.connection = connection
    target.endpoint_path = body.endpoint_path.strip()
    target.http_method = body.http_method
    target.body_template = body.body_template
    target.enabled = body.enabled
    target.name_only = body.name_only
    target.return_url = body.return_url


@router.get("/defaults", response_model=CaptureDefaults)
def get_capture_defaults() -> CaptureDefaults:
    return CaptureDefaults(
        endpoint_path=DEFAULT_ENDPOINT_PATH,
        http_method="PATCH",
        body_template=DEFAULT_BODY_TEMPLATE,
        placeholders=PLACEHOLDERS,
    )


@router.get("/targets", response_model=list[CaptureTargetOut])
def list_capture_targets(db: DbSession, org_id: OrgId) -> list[CaptureTargetOut]:
    rows = db.scalars(
        select(CaptureTarget)
        .where(CaptureTarget.organization_id == org_id)
        .order_by(CaptureTarget.name)
    ).all()
    return [_target_out(t) for t in rows]


@router.post("/targets", response_model=CaptureTargetOut, status_code=status.HTTP_201_CREATED, dependencies=[ManagerOnly, VerifiedEmail])
def create_capture_target(body: CaptureTargetIn, db: DbSession, org_id: OrgId) -> CaptureTargetOut:
    target = CaptureTarget(organization_id=org_id)
    _apply(db, org_id, target, body)
    db.add(target)
    db.commit()
    return _target_out(target)


@router.get("/targets/{target_id}", response_model=CaptureTargetOut)
def get_capture_target(target_id: int, db: DbSession, org_id: OrgId) -> CaptureTargetOut:
    return _target_out(_get_target(db, org_id, target_id))


@router.put("/targets/{target_id}", response_model=CaptureTargetOut, dependencies=[ManagerOnly, VerifiedEmail])
def update_capture_target(
    target_id: int, body: CaptureTargetIn, db: DbSession, org_id: OrgId
) -> CaptureTargetOut:
    target = _get_target(db, org_id, target_id)
    _apply(db, org_id, target, body)
    db.commit()
    return _target_out(target)


@router.delete("/targets/{target_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[ManagerOnly])
def delete_capture_target(target_id: int, db: DbSession, org_id: OrgId) -> None:
    target = _get_target(db, org_id, target_id)
    used = db.scalar(select(func.count()).select_from(Capture).where(Capture.target_id == target.id))
    if used:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This location page has captures in the log. Turn it off instead of deleting it.",
        )
    db.delete(target)
    db.commit()


@router.post("/targets/{target_id}/new-link", response_model=CaptureTargetOut, dependencies=[ManagerOnly])
def renew_capture_link(target_id: int, db: DbSession, org_id: OrgId) -> CaptureTargetOut:
    """Gives the capture page a new random address. Every link with the old one
    stops working at once, so the IFS custom command must be updated."""
    target = _get_target(db, org_id, target_id)
    target.public_id = new_public_id()
    db.commit()
    return _target_out(target)


@router.post("/targets/{target_id}/test", response_model=CheckResult, dependencies=[ManagerOnly, VerifiedEmail])
def test_capture_target(target_id: int, db: DbSession, org_id: OrgId) -> CheckResult:
    """Signs in and reads the projection's service root, without writing anything."""
    target = _get_target(db, org_id, target_id)
    path = target.endpoint_path
    marker = path.find(".svc")
    service_root = path[: marker + len(".svc")] + "/" if marker != -1 else None
    client = IfsClient(target.connection)
    try:
        client.authenticate()
        if service_root is None:
            return CheckResult(
                ok=True,
                message="Signed in to IFS. The endpoint isn't a projection (.svc) path, so it wasn't checked.",
            )
        client.request("GET", service_root)
        return CheckResult(ok=True, message=f"Signed in to IFS and reached {service_root}")
    except IfsError as exc:
        return CheckResult(ok=False, message=exc.message)
    except ValueError as exc:
        return CheckResult(ok=False, message=str(exc))


@router.get("/captures", response_model=list[CaptureOut])
def list_captures(
    db: DbSession,
    org_id: OrgId,
    target_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[CaptureOut]:
    query = (
        select(Capture)
        .join(Capture.target)
        .where(CaptureTarget.organization_id == org_id)
        .order_by(Capture.captured_at.desc())
        .limit(limit)
    )
    if target_id is not None:
        query = query.where(Capture.target_id == target_id)
    return [_capture_out(c) for c in db.scalars(query).all()]


# --- Public: called by the capture page, no login ---

public_router = APIRouter(prefix="/api/public/capture", tags=["capture-public"])

PublicId = Annotated[str, Path(max_length=32)]
RequestId = Annotated[str, Path(pattern=REQUEST_ID_PATTERN)]

# Generous for a person, tight for a script. A leaked link can't be used to
# flood IFS: besides the per-visitor limits, each capture page takes at most
# SUBMITS_PER_PAGE_PER_HOUR submissions from everyone together.
SUBMITS_PER_PAGE_PER_HOUR = 300
view_limiter = RateLimiter(limit=60, window=60)
submit_limiter_minute = RateLimiter(limit=10, window=60)
submit_limiter_hour = RateLimiter(limit=60, window=3600)
page_submit_limiter = RateLimiter(limit=SUBMITS_PER_PAGE_PER_HOUR, window=3600)
LIMITERS = (view_limiter, submit_limiter_minute, submit_limiter_hour, page_submit_limiter)
SLOW_DOWN = "Too many attempts from your connection. Wait a minute and try again."


def _visitor(request: Request) -> str:
    return client_ip(request) or "unknown"


def _public_target(db: DbSession, public_id: str) -> CaptureTarget:
    target = db.scalar(select(CaptureTarget).where(CaptureTarget.public_id == public_id))
    if (
        target is None
        or not target.enabled
        or target.organization.status != ORG_ACTIVE
        or not is_enabled(db, target.organization_id, CAPTURE)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This capture link isn't valid.")
    return target


@public_router.get("/{public_id}/{request_id}", response_model=CaptureLinkInfo)
def get_capture_link(
    public_id: PublicId, request_id: RequestId, request: Request, db: DbSession
) -> CaptureLinkInfo:
    enforce(view_limiter, _visitor(request), SLOW_DOWN)
    target = _public_target(db, public_id)
    sent = db.scalar(
        select(func.count())
        .select_from(Capture)
        .where(
            Capture.target_id == target.id,
            Capture.request_id == request_id,
            Capture.writeback_status == "sent",
        )
    )
    return CaptureLinkInfo(
        target_name=target.name,
        request_id=request_id,
        already_sent=bool(sent),
        name_only=target.name_only,
        return_url=target.return_url,
    )


@public_router.post("/{public_id}/{request_id}", response_model=CaptureResult)
def submit_capture(
    public_id: PublicId,
    request_id: RequestId,
    body: CaptureSubmit,
    request: Request,
    db: DbSession,
) -> CaptureResult:
    visitor = _visitor(request)
    enforce(submit_limiter_minute, visitor, SLOW_DOWN)
    enforce(submit_limiter_hour, visitor, SLOW_DOWN)
    target = _public_target(db, public_id)
    enforce(
        page_submit_limiter,
        f"target:{target.id}",
        "This location page is getting too many submissions right now. Try again later.",
    )
    # The page posts through the Next.js server, which passes the browser's
    # address in X-Client-IP. See app/internal.py for when it's trusted.
    try:
        capture = service.submit(db, target, request_id, body, client_ip(request))
    except service.AlreadySent:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This request was already captured. You can close this tab."
        ) from None

    if capture.writeback_status == "sent":
        return CaptureResult(ok=True, message="Saved to IFS.")
    return CaptureResult(ok=False, message=capture.writeback_error or "IFS didn't accept the capture.")
