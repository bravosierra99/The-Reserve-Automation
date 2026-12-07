"""
Temp (snapped) bottles at tasting events.

Covers:
- POST /api/v1/events/{id}/bottles/snap   (label photo -> SSE extraction, any participant)
- POST /api/v1/events/{id}/bottles/temp   (add the checked fields as a temp bottle)
- POST /api/v1/events/{id}/bottles/{bottle_id}/keep  (admin: move into the collection)
- DELETE /api/v1/events/{id}               (temp bottles + their scores go with it)
- Temp bottles hidden from the collection, search, autocomplete and duplicate checks
- Events may now be created with no bottles

Guest role is simulated via the dev-mode `dev_role_override` cookie.
"""

import json
import shutil
import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

GUEST = {"dev_role_override": "guest"}


def _event(test_client, bottles=(), *, is_blind=False, beverage_type="whiskey", name="Temp Test"):
    response = test_client.post(
        "/api/v1/events",
        json={
            "name": name,
            "beverage_type": beverage_type,
            "is_blind": is_blind,
            "host_name": "Test Host",
            "bottle_ids": [b["id"] for b in bottles],
            "blind_numbers": list(range(1, len(bottles) + 1)) if is_blind else None,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _snapped(producer="Wild Turkey", name="Rare Breed", **extra):
    """What the snap extraction hands back (BottleMetadata JSON), trimmed."""
    return {
        "producer": producer,
        "name": name,
        "type": "whiskey",
        "proof": 116.8,
        "source": "image:original.jpg",
        "confidence": 0.9,
        "inventory": 3,             # must be ignored: a temp bottle isn't stock
        "id": "999",                # must be ignored
        "label_image_url": "x.jpg",  # must be ignored
        **extra,
    }


def _add_temp(test_client, event_id, bottle, *, cookies=GUEST, **body):
    return test_client.post(
        f"/api/v1/events/{event_id}/bottles/temp",
        json={"bottle": bottle, **body},
        cookies=cookies,
    )


def _jpeg_bytes():
    buf = BytesIO()
    Image.new("RGB", (60, 120), color="brown").save(buf, format="JPEG")
    return buf.getvalue()


def _parse_sse(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def media_dir(tmp_path, monkeypatch):
    """Point label storage at a temp dir (both modules hold their own reference)."""
    from reserve_automation.web.routes import events
    from reserve_automation.web.routes.bottles import save

    monkeypatch.setattr(save, "MEDIA_DIR", tmp_path)
    monkeypatch.setattr(events, "MEDIA_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def snap_upload():
    """A fake snap upload dir holding a real label image; yields its upload_id."""
    upload_id = str(uuid.uuid4())
    labels = Path("/tmp/reserve_uploads") / upload_id / "labels"
    labels.mkdir(parents=True)
    (labels / "label.jpg").write_bytes(_jpeg_bytes())
    yield upload_id
    shutil.rmtree(labels.parent, ignore_errors=True)


class TestSnap:
    """The snap endpoint reuses the upload extraction stream, open to participants."""

    def _fake_extraction(self, seen):
        class _Service:
            def __init__(self, *a, **k):
                pass

            async def extract_bottle_from_image(self, image_path, beverage_type):
                seen["beverage_type"] = beverage_type
                return SimpleNamespace(purchase_source=None, inventory=0), {}

            def bottle_to_dict(self, bottle):
                return _snapped()

        return _Service

    def test_guest_can_snap(self, test_client):
        from reserve_automation.web.routes.bottles import extraction as ext

        event = _event(test_client)
        seen = {}
        with patch.object(ext, "ExtractionService", self._fake_extraction(seen)), \
             patch.object(ext, "_poll_for_model", AsyncMock(return_value=(True, ""))):
            response = test_client.post(
                f"/api/v1/events/{event['event_id']}/bottles/snap",
                files={"file": ("snap.jpg", _jpeg_bytes(), "image/jpeg")},
                cookies=GUEST,
            )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[-1]["status"] == "complete", events
        assert events[-1]["bottles"][0]["name"] == "Rare Breed"
        assert events[-1]["upload_id"]
        # The event's beverage type steers the extraction, not "auto".
        assert seen["beverage_type"] == "whiskey"

    def test_snap_rejected_on_closed_event(self, test_client):
        event = _event(test_client)
        test_client.put(f"/api/v1/events/{event['event_id']}/close")
        response = test_client.post(
            f"/api/v1/events/{event['event_id']}/bottles/snap",
            files={"file": ("snap.jpg", _jpeg_bytes(), "image/jpeg")},
            cookies=GUEST,
        )
        assert response.status_code == 400

    def test_snap_rejected_on_cocktail_event(self, test_client):
        created = test_client.post(
            "/api/v1/events/cocktail",
            json={"name": "Cocktails", "host_name": "Host", "event_mode": "flight"},
        ).json()
        response = test_client.post(
            f"/api/v1/events/{created['event_id']}/bottles/snap",
            files={"file": ("snap.jpg", _jpeg_bytes(), "image/jpeg")},
        )
        assert response.status_code == 400

    def test_snap_unknown_event(self, test_client):
        response = test_client.post(
            "/api/v1/events/nope/bottles/snap",
            files={"file": ("snap.jpg", _jpeg_bytes(), "image/jpeg")},
        )
        assert response.status_code == 404


class TestAddTempBottle:

    def test_guest_adds_temp_bottle(self, test_client, media_dir, snap_upload):
        event = _event(test_client)
        response = _add_temp(test_client, event["event_id"], _snapped(), upload_id=snap_upload)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "added"
        assert data["temporary"] is True
        assert data["reused"] is False
        bottle_id = data["bottle"]["bottle_id"]

        after = test_client.get(f"/api/v1/events/{event['event_id']}").json()
        [eb] = after["bottles"]
        assert eb["bottle_id"] == bottle_id
        assert eb["temporary"] is True
        assert "Rare Breed" in eb["bottle_name"]

        # Stored as a temp bottle: no stock, label copied, extraction id ignored.
        from reserve_automation.db.engine import get_db
        from reserve_automation.db.models.bottle import BottleModel
        db = next(get_db())
        row = db.get(BottleModel, int(bottle_id))
        assert row.temp_event_id == event["event_id"]
        assert row.inventory == 0
        assert row.type == "whiskey"
        assert row.label_image_path == f"bottles/{bottle_id}/label.jpg"
        assert (media_dir / "bottles" / bottle_id / "label.jpg").exists()

    def test_temp_bottle_hidden_from_collection_views(self, test_client, media_dir):
        event = _event(test_client)
        data = _add_temp(
            test_client, event["event_id"], _snapped("Hidden Distilling", "Ghost Batch",
                                                     barrel_type="Hidden Cask")
        ).json()
        bottle_id = data["bottle"]["bottle_id"]

        collection = test_client.get("/api/v1/bottles/collection").json()
        assert bottle_id not in {b["id"] for b in collection["bottles"]}

        search = test_client.get("/api/v1/bottles/search", params={"q": "Ghost"}).json()
        assert search["results"] == []

        autocomplete = test_client.get(
            "/api/v1/autocomplete/bottles/barrel_type", params={"q": "Hidden"}
        ).json()
        assert "Hidden Cask" not in autocomplete

        # The duplicate check is about the collection too.
        dup = test_client.post(
            "/api/v1/bottles/check-duplicates",
            json=_snapped("Hidden Distilling", "Ghost Batch"),
        )
        assert dup.status_code == 200, dup.text
        assert bottle_id not in {d["id"] for d in dup.json().get("duplicates", [])}

        # But it is still a real bottle: fetchable by id, searchable within its event.
        in_event = test_client.get(
            "/api/v1/bottles/search", params={"q": "Ghost", "event_id": event["event_id"]}
        ).json()
        assert [r["bottle_path"] for r in in_event["results"]] == [bottle_id]

    def test_lookalike_offers_collection_bottle(self, test_client, weller_bottle):
        event = _event(test_client)
        response = _add_temp(
            test_client, event["event_id"],
            _snapped("Buffalo Trace", "Weller Special Reserve Bourbon"),
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "duplicate_found"
        assert weller_bottle["id"] in {d["id"] for d in data["duplicates"]}
        # Nothing was added yet.
        assert test_client.get(f"/api/v1/events/{event['event_id']}").json()["bottles"] == []

        # "No, it's a different bottle" adds it anyway.
        again = _add_temp(
            test_client, event["event_id"],
            _snapped("Buffalo Trace", "Weller Special Reserve Bourbon"), add_as_new=True,
        )
        assert again.json()["status"] == "added"
        assert again.json()["temporary"] is True

    def test_exact_collection_match_is_reused(self, test_client, weller_bottle):
        event = _event(test_client)
        response = _add_temp(
            test_client, event["event_id"],
            _snapped("Buffalo Trace", "Weller Special Reserve"), add_as_new=True,
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["reused"] is True
        assert data["temporary"] is False
        assert data["bottle"]["bottle_id"] == weller_bottle["id"]

    def test_blind_event_numbers_and_hides_snapped_bottle(self, test_client, weller_bottle):
        event = _event(test_client, [weller_bottle], is_blind=True)
        response = _add_temp(test_client, event["event_id"], _snapped("Blind Co", "Secret Pour"))
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["bottle"]["blind_number"] == 2
        assert data["bottle"]["bottle_name"] == "Bottle #2"
        assert "Secret Pour" not in response.text

        guest_view = test_client.get(f"/api/v1/events/{event['event_id']}", cookies=GUEST).json()
        assert "Secret Pour" not in json.dumps(guest_view)

    def test_bad_fields_rejected(self, test_client):
        event = _event(test_client)
        response = _add_temp(test_client, event["event_id"], _snapped(name=""))
        assert response.status_code == 400
        assert "name" in response.json()["detail"]

    def test_malformed_upload_id_is_ignored(self, test_client, media_dir):
        event = _event(test_client)
        response = _add_temp(
            test_client, event["event_id"], _snapped("Path Co", "Traversal"),
            upload_id="../../etc",
        )
        assert response.status_code == 200, response.text
        bottle_id = response.json()["bottle"]["bottle_id"]
        assert not (media_dir / "bottles" / bottle_id).exists()

    def test_closed_event_rejects_temp_bottle(self, test_client):
        event = _event(test_client)
        test_client.put(f"/api/v1/events/{event['event_id']}/close")
        response = _add_temp(test_client, event["event_id"], _snapped("Late Co", "Too Late"))
        assert response.status_code == 400

    def test_same_snap_twice_is_409(self, test_client):
        event = _event(test_client)
        first = _add_temp(test_client, event["event_id"], _snapped("Twice Co", "Double Snap"))
        assert first.status_code == 200
        second = _add_temp(test_client, event["event_id"], _snapped("Twice Co", "Double Snap"))
        assert second.status_code == 409


class TestKeepAndDelete:

    def _join_and_taste(self, test_client, event_id, bottle_id):
        join = test_client.post(
            f"/api/v1/events/{event_id}/join", json={"participant_name": "Taster"}, cookies=GUEST
        )
        response = test_client.post(
            "/api/v1/manual-tasting/save",
            json={
                "mode": "event",
                "beverage_type": "whiskey",
                "taster_name": "Taster",
                "tasting_date": "2026-12-07",
                "selected_bottle_id": bottle_id,
                "event_id": event_id,
                "participant_id": join.json()["participant_id"],
                "tasting_data": {"whiskey_nose": 2, "whiskey_palate": 2,
                                 "whiskey_finish": 2, "whiskey_overall": 1},
            },
            cookies=GUEST,
        )
        assert response.status_code == 200, response.text

    def _row(self, bottle_id):
        from reserve_automation.db.engine import get_db
        from reserve_automation.db.models.bottle import BottleModel
        db = next(get_db())
        return db.get(BottleModel, int(bottle_id))

    def test_delete_event_removes_temp_bottle_scores_and_label(
        self, test_client, weller_bottle, media_dir, snap_upload
    ):
        event = _event(test_client, [weller_bottle])
        temp_id = _add_temp(
            test_client, event["event_id"], _snapped("Gone Co", "Deleted Dram"),
            upload_id=snap_upload,
        ).json()["bottle"]["bottle_id"]
        self._join_and_taste(test_client, event["event_id"], temp_id)
        assert (media_dir / "bottles" / temp_id / "label.jpg").exists()

        response = test_client.delete(f"/api/v1/events/{event['event_id']}")
        assert response.status_code == 200, response.text
        assert response.json()["temp_bottles_deleted"] == 1

        assert self._row(temp_id) is None
        assert not (media_dir / "bottles" / temp_id).exists()
        from reserve_automation.db.engine import get_db
        from reserve_automation.db.models.event import EventTastingModel
        db = next(get_db())
        assert db.query(EventTastingModel).filter_by(bottle_id=int(temp_id)).count() == 0
        # The collection bottle in the same event is untouched.
        assert self._row(weller_bottle["id"]) is not None

    def test_kept_bottle_survives_event_delete(self, test_client):
        event = _event(test_client)
        temp_id = _add_temp(
            test_client, event["event_id"], _snapped("Keeper Co", "Worth Buying")
        ).json()["bottle"]["bottle_id"]

        guest_try = test_client.post(
            f"/api/v1/events/{event['event_id']}/bottles/{temp_id}/keep", cookies=GUEST
        )
        assert guest_try.status_code == 403

        kept = test_client.post(f"/api/v1/events/{event['event_id']}/bottles/{temp_id}/keep")
        assert kept.status_code == 200, kept.text
        assert kept.json()["status"] == "kept"

        collection = test_client.get("/api/v1/bottles/collection").json()
        assert temp_id in {b["id"] for b in collection["bottles"]}
        assert test_client.get(f"/api/v1/events/{event['event_id']}").json()["bottles"][0]["temporary"] is False

        test_client.delete(f"/api/v1/events/{event['event_id']}")
        assert self._row(temp_id) is not None

    def test_keep_checks_event(self, test_client, weller_bottle):
        event = _event(test_client)
        other = _event(test_client, name="Other")
        temp_id = _add_temp(
            test_client, event["event_id"], _snapped("Owner Co", "Owned Dram")
        ).json()["bottle"]["bottle_id"]

        wrong = test_client.post(f"/api/v1/events/{other['event_id']}/bottles/{temp_id}/keep")
        assert wrong.status_code == 400
        missing = test_client.post(f"/api/v1/events/{event['event_id']}/bottles/999999/keep")
        assert missing.status_code == 404
        already = test_client.post(
            f"/api/v1/events/{event['event_id']}/bottles/{weller_bottle['id']}/keep"
        )
        assert already.json()["message"] == "Already in the collection"

    def test_temp_bottle_shared_by_two_events_survives_first_delete(self, test_client):
        first = _event(test_client, name="First")
        second = _event(test_client, name="Second")
        temp_id = _add_temp(
            test_client, first["event_id"], _snapped("Shared Co", "Two Nights")
        ).json()["bottle"]["bottle_id"]
        # Snapped again at the second tasting: same identity, reused.
        reused = _add_temp(test_client, second["event_id"], _snapped("Shared Co", "Two Nights"))
        assert reused.json()["reused"] is True
        assert reused.json()["temporary"] is True
        self._join_and_taste(test_client, second["event_id"], temp_id)

        test_client.delete(f"/api/v1/events/{first['event_id']}")
        row = self._row(temp_id)
        assert row is not None
        assert row.temp_event_id == second["event_id"]

        test_client.delete(f"/api/v1/events/{second['event_id']}")
        assert self._row(temp_id) is None

    def test_collection_save_adopts_temp_bottle(self, test_client):
        """Uploading a bottle you've since bought, when it was snapped at a
        tasting: the temp row is adopted instead of a unique-constraint 500."""
        event = _event(test_client)
        temp_id = _add_temp(
            test_client, event["event_id"], _snapped("Bought Co", "Later Purchase")
        ).json()["bottle"]["bottle_id"]

        response = test_client.post(
            "/api/v1/bottles/save",
            json={"bottle": {**_snapped("Bought Co", "Later Purchase"), "inventory": 1}},
        )
        assert response.status_code == 200, response.text
        assert response.json()["id"] == temp_id
        row = self._row(temp_id)
        assert row.temp_event_id is None
        assert row.inventory == 1


class TestEmptyEvents:

    def test_event_can_start_with_no_bottles(self, test_client):
        event = _event(test_client)
        assert event["bottles"] == []

    def test_blind_event_can_start_with_no_bottles(self, test_client, weller_bottle):
        event = _event(test_client, is_blind=True)
        assert event["bottles"] == []
        added = test_client.post(
            f"/api/v1/events/{event['event_id']}/bottles", json={"bottle_id": weller_bottle["id"]}
        )
        assert added.json()["bottle"]["blind_number"] == 1
