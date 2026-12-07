"""Bottle upload and extraction endpoints - STATELESS (no sessions)."""

import asyncio
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from loguru import logger

from ...auth.dependencies import require
from ...services.extraction_service import ExtractionService
from ...templating import make_templates


def _sse(data: dict) -> str:
    """Format a server-sent event."""
    return f"data: {json.dumps(data)}\n\n"


def _format_extraction_error(e: Exception) -> str:
    """Convert exceptions into user-friendly error messages."""
    err_str = str(e)
    err_lower = err_str.lower()

    if isinstance(e, httpx.TimeoutException) or "timed out" in err_lower or "timeout" in err_lower:
        return (
            "Request timed out. The model may be loading — this can take 2–5 minutes "
            "for large models. Please wait a moment and try again."
        )
    if isinstance(e, httpx.ConnectError) or "connection refused" in err_lower or "connect" in err_lower:
        return (
            "Cannot connect to LM Studio. Please make sure LM Studio is running "
            "and a model is loaded."
        )
    if "model" in err_lower and ("not loaded" in err_lower or "load" in err_lower):
        return (
            "The model is not loaded in LM Studio. Please open LM Studio, "
            "load a vision model, and try again."
        )
    if "failed to extract" in err_lower or "none" in err_lower:
        return (
            "Could not extract bottle data from the image. "
            "Make sure the label is clearly visible and try again."
        )
    if "file too large" in err_lower:
        return "File is too large. Please use a smaller image."
    if "invalid file type" in err_lower:
        return "Invalid file type. Please upload a JPEG, PNG, or PDF."
    # Fall back to the raw message, stripped of internal details
    return f"Extraction failed: {err_str}"


# Seconds between heartbeat events while an extraction runs. Must stay well under
# the tightest plausible upstream proxy idle-timeout (nginx proxy_read_timeout
# defaults to 60s). Module-level so tests can shrink it.
_HEARTBEAT_INTERVAL_SECONDS = 15


async def _await_with_heartbeat(coro, on_status, status, message_fn, interval=None):
    """Await `coro` while emitting a heartbeat status event every `interval`
    seconds.

    The extraction LLM call can run for ~100s+ with no output. An SSE response
    that goes silent that long trips an upstream proxy idle-timeout before the
    'complete' event ever lands (nginx proxy_read_timeout defaults to 60s;
    Cloudflare's 524 fires ~100s) — so the browser sees a failure even though
    the backend finishes fine. Periodic heartbeats keep the stream alive.

    Returns the coroutine's result; re-raises its exception.
    """

    if interval is None:
        interval = _HEARTBEAT_INTERVAL_SECONDS

    task = asyncio.ensure_future(coro)
    start = time.monotonic()
    while True:
        done, _ = await asyncio.wait({task}, timeout=interval)
        if done:
            return task.result()  # re-raises if the extraction failed
        elapsed = int(time.monotonic() - start)
        await on_status(status, message_fn(elapsed))


router = APIRouter()

# Templates
templates_dir = Path(__file__).parent.parent / "templates"
templates = make_templates(templates_dir)


def _resolve_ocr_target(core_config) -> tuple[str, str, str | None]:
    """Resolve (model_name, base_url, api_key) for the OCR/vision provider.

    The api_key is resolved the same way LMStudioProvider does it, so every
    standalone HTTP call to LM Studio authenticates identically to the real
    extraction call (GROUND_TRUTH.md #3).
    """
    routing = core_config.llm.get("routing", {})
    providers_cfg = core_config.llm.get("providers", {})
    ocr_cfg = providers_cfg.get(routing.get("ocr", "lm_studio_vision"), {})
    model_name = ocr_cfg.get("model", "vision model")
    base_url = ocr_cfg.get("base_url", "http://localhost:1234/v1")
    api_key = (
        ocr_cfg.get("api_key")
        or (os.environ.get(ocr_cfg["api_key_env"]) if ocr_cfg.get("api_key_env") else None)
        or os.environ.get("LM_STUDIO_API_KEY")
    )
    return model_name, base_url, api_key


# ── Model pre-warm ───────────────────────────────────────────────────────────
# LM Studio JIT-loads a model on the first *inference* request that names it,
# so with a cold model the first import pays the full load (60-80s) inside the
# upload request. The upload page fires warm-model on page load; a 1-token
# completion triggers the JIT load before the user clicks Import. One warm
# task in flight at a time; successes are debounced so reloads don't spam.
_WARM_DEBOUNCE_SECONDS = 60
_warm_state: dict = {"task": None, "last_ok": None}


async def _send_warm_request(base_url: str, model_name: str, api_key: str | None) -> None:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": "ready"}],
        "max_tokens": 1,
        "temperature": 0,
    }
    # Long read timeout on purpose: this call is what rides out the model load.
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(300.0, connect=5.0), headers=headers
    ) as client:
        resp = await client.post(f"{base_url}/chat/completions", json=payload)
        resp.raise_for_status()


@router.post("/api/v1/bottles/warm-model", dependencies=[Depends(require("bottles.create"))])
async def warm_model():
    """Pre-warm the vision model so the first extraction doesn't pay the JIT load.

    Fire-and-forget: returns immediately; the load continues in the background.
    Failures are logged, never surfaced — the upload flow's own pre-flight
    still handles a cold/unreachable model.
    """
    from ...app import core_config

    if not core_config:
        raise HTTPException(status_code=500, detail="Service not initialized")

    task = _warm_state["task"]
    if task is not None and not task.done():
        return {"status": "warming"}
    last_ok = _warm_state["last_ok"]
    if last_ok is not None and time.monotonic() - last_ok < _WARM_DEBOUNCE_SECONDS:
        return {"status": "warm"}

    model_name, base_url, api_key = _resolve_ocr_target(core_config)

    async def _run():
        try:
            await _send_warm_request(base_url, model_name, api_key)
            _warm_state["last_ok"] = time.monotonic()
            logger.info(f"Model pre-warm complete: {model_name}")
        except Exception as e:
            logger.warning(f"Model pre-warm failed (non-fatal): {e}")

    _warm_state["task"] = asyncio.create_task(_run())
    return {"status": "warming"}


@router.post("/api/v1/bottles/upload", dependencies=[Depends(require("bottles.create"))])
async def upload_bottle(
    file: UploadFile = File(...),
    upload_type: str = Form("bottle_image"),  # bottle_image or manifest
    beverage_type: str = Form("auto"),  # wine, whiskey, auto
    expected_count: Optional[int] = Form(None),  # Expected bottle count (optional)
    purchase_source: Optional[str] = Form(None),  # Where bottle was purchased
    order_ref: Optional[str] = Form(None),  # Order/invoice reference (manifest = one order)
    order_date: Optional[str] = Form(None),  # Order date from the invoice (ISO)
    inventory: int = Form(0),  # Number of bottles in inventory
):
    """
    Upload and extract bottle data from image or manifest.

    NO SESSIONS - Returns JSON with bottle data directly.
    Frontend stores in client-side state (Alpine.js).

    Args:
        file: Uploaded file
        upload_type: Type of upload (bottle_image or manifest)
        beverage_type: Type of beverage (wine, whiskey, auto)
        expected_count: Expected number of bottles (helps improve extraction accuracy)
        purchase_source: Where the bottle was purchased
        order_ref: Order/invoice reference stamped on every bottle in this upload
        order_date: Date printed on the invoice (ISO YYYY-MM-DD)
        inventory: Number of bottles in inventory (default 0)

    Returns:
        {
            "upload_id": str,  # For temp file management
            "bottles": [...]    # Array of BottleMetadata objects as JSON
            "is_manifest": bool
        }
    """
    from ...app import core_config, upload_service

    if not upload_service or not core_config:
        raise HTTPException(status_code=500, detail="Service not initialized")

    logger.info(f"Processing bottle upload: {file.filename} (type: {upload_type}, beverage: {beverage_type}, expected_count: {expected_count})")

    try:
        # Generate upload ID for temp file management
        upload_id = str(uuid.uuid4())

        # Save uploaded file to /tmp/upload_{upload_id}/
        file_path = await upload_service.save_upload(file, upload_id)
        logger.info(f"Saved upload to: {file_path}")

        # Copy uploaded image to labels/label.jpg for display in modal.
        # Manifest uploads are documents (often PDFs), not label photos — copying
        # one here made save.py attach the whole invoice as every bottle's label.
        if upload_type == "bottle_image":
            import shutil
            from pathlib import Path
            upload_dir = Path(file_path).parent
            labels_dir = upload_dir / "labels"
            labels_dir.mkdir(exist_ok=True)

            label_path = labels_dir / "label.jpg"
            shutil.copy(file_path, label_path)
            logger.info(f"Copied label to: {label_path}")

        # Extract data based on upload type
        extraction_service = ExtractionService(core_config)

        if upload_type == "bottle_image":
            # Extract from single bottle label image
            bottle, extraction_meta = await extraction_service.extract_bottle_from_image(
                image_path=file_path,
                beverage_type=beverage_type
            )

            # Apply purchase info
            if purchase_source:
                bottle.purchase_source = purchase_source
            if order_ref:
                bottle.order_ref = order_ref
            if order_date:
                bottle.order_date = order_date
            bottle.inventory = inventory

            bottles = [extraction_service.bottle_to_dict(bottle)]

        elif upload_type == "manifest":
            # Extract multiple bottles from manifest
            extracted_bottles = await extraction_service.extract_bottles_from_manifest(
                file_path=file_path,
                beverage_type=beverage_type,
                expected_count=expected_count
            )

            # Apply purchase info to all bottles. One manifest == one order,
            # so the order stamp lands on every line item.
            for bottle in extracted_bottles:
                if purchase_source:
                    bottle.purchase_source = purchase_source
                if order_ref:
                    bottle.order_ref = order_ref
                if order_date:
                    bottle.order_date = order_date
                bottle.inventory = inventory

            bottles = [extraction_service.bottle_to_dict(bottle) for bottle in extracted_bottles]

        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported upload_type: {upload_type}"
            )

        logger.info(f"Extraction complete: {upload_id}, {len(bottles)} bottle(s)")

        # Return JSON directly - NO sessions!
        return {
            "upload_id": upload_id,
            "bottles": bottles,
            "is_manifest": upload_type == "manifest"
        }

    except Exception as e:
        logger.error(f"Bottle upload processing failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


def extraction_stream(
    file_content: bytes,
    file_name: str,
    *,
    upload_type: str = "bottle_image",
    beverage_type: str = "auto",
    expected_count: Optional[int] = None,
    purchase_source: Optional[str] = None,
    order_ref: Optional[str] = None,
    order_date: Optional[str] = None,
    inventory: int = 0,
) -> StreamingResponse:
    """The upload -> extract pipeline as an SSE response (event format in
    upload_bottle_stream's docstring). Shared by the upload page and the event
    snap route (web/routes/events.py), so both get the model wait and heartbeats.
    """
    from ...app import core_config, upload_service

    if not upload_service or not core_config:
        raise HTTPException(status_code=500, detail="Service not initialized")

    upload_id = str(uuid.uuid4())

    # Determine which LM Studio model/URL will be used for status messages
    model_name, lm_base_url, lm_api_key = _resolve_ocr_target(core_config)

    async def run_pipeline(on_status):
        """Run the full upload → extract pipeline, calling on_status at each stage."""
        try:
            # ── Stage 1: Save upload ──────────────────────────────────────────
            await on_status("uploading", "Saving image...")

            ext = Path(file_name).suffix or ".jpg"
            session_dir = upload_service.temp_dir / upload_id
            session_dir.mkdir(parents=True, exist_ok=True)
            file_path = session_dir / f"original{ext}"
            with open(file_path, "wb") as f:
                f.write(file_content)

            # Copy to labels subdirectory (used by the review modal).
            # Not for manifests: the document would become every bottle's label.
            if upload_type == "bottle_image":
                labels_dir = session_dir / "labels"
                labels_dir.mkdir(exist_ok=True)
                shutil.copy(file_path, labels_dir / "label.jpg")

            # ── Stage 2: Check / wait for model ──────────────────────────────
            await on_status(
                "checking_model",
                f"Connecting to LM Studio ({model_name})..."
            )
            model_ready, model_reason = await _poll_for_model(
                lm_base_url, model_name, on_status, api_key=lm_api_key
            )
            if not model_ready:
                if model_reason == "unreachable":
                    await on_status(
                        "error",
                        f"Extraction failed — can't reach LM Studio at {lm_base_url}. "
                        "Make sure LM Studio is running with the model loaded, then try again."
                    )
                else:
                    await on_status(
                        "error",
                        f"Extraction failed — the model '{model_name}' didn't load in time. "
                        "Open LM Studio, load the model, and try again."
                    )
                return

            # ── Stage 3: Extract ──────────────────────────────────────────────
            if upload_type == "bottle_image":
                await on_status("extracting", "Analyzing bottle label...")
            elif upload_type == "manifest":
                await on_status("extracting", "Processing manifest — this may take several minutes...")
            else:
                await on_status("error", f"Unsupported upload type: {upload_type}")
                return

            extraction_service = ExtractionService(core_config)

            if upload_type == "bottle_image":
                bottle, _ = await _await_with_heartbeat(
                    extraction_service.extract_bottle_from_image(
                        image_path=file_path,
                        beverage_type=beverage_type
                    ),
                    on_status,
                    "extracting",
                    lambda s: f"Analyzing bottle label... ({s}s elapsed)",
                )
                if purchase_source:
                    bottle.purchase_source = purchase_source
                if order_ref:
                    bottle.order_ref = order_ref
                if order_date:
                    bottle.order_date = order_date
                bottle.inventory = inventory
                bottles = [extraction_service.bottle_to_dict(bottle)]

            else:  # manifest
                extracted = await _await_with_heartbeat(
                    extraction_service.extract_bottles_from_manifest(
                        file_path=file_path,
                        beverage_type=beverage_type,
                        expected_count=expected_count
                    ),
                    on_status,
                    "extracting",
                    lambda s: f"Processing manifest... ({s}s elapsed)",
                )
                for b in extracted:
                    if purchase_source:
                        b.purchase_source = purchase_source
                    if order_ref:
                        b.order_ref = order_ref
                    if order_date:
                        b.order_date = order_date
                    b.inventory = inventory
                bottles = [extraction_service.bottle_to_dict(b) for b in extracted]

            logger.info(f"Stream extraction complete: {upload_id}, {len(bottles)} bottle(s)")

            # ── Stage 4: Done ─────────────────────────────────────────────────
            await on_status(
                "complete",
                f"Done! Found {len(bottles)} bottle(s).",
                upload_id=upload_id,
                bottles=bottles,
                is_manifest=upload_type == "manifest",
            )

        except Exception as e:
            logger.error(f"Stream pipeline failed: {e}", exc_info=True)
            await on_status("error", _format_extraction_error(e))

    async def event_stream():
        queue: asyncio.Queue = asyncio.Queue()

        async def on_status(status: str, message: str, **extra):
            await queue.put({"status": status, "message": message, **extra})

        task = asyncio.create_task(run_pipeline(on_status))

        try:
            while True:
                item = await queue.get()
                yield _sse(item)
                if item.get("status") in ("complete", "error"):
                    break
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/api/v1/bottles/upload/stream", dependencies=[Depends(require("bottles.create"))])
async def upload_bottle_stream(
    file: UploadFile = File(...),
    upload_type: str = Form("bottle_image"),
    beverage_type: str = Form("auto"),
    expected_count: Optional[int] = Form(None),
    purchase_source: Optional[str] = Form(None),
    order_ref: Optional[str] = Form(None),
    order_date: Optional[str] = Form(None),
    inventory: int = Form(0),
):
    """
    Upload and extract bottle data with real-time status updates via SSE.

    Returns a text/event-stream where each event is a JSON object:
      { "status": "uploading"|"checking_model"|"extracting"|"complete"|"error",
        "message": "...",
        ... extra fields on "complete" }

    On "complete":
      { "status": "complete", "upload_id": str, "bottles": [...], "is_manifest": bool }
    On "error":
      { "status": "error", "message": "..." }
    """
    # Read the file content NOW (before the generator starts — UploadFile is not re-readable)
    file_content = await file.read()
    file_name = file.filename or "upload"

    return extraction_stream(
        file_content,
        file_name,
        upload_type=upload_type,
        beverage_type=beverage_type,
        expected_count=expected_count,
        purchase_source=purchase_source,
        order_ref=order_ref,
        order_date=order_date,
        inventory=inventory,
    )


async def _poll_for_model(
    base_url: str,
    model_name: str,
    on_status,
    api_key: str | None = None,
    max_wait_seconds: int = 300,
    poll_interval: int = 8,
    unreachable_grace_seconds: float = 2,
) -> tuple[bool, str]:
    """
    Wait for the LM Studio model to be available, distinguishing two cases:

    - LM Studio reachable but the model not loaded yet → stream "model_loading"
      status events and poll up to max_wait_seconds (loading a large model into
      memory legitimately takes minutes).
    - LM Studio itself unreachable (process down / wrong port) → fail fast after
      a short grace, instead of burning the whole model-load window on a service
      that isn't there. Without this, an upload when LM Studio is down hangs for
      minutes before erroring (and an invalid-file upload never reaches the
      fast-fail in extraction).

    Returns (ok, reason): reason is "" on success, else "unreachable" or "timeout".
    """

    async def _probe() -> str:
        """Return 'loaded' | 'not_loaded' | 'unreachable'."""
        # Short connect timeout so a down/filtered port is detected in ~2s rather
        # than hanging the full read window (a closed port may RST instantly, but
        # a filtered one would otherwise stall to the read timeout).
        # Send the Bearer token when one is configured — LM Studio 0.4.x can
        # require an API key, and without it /models returns 401, which this
        # probe would misread as "unreachable" and fail-fast the upload even
        # though the authenticated extraction call itself would succeed.
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=2.0), headers=headers) as client:
                resp = await client.get(f"{base_url}/models")
            if resp.status_code != 200:
                return "unreachable"
            loaded = resp.json().get("data", [])
        except Exception:
            return "unreachable"
        for m in loaded:
            mid = m.get("id", "")
            if model_name in mid or mid in model_name:
                return "loaded"
        return "not_loaded"

    state = await _probe()
    if state == "loaded":
        return True, ""

    # LM Studio is down (not merely loading) → don't wait the full window. Allow a
    # short grace for a transient blip, then give up so the user sees the error
    # promptly rather than after minutes.
    if state == "unreachable":
        grace_start = time.monotonic()
        while time.monotonic() - grace_start < unreachable_grace_seconds:
            await asyncio.sleep(min(2, unreachable_grace_seconds))
            state = await _probe()
            if state == "loaded":
                return True, ""
            if state != "unreachable":
                break  # came back reachable → fall through to the load wait
        if state == "unreachable":
            return False, "unreachable"

    # Reachable but model not loaded → wait for it to finish loading.
    start = time.monotonic()
    while True:
        elapsed = int(time.monotonic() - start)
        if elapsed >= max_wait_seconds:
            return False, "timeout"

        remaining = max_wait_seconds - elapsed
        await on_status(
            "model_loading",
            f"Waiting for model to load... ({elapsed}s elapsed, "
            f"up to {remaining}s remaining). "
            "Large models can take 2–5 minutes to load into memory."
        )

        await asyncio.sleep(poll_interval)

        if (await _probe()) == "loaded":
            await on_status("model_ready", "Model is ready!")
            return True, ""


@router.get("/api/v1/bottles/search", dependencies=[Depends(require("bottles.view"))])
async def search_bottles(
    q: str,
    beverage_type: Optional[str] = None,
    limit: int = 10,
    event_id: Optional[str] = None
):
    """
    Search for bottles in the vault.

    This is a read-only endpoint that searches the user's local vault.
    No authentication required - the vault is already accessible to anyone
    using the web interface (it's their own data).

    Args:
        q: Search query string
        beverage_type: Optional filter (whiskey, wine, spirit)
        limit: Maximum results to return
        event_id: Optional event ID (restricts to event bottles only)
    """
    from ....db.engine import get_db
    from ....db.repositories.bottle_repo import SQLiteBottleRepository
    from ....db.repositories.tasting_repo import SQLiteTastingRepository
    from ...services.tasting_service import TastingService

    db = next(get_db())
    tasting_service = TastingService(SQLiteBottleRepository(db), SQLiteTastingRepository(db))
    results = tasting_service.search_bottles(
        query=q,
        beverage_type=beverage_type,
        limit=limit,
        event_id=event_id
    )

    return {
        "query": q,
        "results": [r.model_dump() for r in results]
    }


# Removed deprecated session-based endpoint /api/v1/bottles/{extraction_id}
# The new stateless bottle upload returns data directly as JSON
# Frontend stores in Alpine.js client-side state (no session lookup needed)


