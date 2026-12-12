"""Keeping the app's store releases and the versions no longer served
(app/app_releases.py). Mounted under /admin, which applies the admin gate to
every route here (see app/api/admin.py)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select

from app import app_releases
from app.api.deps import SessionDep
from app.models import AppCutoff, AppPlatform, AppRelease
from app.schemas import (
    AppCutoffImpact,
    AppCutoffRead,
    AppCutoffSet,
    AppPlatformReleases,
    AppReleaseBlock,
    AppReleaseCreate,
    AppReleaseImpact,
    AppReleaseRead,
    AppReleaseUpdate,
)

router = APIRouter(tags=["admin/app-releases"])


def _impact(session: SessionDep, platform: AppPlatform, minimum_version: str) -> AppCutoffImpact:
    below, total = app_releases.devices_below(session, platform, minimum_version)
    return AppCutoffImpact(
        platform=platform,
        minimum_version=minimum_version,
        devices_turned_away=below,
        devices_total=total,
    )


def _release(session: SessionDep, release_id: uuid.UUID) -> AppRelease:
    release = session.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Release not found")
    return release


def _listed(session: SessionDep, platform: AppPlatform, version: str) -> AppRelease | None:
    return session.scalar(
        select(AppRelease).where(AppRelease.platform == platform, AppRelease.version == version)
    )


def _newest_first(session: SessionDep, platform: AppPlatform) -> list[AppRelease]:
    return sorted(
        session.scalars(select(AppRelease).where(AppRelease.platform == platform)),
        key=lambda r: app_releases.parse_version(r.version),
        reverse=True,
    )


@router.get(
    "/app-releases",
    response_model=list[AppPlatformReleases],
    summary="[admin] List app releases and cutoffs",
)
def list_app_releases(session: SessionDep) -> list[AppPlatformReleases]:
    """Per platform: every release, newest first, the cutoff if there is one,
    and how many registered devices that cutoff turns away now."""
    cutoffs = {c.platform: c for c in session.scalars(select(AppCutoff))}
    releases = list(session.scalars(select(AppRelease)))
    result = []
    for platform in AppPlatform:
        mine = sorted(
            (r for r in releases if r.platform == platform),
            key=lambda r: app_releases.parse_version(r.version),
            reverse=True,
        )
        cutoff = cutoffs.get(platform)
        result.append(
            AppPlatformReleases(
                platform=platform,
                releases=[AppReleaseRead.model_validate(r) for r in mine],
                cutoff=AppCutoffRead.model_validate(cutoff) if cutoff else None,
                impact=_impact(session, platform, cutoff.minimum_version) if cutoff else None,
                store_url=app_releases.store_url(platform),
            )
        )
    return result


@router.post(
    "/app-releases",
    response_model=AppReleaseRead,
    status_code=status.HTTP_201_CREATED,
    summary="[admin] Add app release",
)
def create_app_release(payload: AppReleaseCreate, session: SessionDep) -> AppRelease:
    """A version people can now get from the store, and what changed in it.
    Apps behind it are shown its changes at once. Add it once the store
    serves it, not when it's submitted: an app told about an update the store
    doesn't have yet sends people to a page with nothing to install. 409 if
    the platform already lists that version."""
    if _listed(session, payload.platform, payload.version) is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{payload.platform} {payload.version} is already listed",
        )
    release = AppRelease(**payload.model_dump())
    session.add(release)
    session.commit()
    app_releases.invalidate()
    session.refresh(release)
    return release


@router.patch(
    "/app-releases/{release_id}",
    response_model=AppReleaseRead,
    summary="[admin] Update app release",
)
def update_app_release(
    release_id: uuid.UUID, payload: AppReleaseUpdate, session: SessionDep
) -> AppRelease:
    """Fix a release's date or its notes."""
    release = _release(session, release_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        if value is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{field} cannot be null")
        setattr(release, field, value)
    session.commit()
    app_releases.invalidate()
    session.refresh(release)
    return release


@router.delete(
    "/app-releases/{release_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="[admin] Delete app release",
)
def delete_app_release(release_id: uuid.UUID, session: SessionDep) -> None:
    """Take a release off the list, e.g. one added by mistake or pulled from
    the store. 409 while it is its platform's cutoff, or when it is the
    newest and the one before it is blocked: people turned away need a
    version to update to."""
    release = _release(session, release_id)
    cutoff = session.get(AppCutoff, release.platform)
    if cutoff is not None and cutoff.minimum_version == release.version:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{release.platform} {release.version} is the cutoff; move or remove it first",
        )
    newest = _newest_first(session, release.platform)
    if newest[0] is release and len(newest) > 1 and newest[1].blocked_reason is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{newest[1].version} is blocked and would become the newest release, "
            "leaving its users nothing to update to; unblock it first",
        )
    session.delete(release)
    session.commit()
    app_releases.invalidate()


@router.get(
    "/app-releases/{release_id}/impact",
    response_model=AppReleaseImpact,
    summary="[admin] Preview blocking app release",
)
def preview_app_release_block(release_id: uuid.UUID, session: SessionDep) -> AppReleaseImpact:
    """How many registered devices run this exact version, and so would be
    turned away by blocking it. Only devices registered for push are known,
    so it's a lower bound."""
    release = _release(session, release_id)
    on, total = app_releases.devices_on(session, release.platform, release.version)
    return AppReleaseImpact(
        platform=release.platform,
        version=release.version,
        devices_turned_away=on,
        devices_total=total,
    )


@router.put(
    "/app-releases/{release_id}/block",
    response_model=AppReleaseRead,
    summary="[admin] Block app release",
)
def block_app_release(
    release_id: uuid.UUID, payload: AppReleaseBlock, session: SessionDep
) -> AppRelease:
    """Turn away this exact version, whatever the cutoff: for a release
    found to be broken, when the ones before it are fine. From their next
    call (within a minute on every server), apps on it get 426 with this
    reason. "1.3" blocks 1.3 only, not a 1.3.1 fix. The newest release can't
    be blocked (422): add the fixed version first, so there's one to update
    to. Setting it again changes the reason. Check
    GET /admin/app-releases/{release_id}/impact first."""
    release = _release(session, release_id)
    if _newest_first(session, release.platform)[0] is release:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{release.platform} {release.version} is the newest release: "
            "add the version that fixes it first, so people have one to update to",
        )
    release.blocked_reason = payload.reason
    session.commit()
    app_releases.invalidate()
    session.refresh(release)
    return release


@router.delete(
    "/app-releases/{release_id}/block",
    response_model=AppReleaseRead,
    summary="[admin] Unblock app release",
)
def unblock_app_release(release_id: uuid.UUID, session: SessionDep) -> AppRelease:
    """Serve this version again, unless the cutoff still turns it away."""
    release = _release(session, release_id)
    release.blocked_reason = None
    session.commit()
    app_releases.invalidate()
    session.refresh(release)
    return release


@router.get(
    "/app-cutoffs/{platform}/impact",
    response_model=AppCutoffImpact,
    summary="[admin] Preview app cutoff",
)
def preview_app_cutoff(
    platform: AppPlatform,
    minimum_version: Annotated[str, Query(max_length=20)],
    session: SessionDep,
) -> AppCutoffImpact:
    """How many registered devices a cutoff at `minimum_version` would turn
    away, before setting it. Only devices registered for push are known, so
    it's a lower bound."""
    try:
        version = app_releases.canonical_version(minimum_version)
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "minimum_version must be numbers separated by dots, like 1.4",
        ) from None
    return _impact(session, platform, version)


@router.put(
    "/app-cutoffs/{platform}",
    response_model=AppCutoffRead,
    summary="[admin] Set app cutoff",
)
def set_app_cutoff(platform: AppPlatform, payload: AppCutoffSet, session: SessionDep) -> AppCutoff:
    """Stop serving the platform's versions older than `minimum_version`: from
    their next call (within a minute on every server), they get 426 with the
    reason and every release they missed. It must be a listed release, so
    there's a version to update to (422 otherwise). Check
    GET /admin/app-cutoffs/{platform}/impact first."""
    if _listed(session, platform, payload.minimum_version) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{platform} {payload.minimum_version} isn't a listed release: "
            "people turned away need a version to update to",
        )
    cutoff = session.get(AppCutoff, platform)
    if cutoff is None:
        cutoff = AppCutoff(platform=platform)
        session.add(cutoff)
    cutoff.minimum_version = payload.minimum_version
    cutoff.reason = payload.reason
    session.commit()
    app_releases.invalidate()
    session.refresh(cutoff)
    return cutoff


@router.delete(
    "/app-cutoffs/{platform}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="[admin] Remove app cutoff",
)
def remove_app_cutoff(platform: AppPlatform, session: SessionDep) -> None:
    """Serve every version of the platform again. 404 if none was set."""
    cutoff = session.get(AppCutoff, platform)
    if cutoff is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{platform} has no cutoff")
    session.delete(cutoff)
    session.commit()
    app_releases.invalidate()
