"""Event management endpoints for multi-user tasting events."""

import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from loguru import logger
from pydantic import ValidationError

from ...core.models import BottleMetadata
from ...db.repositories import get_bottle_repo, get_event_repo
from ...db.repositories.bottle_repo import SQLiteBottleRepository
from ...db.repositories.event_repo import SQLiteEventRepository
from ..auth.dependencies import require
from ..auth.models import AuthenticatedUser
from ..cookies import is_secure_request
from ..schemas.events import (
    AddEventBottleRequest,
    AddEventCocktailRequest,
    AddTempBottleRequest,
    CocktailRating,
    CreateCocktailEventRequest,
    CreateEventRequest,
    Event,
    EventBottle,
    EventCocktail,
    EventMode,
    EventStatus,
    EventType,
    JoinEventRequest,
    SubmitCocktailRatingRequest,
)
from ..services.duplicate_service import build_duplicate_matches
from ..templating import make_templates
from .bottles.extraction import extraction_stream
from .bottles.save import MEDIA_DIR, clean_bottle_data, copy_temp_label

router = APIRouter()

# Set up templates
templates_dir = Path(__file__).parent.parent / "templates"
templates = make_templates(templates_dir)


def _can_manage_events(request: Request, user: AuthenticatedUser) -> bool:
    """True if the user holds events.manage (host/admin view)."""
    auth_config = getattr(request.app.state, "auth_config", None)
    return bool(auth_config and auth_config.has_permission(user.role, "events.manage"))


def _redact_blind_bottles(event: dict, can_manage: bool) -> dict:
    """Hide real bottle names on blind events that haven't been revealed.

    The templates only display blind numbers pre-reveal, but the API payload
    must not leak bottle identities to participants either.
    """
    if can_manage or not event.get("is_blind") or event.get("status") != EventStatus.OPEN:
        return event
    for bottle in event.get("bottles", []):
        number = bottle.get("blind_number")
        bottle["bottle_name"] = f"Bottle #{number}" if number else "Mystery Bottle"
    return event


# ============================================================================
# PAGE ROUTES
# ============================================================================

@router.get("/events", include_in_schema=False, dependencies=[Depends(require("events.view"))])
async def events_list_page(request: Request):
    """Browse all available events."""
    return templates.TemplateResponse(request, "events.html")


@router.get("/events/{event_id}", include_in_schema=False, dependencies=[Depends(require("events.view"))])
async def event_detail_page(event_id: str, request: Request):
    """Event detail and participation page."""
    return templates.TemplateResponse(request, "event_detail.html", {
        "event_id": event_id
    })


@router.get("/events/{event_id}/results", include_in_schema=False, dependencies=[Depends(require("events.view"))])
async def event_results_page(event_id: str, request: Request):
    """Event results and rankings page."""
    return templates.TemplateResponse(request, "event_results.html", {
        "event_id": event_id
    })


# ============================================================================
# API ROUTES - EVENT CRUD
# ============================================================================

@router.post("/api/v1/events", dependencies=[Depends(require("events.create"))])
async def create_event(
    request_data: CreateEventRequest,
    repo: SQLiteEventRepository = Depends(get_event_repo),
    bottle_repo: SQLiteBottleRepository = Depends(get_bottle_repo),
):
    """Create a new tasting event."""
    try:
        # Validate blind numbers if blind mode
        if request_data.is_blind and request_data.bottle_ids:
            if not request_data.blind_numbers:
                raise HTTPException(
                    status_code=400,
                    detail="Blind numbers required when is_blind=True"
                )
            if len(request_data.blind_numbers) != len(request_data.bottle_ids):
                raise HTTPException(
                    status_code=400,
                    detail="Number of blind_numbers must match bottle_ids"
                )

        # Validate bottles exist in database
        bottles = []
        for i, bottle_id in enumerate(request_data.bottle_ids):
            bottle = bottle_repo.get_by_id(int(bottle_id))
            if not bottle:
                raise HTTPException(
                    status_code=404,
                    detail=f"Bottle not found for ID: {bottle_id}"
                )

            # Build bottle name from metadata (year/batch included so
            # near-identical bottlings stay tellable apart on event pages)
            bottle_name = bottle.display_name

            event_bottle = EventBottle(
                bottle_id=bottle_id,
                bottle_name=bottle_name,
                bottle_path=str(bottle_id),
                blind_number=(
                    request_data.blind_numbers[i]
                    if request_data.is_blind and request_data.blind_numbers
                    else None
                )
            )
            bottles.append(event_bottle)

        # Create event
        event_id = str(uuid.uuid4())
        event = Event(
            event_id=event_id,
            name=request_data.name,
            beverage_type=request_data.beverage_type,
            is_blind=request_data.is_blind,
            status=EventStatus.OPEN,
            host_name=request_data.host_name,
            created_at=datetime.now(),
            bottles=bottles,
            participants={}
        )

        # Persist to database
        repo.create(event.model_dump())
        logger.info(f"Created event: {event_id} - {request_data.name} ({len(bottles)} bottles)")

        return event

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/v1/events")
async def list_events(
    request: Request,
    user: AuthenticatedUser = Depends(require("events.view")),
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Get all events."""
    try:
        can_manage = _can_manage_events(request, user)
        events = [_redact_blind_bottles(e, can_manage) for e in repo.get_all()]
        logger.debug(f"Retrieved {len(events)} events")
        return events

    except Exception as e:
        logger.error(f"Failed to list events: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/v1/events/{event_id}")
async def get_event(
    event_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require("events.view")),
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Get event details."""
    try:
        event = repo.get_by_id(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")

        logger.debug(f"Retrieved event: {event_id}")
        return _redact_blind_bottles(event, _can_manage_events(request, user))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# API ROUTES - PARTICIPANT MANAGEMENT
# ============================================================================

@router.post("/api/v1/events/{event_id}/join", dependencies=[Depends(require("events.participate"))])
async def join_event(
    event_id: str,
    request_data: JoinEventRequest,
    request: Request,
    response: Response,
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Join an event as a participant."""

    try:
        event = repo.get_by_id(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")

        # Check if event is open
        if event["status"] == EventStatus.CLOSED:
            raise HTTPException(status_code=400, detail="Event is closed")

        # Generate participant ID
        participant_id = str(uuid.uuid4())

        # Add participant via repo
        repo.add_participant(event_id, {
            "participant_id": participant_id,
            "name": request_data.participant_name,
        })
        logger.info(f"Participant {request_data.participant_name} joined event {event_id}")

        # Read existing multi-event session cookie
        existing_sessions = {}
        if "participant_sessions" in request.cookies:
            try:
                cookie_value = request.cookies["participant_sessions"]
                decoded_value = unquote(cookie_value)
                existing_sessions = json.loads(decoded_value)
            except Exception as e:
                logger.warning(f"Failed to parse existing participant_sessions cookie: {e}")
                existing_sessions = {}

        # Add this event's session to the multi-event cookie
        existing_sessions[event_id] = {
            "participant_id": participant_id,
            "participant_name": request_data.participant_name
        }

        # Set multi-event participant sessions cookie
        # Note: httponly=False so JavaScript can read it for auto-filling forms
        # URL-encode the JSON to avoid escaping issues
        cookie_value = quote(json.dumps(existing_sessions))
        response.set_cookie(
            key="participant_sessions",
            value=cookie_value,
            path="/",  # Must be "/" so cookie is sent on all paths
            max_age=7 * 24 * 3600,  # 7 days (longer since it covers multiple events)
            httponly=False,  # Must be False so JavaScript can access it
            secure=is_secure_request(request),
            samesite="lax"
        )

        return {
            "participant_id": participant_id,
            "participant_name": request_data.participant_name,
            "event_id": event_id
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to join event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# API ROUTES - EVENT STATUS MANAGEMENT
# ============================================================================

@router.put("/api/v1/events/{event_id}/reveal", dependencies=[Depends(require("events.manage"))])
async def reveal_event(
    event_id: str,
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Reveal bottle names (transition from blind to revealed)."""
    try:
        event = repo.get_by_id(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")

        # Check if event is blind
        if not event["is_blind"]:
            raise HTTPException(status_code=400, detail="Event is not a blind tasting")

        # Check current status
        if event["status"] == EventStatus.REVEALED:
            return {"message": "Event already revealed", "event": event}

        if event["status"] == EventStatus.CLOSED:
            raise HTTPException(status_code=400, detail="Cannot reveal a closed event")

        # Update status
        updated_event = repo.update_status(event_id, EventStatus.REVEALED)
        logger.info(f"Event {event_id} revealed")

        return {"message": "Event revealed", "event": updated_event}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to reveal event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/api/v1/events/{event_id}/close", dependencies=[Depends(require("events.manage"))])
async def close_event(
    event_id: str,
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Close an event (no more tastings allowed)."""
    try:
        event = repo.get_by_id(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")

        # Check current status
        if event["status"] == EventStatus.CLOSED:
            return {"message": "Event already closed", "event": event}

        # Update status
        updated_event = repo.update_status(event_id, EventStatus.CLOSED)
        logger.info(f"Event {event_id} closed")

        return {"message": "Event closed", "event": updated_event}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to close event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/api/v1/events/{event_id}", dependencies=[Depends(require("events.manage"))])
async def delete_event(
    event_id: str,
    repo: SQLiteEventRepository = Depends(get_event_repo),
    bottle_repo: SQLiteBottleRepository = Depends(get_bottle_repo),
):
    """Delete an event, and the temp bottles it owns (with everyone's scores
    for them). Kept (promoted) bottles are collection bottles and stay."""
    try:
        temp_ids = bottle_repo.temp_bottle_ids(event_id)
        deleted = repo.delete(event_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Event not found")

        removed = 0
        for bottle_id in temp_ids:
            # Another event may also use this temp bottle: hand it over rather
            # than delete that event's scores along with this one.
            others = repo.events_using_bottle(bottle_id)
            if others:
                bottle_repo.reassign_temp(bottle_id, others[0])
                continue
            bottle_repo.delete(bottle_id)  # cascades its tastings (FKs are ON)
            shutil.rmtree(MEDIA_DIR / "bottles" / str(bottle_id), ignore_errors=True)
            removed += 1

        logger.info(f"Deleted event: {event_id} ({removed} temp bottle(s) removed)")
        return {"status": "deleted", "event_id": event_id, "temp_bottles_deleted": removed}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# API ROUTES - EVENT BOTTLES
# ============================================================================

def _open_bottle_event(repo: SQLiteEventRepository, event_id: str) -> dict:
    """The event, if it's a bottle event that still takes bottles; else HTTP error."""
    event = repo.get_by_id(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    if event.get("event_type") != EventType.BOTTLE:
        raise HTTPException(status_code=400, detail="Not a bottle event")
    if event["status"] == EventStatus.CLOSED:
        raise HTTPException(status_code=400, detail="Event is closed")
    return event


def _add_to_event(
    event: dict,
    bottle_id: str,
    bottle: BottleMetadata,
    repo: SQLiteEventRepository,
    blind_number: int | None = None,
    temporary: bool = False,
) -> dict:
    """Add a bottle to an event. Shared by the collection add and the snap add,
    so both get the 409 for repeats, blind numbering and blind-safe replies."""
    event_id = event["event_id"]
    if any(b["bottle_id"] == bottle_id for b in event["bottles"]):
        raise HTTPException(status_code=409, detail="Bottle is already in this event")

    number = None
    if event["is_blind"]:
        used_numbers = {b["blind_number"] for b in event["bottles"] if b["blind_number"]}
        if blind_number is not None:
            if blind_number in used_numbers:
                raise HTTPException(
                    status_code=400,
                    detail=f"Blind number {blind_number} is already taken"
                )
            number = blind_number
        else:
            number = max(used_numbers, default=0) + 1

    bottle_name = bottle.display_name
    event_bottle = EventBottle(
        bottle_id=bottle_id,
        bottle_name=bottle_name,
        bottle_path=str(bottle_id),
        blind_number=number,
        temporary=temporary,
    )

    repo.add_bottle_to_event(event_id, event_bottle.model_dump(exclude={"temporary"}))
    logger.info(
        f"Added bottle '{bottle_name}' to event {event_id}"
        f"{f' as blind #{number}' if number else ''}"
    )

    # Blind events: don't echo the bottle identity back in a payload the
    # participant UI might surface — return the blind number only.
    if event["is_blind"] and event["status"] == EventStatus.OPEN:
        return {
            "message": "Bottle added",
            "bottle": {
                "bottle_id": bottle_id,
                "bottle_name": f"Bottle #{number}",
                "blind_number": number,
            },
        }
    return {"message": "Bottle added", "bottle": event_bottle.model_dump()}


@router.post("/api/v1/events/{event_id}/bottles", dependencies=[Depends(require("events.participate"))])
async def add_event_bottle(
    event_id: str,
    request_data: AddEventBottleRequest,
    repo: SQLiteEventRepository = Depends(get_event_repo),
    bottle_repo: SQLiteBottleRepository = Depends(get_bottle_repo),
):
    """Add a bottle to an existing bottle event (blind or standard).

    For blind events the bottle gets the next unused blind number unless one
    is supplied, so late additions stay anonymous to everyone but the person
    who added them.
    """
    try:
        event = _open_bottle_event(repo, event_id)

        try:
            bottle = bottle_repo.get_by_id(int(request_data.bottle_id))
        except ValueError:
            bottle = None
        if not bottle:
            raise HTTPException(
                status_code=404,
                detail=f"Bottle not found for ID: {request_data.bottle_id}"
            )

        return _add_to_event(event, request_data.bottle_id, bottle, repo, request_data.blind_number)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to add bottle to event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================================
# API ROUTES - SNAPPED (TEMP) BOTTLES
# ============================================================================
# A bottle someone brought that isn't in the collection: photograph it, the
# label model extracts the fields, a participant checks them, and it joins the
# event as a temp bottle (bottles.temp_event_id). Temp bottles stay out of the
# collection, keep their scores, and are deleted with the event unless kept.

@router.post("/api/v1/events/{event_id}/bottles/snap", dependencies=[Depends(require("events.participate"))])
async def snap_event_bottle(
    event_id: str,
    file: UploadFile = File(...),
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Extract a bottle's fields from a label photo, streamed as SSE.

    Same pipeline and event format as /api/v1/bottles/upload/stream (which is
    admin-only); this one is open to anyone in the event. Nothing is saved:
    the "complete" event's bottle goes to POST .../bottles/temp after review.
    """
    event = _open_bottle_event(repo, event_id)
    file_content = await file.read()
    return extraction_stream(
        file_content,
        file.filename or "snap.jpg",
        upload_type="bottle_image",
        beverage_type=event["beverage_type"],
    )


@router.post("/api/v1/events/{event_id}/bottles/temp", dependencies=[Depends(require("events.participate"))])
async def add_temp_bottle(
    event_id: str,
    request_data: AddTempBottleRequest,
    repo: SQLiteEventRepository = Depends(get_event_repo),
    bottle_repo: SQLiteBottleRepository = Depends(get_bottle_repo),
):
    """Add a snapped bottle to the event.

    Returns {"status": "duplicate_found", "duplicates": [...]} when it looks
    like a collection bottle (the UI offers "use that one"; resend with
    add_as_new to override). Otherwise {"status": "added", "temporary": bool,
    "message", "bottle"} - temporary is False when an identical bottle already
    existed and was reused.
    """
    try:
        event = _open_bottle_event(repo, event_id)

        data = clean_bottle_data(request_data.bottle)
        for key in ("id", "label_image_url", "vault_path", "inventory", "buy",
                    "purchase_source", "purchase_link", "order_ref", "order_date"):
            data.pop(key, None)
        data["type"] = event["beverage_type"]
        data.setdefault("source", "image")
        try:
            bottle = BottleMetadata(**data)
        except ValidationError as e:
            fields = ", ".join(str(err["loc"][0]) for err in e.errors() if err.get("loc"))
            raise HTTPException(status_code=400, detail=f"Check these fields: {fields}")

        # The same bottle already stored (collection or another tasting's temp):
        # reuse it. The unique constraint wouldn't allow a second row anyway.
        exact = bottle_repo.find_exact(bottle.producer, bottle.name, bottle.year, bottle.type)
        if exact:
            temporary = bottle_repo.temp_event_of(int(exact.id)) is not None
            result = _add_to_event(event, str(exact.id), exact, repo, temporary=temporary)
            return {"status": "added", "temporary": temporary, "reused": True, **result}

        if not request_data.add_as_new:
            duplicates = build_duplicate_matches(bottle, bottle_repo.get_all(bottle.type))
            if duplicates:
                return {"status": "duplicate_found", "duplicates": duplicates}

        created = bottle_repo.create_temp(bottle, event_id)
        if request_data.upload_id:
            try:
                uuid.UUID(request_data.upload_id)  # it becomes a path; no traversal
            except ValueError:
                logger.warning(f"Ignoring malformed upload_id {request_data.upload_id!r}")
            else:
                copy_temp_label(request_data.upload_id, str(created.id), bottle_repo)

        result = _add_to_event(event, str(created.id), created, repo, temporary=True)
        logger.info(f"Temp bottle {created.id} created for event {event_id}")
        return {"status": "added", "temporary": True, "reused": False, **result}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to add snapped bottle: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/v1/events/{event_id}/bottles/{bottle_id}/keep", dependencies=[Depends(require("events.manage"))])
async def keep_temp_bottle(
    event_id: str,
    bottle_id: str,
    bottle_repo: SQLiteBottleRepository = Depends(get_bottle_repo),
):
    """Move a temp bottle into the collection; it then survives the event."""
    try:
        bid = int(bottle_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Bottle not found")
    owner = bottle_repo.temp_event_of(bid)
    if owner is None:
        if bottle_repo.get_by_id(bid) is None:
            raise HTTPException(status_code=404, detail="Bottle not found")
        return {"status": "kept", "bottle_id": bottle_id, "message": "Already in the collection"}
    if owner != event_id:
        raise HTTPException(status_code=400, detail="Bottle belongs to a different event")
    bottle_repo.promote(bid)
    logger.info(f"Temp bottle {bid} from event {event_id} added to the collection")
    return {"status": "kept", "bottle_id": bottle_id, "message": "Added to the collection"}


# ============================================================================
# API ROUTES - COCKTAIL EVENTS
# ============================================================================

@router.post("/api/v1/events/cocktail", dependencies=[Depends(require("events.create"))])
async def create_cocktail_event(
    request_data: CreateCocktailEventRequest,
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Create a cocktail tasting event (blind or flight mode)."""
    try:
        # Validate: blind mode requires cocktails upfront
        if request_data.event_mode == EventMode.BLIND:
            if not request_data.cocktails:
                raise HTTPException(
                    status_code=400,
                    detail="Cocktails required for blind mode"
                )
            # Ensure blind numbers are set
            for i, c in enumerate(request_data.cocktails):
                if c.blind_number is None:
                    c.blind_number = i + 1

        event_id = str(uuid.uuid4())
        event = Event(
            event_id=event_id,
            name=request_data.name,
            beverage_type="cocktail",
            is_blind=(request_data.event_mode == EventMode.BLIND),
            status=EventStatus.OPEN,
            host_name=request_data.host_name,
            created_at=datetime.now(),
            bottles=[],
            participants={},
            event_type=EventType.COCKTAIL,
            event_mode=request_data.event_mode,
            cocktails=request_data.cocktails,
        )

        repo.create(event.model_dump())
        logger.info(
            f"Created cocktail event: {event_id} - {request_data.name} "
            f"({request_data.event_mode.value} mode, "
            f"{len(request_data.cocktails)} cocktails)"
        )

        return event

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to create cocktail event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/v1/events/{event_id}/cocktails", dependencies=[Depends(require("events.participate"))])
async def add_event_cocktail(
    event_id: str,
    request_data: AddEventCocktailRequest,
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Add a cocktail to a flight event (flight mode only)."""
    try:
        event = repo.get_by_id(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")

        if event.get("event_type") != EventType.COCKTAIL:
            raise HTTPException(status_code=400, detail="Not a cocktail event")

        if event.get("event_mode") != EventMode.FLIGHT:
            raise HTTPException(
                status_code=400,
                detail="Can only add cocktails to flight mode events"
            )

        if event["status"] == EventStatus.CLOSED:
            raise HTTPException(status_code=400, detail="Event is closed")

        cocktail = EventCocktail(
            cocktail_name=request_data.cocktail_name,
            recipe_id=request_data.recipe_id,
            bartender=request_data.bartender,
            added_at=datetime.now(),
        )

        repo.add_cocktail_to_event(event_id, cocktail.model_dump())
        logger.info(
            f"Added cocktail '{request_data.cocktail_name}' to event {event_id}"
        )

        return {"message": "Cocktail added", "cocktail": cocktail}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to add cocktail to event: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/v1/events/{event_id}/cocktail-ratings", dependencies=[Depends(require("events.participate"))])
async def submit_cocktail_rating(
    event_id: str,
    request_data: SubmitCocktailRatingRequest,
    request: Request,
    repo: SQLiteEventRepository = Depends(get_event_repo),
):
    """Submit a rating for a cocktail in an event."""
    try:
        event = repo.get_by_id(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")

        if event.get("event_type") != EventType.COCKTAIL:
            raise HTTPException(status_code=400, detail="Not a cocktail event")

        if event["status"] == EventStatus.CLOSED:
            raise HTTPException(status_code=400, detail="Event is closed")

        # Find participant from cookie
        participant_id = None
        if "participant_sessions" in request.cookies:
            try:
                decoded = unquote(request.cookies["participant_sessions"])
                sessions = json.loads(decoded)
                session = sessions.get(event_id)
                if session:
                    participant_id = session.get("participant_id")
            except Exception:
                pass

        if not participant_id or participant_id not in event["participants"]:
            raise HTTPException(
                status_code=403, detail="Must join event first"
            )

        # Verify the cocktail exists in the event
        cocktail_names = [c["cocktail_name"] for c in event["cocktails"]]
        if request_data.cocktail_name not in cocktail_names:
            raise HTTPException(
                status_code=404,
                detail=f"Cocktail '{request_data.cocktail_name}' not in this event"
            )

        # Add/update rating via repo
        rating = CocktailRating(
            cocktail_name=request_data.cocktail_name,
            score=request_data.score,
            notes=request_data.notes,
        )

        repo.add_cocktail_rating(
            participant_id=participant_id,
            cocktail_name=request_data.cocktail_name,
            score=request_data.score,
            notes=request_data.notes,
        )

        logger.info(
            f"Rating submitted for '{request_data.cocktail_name}' "
            f"in event {event_id} by participant {participant_id}"
        )

        return {"message": "Rating submitted", "rating": rating}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to submit cocktail rating: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
