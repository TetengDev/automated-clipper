"""Review pages: queue (CLP-19), clip detail + approve/reject (CLP-20), media, export (CLP-21).

Auth and CSRF come from the app (`_AuthGate`, app-wide `csrf_protect`); routes still
declare `require_user`. Media is served only from paths stored in the DB, confined to
`app.state.media_root`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import State

from clipper import clips
from clipper.campaigns import campaign_for
from clipper.clips import (
    GATE_REASON_LABELS,
    REJECT_REASONS,
    REVIEWABLE,
    ClipStatus,
    InvalidTransition,
    QueueFilter,
)
from clipper.commentary import regenerate
from clipper.config import always_sensitive
from clipper.db import connect
from clipper.export import export_clip, sweep_staging
from clipper.insights.tags import tag_post
from clipper.metadata import (
    PLATFORM_LIMITS,
    PLATFORMS,
    Variant,
    caption_room,
    fingerprint,
    links_or_mentions,
)
from clipper.posting import repo as post_repo
from clipper.posting.models import Post, PostStatus
from clipper.posting.scheduler import schedule_for_clip
from clipper.review.app import flash, get_db, render, require_user
from clipper.review.commentary import commentary_view
from clipper.urls import COMMENTARY

router = APIRouter()
logger = logging.getLogger(__name__)

User = Annotated[str, Depends(require_user)]
Conn = Annotated[sqlite3.Connection, Depends(get_db)]
MAX_ID = 2**63 - 1  # SQLite INTEGER range; larger ids are 422, not an OverflowError 500
ClipId = Annotated[int, Path(ge=1, le=MAX_ID)]
VersionNo = Annotated[int, Path(ge=1, le=MAX_ID)]
FormVersion = Annotated[int | None, Form(ge=1, le=MAX_ID)]
STATUS_ALL = "all"
_THUMB_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
MEDIA_CACHE_CONTROL = "private, max-age=300"
SENSITIVE_UNCONFIRMED = (
    "Confirm you checked faces of minors and victims (tick the box) before approving this"
    " sensitive clip."
)
CHECKS_UNCONFIRMED = (
    "Confirm you checked the campaign rules (tick the box) before approving this clip."
)
REVIEWER_CHECK_LABELS = {
    "logos": "No logos",
    "negative_framing": "No negative framing",
    "reposts": "Not a repost",
}
"""Review-page text for `Campaign.reviewer_checks` (CLP-114)."""


def _now(request: Request) -> datetime:
    return datetime.fromtimestamp(request.app.state.wall_clock(), UTC)


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _parse_filter(
    status: str, creator: str | None, min_score: str | None, sort: str
) -> QueueFilter:
    if status == STATUS_ALL:
        status_value = None
    else:
        try:
            status_value = ClipStatus(status)
        except ValueError:
            raise HTTPException(status_code=422, detail="unknown status") from None
    score: float | None = None
    if min_score not in (None, ""):
        try:
            score = float(min_score)
        except ValueError:
            raise HTTPException(status_code=422, detail="min_score must be a number") from None
        if score != score:  # NaN
            raise HTTPException(status_code=422, detail="min_score must be a number")
    return QueueFilter(
        status=status_value,
        creator=creator or None,
        min_score=score,
        sort="score" if sort == "score" else "newest",
    )


def _query(flt: QueueFilter, **extra: object) -> str:
    params: dict[str, object] = {
        "status": str(flt.status) if flt.status else STATUS_ALL,
        "sort": flt.sort,
    }
    if flt.creator:
        params["creator"] = flt.creator
    if flt.min_score is not None:
        params["min_score"] = f"{flt.min_score:g}"
    params.update(extra)
    return urlencode(params)


def _clip_view(
    status: Annotated[str | None, Query(max_length=32)] = None,
    creator: Annotated[str | None, Query(max_length=200)] = None,
    min_score: Annotated[str | None, Query(max_length=32)] = None,
    sort: Annotated[str | None, Query(max_length=16)] = None,
) -> QueueFilter | None:
    """The queue view a clip page was opened from (CLP-62), carried on clip URLs as the
    queue's query string. None (no params) is the newest-pending default."""
    if status is None and creator is None and min_score is None and sort is None:
        return None
    return _parse_filter(
        status or ClipStatus.PENDING_REVIEW.value, creator, min_score, sort or "newest"
    )


View = Annotated[QueueFilter | None, Depends(_clip_view)]


def _view_query(view: QueueFilter | None) -> str:
    return f"?{_query(view)}" if view else ""


@router.get("/", response_class=HTMLResponse)
@router.get("/queue", response_class=HTMLResponse)
def queue(
    request: Request,
    _user: User,
    conn: Conn,
    status: str = ClipStatus.PENDING_REVIEW.value,
    creator: Annotated[str | None, Query(max_length=200)] = None,
    min_score: Annotated[str | None, Query(max_length=32)] = None,
    sort: str = "newest",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    flt = _parse_filter(status, creator, min_score, sort)
    cards = [
        replace(c, sensitive=_sensitive_for(request, c.creator, c.sensitive, c.platform))
        for c in clips.list_queue(conn, flt, page=page)
    ]
    total = clips.count_queue(conn, flt)
    has_more = page * clips.PAGE_SIZE < total
    ctx = {
        "cards": cards,
        "total": total,
        "flt": flt,
        "page": page,
        "clip_query": _query(flt),
        "next_page_url": f"/queue?{_query(flt, page=page + 1)}" if has_more else None,
    }
    if _is_htmx(request) and page > 1:
        return render(request, "_queue_cards.html", ctx)
    counts = clips.status_counts(conn, flt)
    status_tabs = [
        (s.value, counts.get(s.value, 0), f"/queue?{_query(_with_status(flt, s))}")
        for s in ClipStatus
    ]
    ctx.update(
        creators=clips.list_creators(conn),
        statuses=[s.value for s in ClipStatus],
        status_tabs=status_tabs,
        all_count=sum(counts.values()),
        all_url=f"/queue?{_query(_with_status(flt, None))}",
        status_value=str(flt.status) if flt.status else STATUS_ALL,
    )
    return render(request, "queue.html", ctx)


def _sensitive(request: Request, creator: str, flagged: bool) -> bool:
    """Whether a clip gets the faces check (CLP-87): its stored flag, or its creator's rule.
    Clips stored before the rule (no backfill) are covered too; a creator missing from the
    config counts as sensitive (fails closed)."""
    if flagged:
        return True
    try:
        found = request.app.state.config.creator(creator)
    except KeyError:
        found = None
    return always_sensitive(found)


def _sensitive_for(request: Request, creator: str, flagged: bool, platform: str) -> bool:
    """`_sensitive` for a clip of a job on `platform`. A commentary Short's creator is its
    account id, not a creator with a rule, so only its stored flag counts (CLP-149):
    approve stays one tap, and its queue card is not marked."""
    if platform == COMMENTARY:
        return flagged
    return _sensitive(request, creator, flagged)


def _clip_sensitive(request: Request, clip: clips.ClipDetail) -> bool:
    return _sensitive_for(request, clip.creator, clip.current.sensitive, clip.platform)


def _reviewer_checks(request: Request, creator: str) -> dict[str, list[str]]:
    """The reviewer-only checks (CLP-114) of each campaign an enabled account posts this
    creator's clips for, by campaign id. The pipeline cannot see logos, negative framing or
    reposts in the video, so the reviewer confirms them. A disabled campaign still counts:
    its held posts can be released later (fails closed)."""
    found: dict[str, list[str]] = {}
    for account in request.app.state.accounts:
        if not account.enabled or creator not in account.creators:
            continue
        _, campaign = campaign_for(account, creator, request.app.state.campaigns)
        if campaign is not None and campaign.reviewer_checks:
            found[campaign.id] = campaign.reviewer_checks
    return dict(sorted(found.items()))


def _with_status(flt: QueueFilter, status: ClipStatus | None) -> QueueFilter:
    return QueueFilter(status=status, creator=flt.creator, min_score=flt.min_score, sort=flt.sort)


@router.get("/clip/{clip_id}", response_class=HTMLResponse)
def clip_detail(request: Request, clip_id: ClipId, _user: User, conn: Conn, view: View) -> Response:
    clip = clips.get_clip(conn, clip_id)
    if clip is None:
        raise HTTPException(status_code=404, detail="clip not found")
    reviews = clips.reviews_for(conn, clip_id)
    last_export_error = None
    if clip.status == ClipStatus.APPROVED:
        last = next((r for r in reviews if r["action"].startswith("export")), None)
        if last is not None and last["action"] == "export_failed" and last["payload"]:
            # Error class only; the full (redacted) detail stays in the server logs.
            error = str(json.loads(last["payload"]).get("error") or "")
            last_export_error = error.partition(":")[0].strip() or "unknown error"
    if view is None:
        next_id = clips.neighbour_pending(conn, clip_id, older=True)
        prev_id = clips.neighbour_pending(conn, clip_id, older=False)
    else:
        next_id = clips.neighbour(conn, clip_id, view, older=True)
        prev_id = clips.neighbour(conn, clip_id, view, older=False)
    return render(
        request,
        "clip.html",
        {
            "clip": clip,
            "sensitive": _clip_sensitive(request, clip),
            "reviewer_checks": _reviewer_checks(request, clip.creator),
            "check_labels": REVIEWER_CHECK_LABELS,
            "reviews": reviews,
            "last_export_error": last_export_error,
            "next_id": next_id,
            "prev_id": prev_id,
            "view_query": _view_query(view),
            "reasons": REJECT_REASONS,
            "can_review": clip.status in REVIEWABLE,
            "gate_labels": GATE_REASON_LABELS,
            "can_retry_export": clip.status == ClipStatus.APPROVED,
            "platform_limits": PLATFORM_LIMITS,
            "caption_room": caption_room,
            "variants_fingerprint": fingerprint(clip.current.variants),
            "variant_warnings": {
                p: links_or_mentions(f"{v.title}\n{v.caption}")
                for p, v in clip.current.variants.items()
            },
            "commentary": commentary_view(conn, request.app.state.media_root, clip),
            "max_regenerates": regenerate.MAX_REGENERATES,
            "max_note_chars": regenerate.MAX_NOTE_CHARS,
        },
    )


def _action_error(request: Request, message: str, status_code: int) -> Response:
    return render(request, "_action_error.html", {"message": message}, status_code=status_code)


def _move_on(
    request: Request, conn: sqlite3.Connection, clip_id: int, view: QueueFilter | None
) -> Response:
    """Go to the next clip in the view the clip was opened from (CLP-62), else the queue."""
    nxt = (
        clips.next_pending_after(conn, clip_id)
        if view is None
        else clips.next_after(conn, clip_id, view)
    )
    query = _view_query(view)
    location = f"/clip/{nxt}{query}" if nxt is not None else f"/queue{query}"
    if _is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": location})
    return RedirectResponse(location, status_code=303)


@router.post("/clip/{clip_id}/approve")
def approve_clip(
    request: Request,
    clip_id: ClipId,
    _user: User,
    conn: Conn,
    background: BackgroundTasks,
    view: View,
    version: FormVersion = None,
    confirm_sensitive: Annotated[str, Form(max_length=8)] = "",
    confirm_reviewer_checks: Annotated[str, Form(max_length=8)] = "",
) -> Response:
    """Commit the approval (+ audit row) and return; the export runs after the response.
    Approving an already-approved clip (the "Retry export" button) re-schedules the export.
    A sensitive clip is approved only with `confirm_sensitive=1` (CLP-87): the model cannot
    see the video, so the reviewer confirms the faces check; the audit row records it. A clip
    with campaign reviewer checks likewise needs `confirm_reviewer_checks=1` (CLP-114)."""
    clip = clips.get_clip(conn, clip_id)
    if clip is None:
        raise HTTPException(status_code=404, detail="clip not found")
    if version is not None and version != clip.current_version:  # a stale page: reload first
        current = f"{clip.status} (version {clip.current_version})"
        return _action_error(request, f"Cannot approve: clip is {current}.", 409)
    reviewable = clip.status in REVIEWABLE
    check = reviewable and _clip_sensitive(request, clip)
    if check and confirm_sensitive != "1":
        return _action_error(request, SENSITIVE_UNCONFIRMED, 422)
    checks = _reviewer_checks(request, clip.creator) if reviewable else {}
    if checks and confirm_reviewer_checks != "1":
        return _action_error(request, CHECKS_UNCONFIRMED, 422)
    payload: dict[str, object] = {}
    if check:
        payload["confirmed_sensitive"] = True
    if checks:
        payload["confirmed_reviewer_checks"] = checks
    try:
        # Pinned to the version checked above, so a newer one cannot slip in unconfirmed.
        result = clips.approve(
            conn,
            clip_id,
            _now(request),
            expected_version=clip.current_version,
            payload=payload or None,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="clip not found") from None
    except InvalidTransition as exc:
        return _action_error(request, f"Cannot approve: clip is {exc.current}.", 409)
    _schedule_posts(request, conn, clip)
    if result.status == ClipStatus.APPROVED:
        if request.app.state.export_locks.busy(clip_id):
            flash(request, f"Export already in progress for clip {clip_id}.")
            return _move_on(request, conn, clip_id, view)
        background.add_task(export_in_background, request.app.state, clip_id)
        flash(
            request,
            f"Clip {clip_id} approved; exporting."
            if result.changed
            else f"Retrying export of clip {clip_id}.",
        )
    return _move_on(request, conn, clip_id, view)


def _schedule_posts(request: Request, conn: sqlite3.Connection, clip: clips.ClipDetail) -> None:
    """Schedule the approved clip on its creator's posting accounts (CLP-92). Safe to repeat
    (one post per clip and account); an error is logged and never fails the approval."""
    accounts = request.app.state.accounts
    if not accounts:
        return
    sensitive = _clip_sensitive(request, clip)
    if sensitive:  # never auto-posted, even after the faces check (CLP-92)
        flash(request, f"Clip {clip.id} is sensitive: not scheduled for posting.")
        return
    try:
        created = schedule_for_clip(
            conn,
            clip.id,
            accounts,
            _now(request),
            campaigns=request.app.state.campaigns,
            media_root=request.app.state.media_root,
        )
    except Exception:
        logger.exception("scheduling posts for clip %d failed", clip.id)
        flash(request, f"Clip {clip.id}: scheduling posts failed; see the server log.")
        return
    _tag_posts(request, conn, created)
    held = [p for p in created if p.status == PostStatus.HELD]
    scheduled = len(created) - len(held)
    earlier = [
        p
        for p in post_repo.list_posts(conn, statuses=(PostStatus.HELD,), clip_id=clip.id)
        if p not in held
    ]
    if earlier:
        # Approving again does not re-check posts held before (one post per account).
        flash(
            request,
            f"Clip {clip.id} has {len(earlier)} post(s) still held from before; run"
            " `clipper posts recheck` to check them again.",
        )
    if scheduled:
        flash(request, f"Scheduled {scheduled} post(s) for clip {clip.id}.")
    if held:
        # The reasons are on the Scheduled page; the flash says where to look.
        flash(
            request,
            f"Clip {clip.id}: {len(held)} post(s) held by the pre-flight"
            f" ({', '.join(p.account_id for p in held)}); see Scheduled for the reasons.",
        )


def _tag_posts(request: Request, conn: sqlite3.Connection, posts: list[Post]) -> None:
    """Format tags for the insights page (CLP-154), YouTube posts only, stored by post id
    until the post has a video id. A failure is logged and never fails the approval; the
    insights job fills in tags a post is missing."""
    accounts = request.app.state.accounts
    for post in posts:
        if post.platform != "youtube":
            continue  # insights cover YouTube channels only
        try:
            zone = next((a.timezone for a in accounts if a.id == post.account_id), "UTC")
            tag_post(conn, post, zone)
        except Exception:  # insights never block an approval
            logger.exception("tagging post %d failed", post.id)


def export_in_background(state: State, clip_id: int) -> None:
    """Export one clip on its own connection; skipped if that clip is already exporting."""
    locks = state.export_locks
    if not locks.try_acquire(clip_id):
        logger.info("export of clip %d already running; skipped", clip_id)
        return
    try:
        now = datetime.fromtimestamp(state.wall_clock(), UTC)
        sweep_staging(state.output_dir, now)
        conn = connect(state.db_path)
        try:
            export_clip(
                conn,
                clip_id,
                output_dir=state.output_dir,
                media_root=state.media_root,
                now=now,
                rclone_remote=state.rclone_remote,
                runner=state.export_runner,
            )
        finally:
            conn.close()
    except Exception:
        logger.exception("background export of clip %d crashed", clip_id)
    finally:
        locks.release(clip_id)


@router.post("/clip/{clip_id}/reject")
def reject_clip(
    request: Request,
    clip_id: ClipId,
    _user: User,
    conn: Conn,
    view: View,
    reason_tag: Annotated[str, Form(max_length=32)] = "",
    version: FormVersion = None,
) -> Response:
    if reason_tag not in REJECT_REASONS:
        return _action_error(request, "Pick a reject reason.", 422)
    try:
        result = clips.reject(conn, clip_id, reason_tag, _now(request), expected_version=version)
    except LookupError:
        raise HTTPException(status_code=404, detail="clip not found") from None
    except InvalidTransition as exc:
        return _action_error(request, f"Cannot reject: clip is {exc.current}.", 409)
    if result.changed:
        flash(request, f"Clip {clip_id} rejected ({reason_tag}).")
    return _move_on(request, conn, clip_id, view)


# The form bound only caps the request size; the note's limit is checked by
# `request_regenerate` so the reviewer gets the review app's own error.
RegenerateNote = Annotated[str, Form(max_length=4_000)]
PageVersion = Annotated[int, Form(ge=1, le=MAX_ID)]
"""The version the page showed; required, so a regenerate never lands on another version."""


@router.post("/clip/{clip_id}/regenerate")
def regenerate_clip(
    request: Request,
    clip_id: ClipId,
    _user: User,
    conn: Conn,
    view: View,
    version: PageVersion,
    note: RegenerateNote = "",
) -> Response:
    """ "Regenerate with note" on a commentary Short (CLP-149b): record the request and move
    the Short to `re_rendering`; the worker writes, voices and renders the new version.
    Only from `pending_review`, on the version the page showed, at most 3 times per Short."""
    try:
        regenerate.request_regenerate(conn, clip_id, note, _now(request), expected_version=version)
    except LookupError:
        raise HTTPException(status_code=404, detail="commentary Short not found") from None
    except regenerate.RegenerateRefused as exc:
        return _action_error(request, str(exc), exc.status_code)
    flash(request, f"Clip {clip_id}: regenerating with your note.")
    location = f"/clip/{clip_id}{_view_query(view)}"
    if _is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": location})
    return RedirectResponse(location, status_code=303)


@router.get("/media/clip/{clip_id}/{version}/{kind}")
def clip_media(
    request: Request, clip_id: ClipId, version: VersionNo, kind: str, _user: User, conn: Conn
) -> Response:
    if kind not in ("video", "thumb"):
        raise HTTPException(status_code=404)
    ver = clips.get_version(conn, clip_id, version)
    if ver is None:
        raise HTTPException(status_code=404)
    stored = ver.video_path if kind == "video" else ver.thumb_path
    path = clips.resolve_media_path(request.app.state.media_root, stored)
    if path is None:
        raise HTTPException(status_code=404)
    suffix = path.suffix.lower()
    if kind == "video":
        if suffix != ".mp4":
            raise HTTPException(status_code=404)
        media_type = "video/mp4"
    else:
        media_type = _THUMB_TYPES.get(suffix, "")
        if not media_type:
            raise HTTPException(status_code=404)
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": MEDIA_CACHE_CONTROL},
    )


# Form bounds only cap the request size; the platform limits are checked by `Variant`.
VariantTitle = Annotated[str | None, Form(max_length=1_000)]
VariantCaption = Annotated[str | None, Form(max_length=20_000)]


@router.post("/clip/{clip_id}/variants")
def edit_variants(
    request: Request,
    clip_id: ClipId,
    _user: User,
    conn: Conn,
    view: View,
    version: Annotated[int, Form(ge=1, le=MAX_ID)],
    fingerprint_seen: Annotated[str, Form(alias="fingerprint", max_length=64)],
    tiktok_title: VariantTitle = None,
    tiktok_caption: VariantCaption = None,
    instagram_title: VariantTitle = None,
    instagram_caption: VariantCaption = None,
    youtube_title: VariantTitle = None,
    youtube_caption: VariantCaption = None,
    facebook_title: VariantTitle = None,
    facebook_caption: VariantCaption = None,
) -> Response:
    """The reviewer's per-platform title and caption (CLP-96), before approval only. Fields
    left out keep their text; hashtags are not edited here. `fingerprint` is the variants the
    page showed: a save made after another one (a second tab) is a 409, not an overwrite.
    Audited as `variants_edited`."""
    clip = clips.get_clip(conn, clip_id)
    if clip is None:
        raise HTTPException(status_code=404, detail="clip not found")
    if version != clip.current_version or clip.status not in REVIEWABLE:
        current = f"{clip.status} (version {clip.current_version})"
        return _action_error(request, f"Cannot edit: clip is {current}.", 409)
    if fingerprint(clip.current.variants) != fingerprint_seen:
        return _action_error(
            request, "Cannot edit: the platform text was changed since this page loaded.", 409
        )
    edits = {
        "tiktok": (tiktok_title, tiktok_caption),
        "instagram": (instagram_title, instagram_caption),
        "youtube": (youtube_title, youtube_caption),
        "facebook": (facebook_title, facebook_caption),
    }
    variants = clip.current.variants
    changed: dict[str, Variant] = {}
    problems: list[str] = []
    for platform in PLATFORMS:
        title, caption = edits[platform]
        old = variants[platform]
        if title is None and caption is None:
            continue
        try:
            new = Variant.model_validate(
                {
                    "title": old.title if title is None else title,
                    "caption": old.caption if caption is None else caption,
                    "hashtags": old.hashtags,
                },
                context={"platform": platform},
            )
        except ValidationError as exc:
            problems += [e["msg"].removeprefix("Value error, ") for e in exc.errors()]
            continue
        if platform == "youtube" and title is not None and not new.title:
            problems.append("youtube title cannot be empty")
        elif new != old:
            changed[platform] = new
    if problems:
        return _action_error(request, "Not saved. " + "; ".join(problems), 422)
    if changed:
        try:
            clips.edit_variants(
                conn,
                clip_id,
                changed,
                _now(request),
                expected_version=version,
                expected_fingerprint=fingerprint_seen,
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="clip not found") from None
        except InvalidTransition as exc:
            return _action_error(request, f"Cannot edit: clip is {exc.current}.", 409)
        flash(request, f"Saved the platform text for clip {clip_id}.")
    location = f"/clip/{clip_id}{_view_query(view)}"
    if _is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": location})
    return RedirectResponse(location, status_code=303)
