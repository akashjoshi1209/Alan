"""Mocked tests for Phase 3C / 3C.1 observation-only phone UI grounding.

The transport and vision model are faked. These tests verify Alan-side
contracts only: they never touch a device, a camera, or a model endpoint.
A mocked vision reply proves strict parsing, never real model capability.
"""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from alan.tools import phone_grounding as grounding
from alan.tools.phone_grounding import (
    AMBIGUOUS, BLOCKED, INVALID, VALIDATED,
    GroundedResult, GroundingFreshness, GroundingRejected,
    GroundingResolver, ObservationBundle, VisionGroundingAdapter,
    _parse_aware, _validate_bounds,
)
from alan.tools.phone_transport import (
    PhoneCommandError, PhoneTransport, _parse_ui_hierarchy,
)

PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\x0dIHDR"
    b"\x00\x00\x02\xd0"      # 720
    b"\x00\x00\x05\x00"      # 1280
    b"\x08\x06\x00\x00\x00"
    b"\x00\x00\x00\x00"
)
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20  # minimal distinguishable JPEG bytes

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)
UNVERIFIED = "unverified_by_command"


def stamp(at: datetime = NOW) -> str:
    return at.isoformat()


def element(
    eid: str,
    text: str = "",
    *,
    description: str = "",
    resource_id: str = "",
    class_name: str = "android.widget.Button",
    bounds=(10, 20, 110, 60),
    clickable: bool = True,
    enabled: bool = True,
    focused: bool = False,
    scrollable: bool = False,
    password: bool = False,
) -> dict:
    return {
        "element_id": eid,
        "text": text,
        "content_description": description,
        "resource_id": resource_id,
        "class_name": class_name,
        "bounds": (
            None if bounds is None else {
                "left": bounds[0], "top": bounds[1],
                "right": bounds[2], "bottom": bounds[3],
            }
        ),
        "clickable": clickable,
        "enabled": enabled,
        "focused": focused,
        "scrollable": scrollable,
        "password": password,
    }


def hierarchy(
    elements,
    *,
    cid="obs_1",
    display=5,
    at=NOW,
    association=UNVERIFIED,
    associated_display=None,
):
    result = {
        "kind": "accessibility_tree",
        "display_id": display,
        "display_association": association,
        "elements": elements,
        "count": len(elements),
        "captured_at": stamp(at),
        "correlation_id": cid,
    }
    if associated_display is not None:
        result["associated_display_id"] = associated_display
    return result


def bundle(
    *elements,
    cid="obs_1",
    display=5,
    at=NOW,
    width=720,
    height=1280,
    png=PNG,
    association=UNVERIFIED,
    associated_display=None,
):
    return ObservationBundle(
        correlation_id=cid,
        display_id=display,
        captured_at=stamp(at),
        width=width,
        height=height,
        hierarchy=hierarchy(
            list(elements), cid=cid, display=display, at=at,
            association=association, associated_display=associated_display,
        ),
        screenshot_png=png,
    )


def verified_bundle(*elements, **kwargs):
    """Contract-only verified association; no production collector emits it."""
    kwargs.setdefault("association", "verified")
    kwargs.setdefault("associated_display", kwargs.get("display", 5))
    return bundle(*elements, **kwargs)


class FakeEngine:
    """Stands in for VisionEngine.analyze_frame with a fixed, untrusted reply."""

    def __init__(self, description: str):
        self.description = description
        self.calls = []

    def analyze_frame(self, frame, prompt, *, mode="on_demand"):
        self.calls.append((frame, prompt, mode))
        return SimpleNamespace(description=self.description)


def vision_json(candidates: list[dict]) -> str:
    return json.dumps({"candidates": candidates})


class StructuralExtractionTests(unittest.TestCase):
    XML = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hierarchy rot="0" selection="false">'
        '<node index="0" text="OK" resource-id="com.app:id/ok" '
        'class="android.widget.Button" package="com.app" '
        'content-desc="Confirm" checkable="false" checked="false" '
        'clickable="true" enabled="true" focusable="true" focused="false" '
        'scrollable="false" password="false" bounds="[10,20][110,60]" />'
        '</hierarchy>'
    )

    def test_parses_fields_and_bounds(self):
        items = _parse_ui_hierarchy(self.XML.encode("utf-8") + b"\nUI dumped\n")
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["element_id"], "el_000")
        self.assertEqual(item["text"], "OK")
        self.assertEqual(item["content_description"], "Confirm")
        self.assertEqual(item["resource_id"], "com.app:id/ok")
        self.assertEqual(item["class_name"], "android.widget.Button")
        self.assertEqual(
            item["bounds"], {"left": 10, "top": 20, "right": 110, "bottom": 60}
        )
        self.assertTrue(item["clickable"])
        self.assertTrue(item["enabled"])
        self.assertFalse(item["password"])

    def test_password_text_is_blanked(self):
        xml = self.XML.replace('password="false"', 'password="true"')
        item = _parse_ui_hierarchy(xml.encode("utf-8"))[0]
        self.assertEqual(item["text"], "")
        self.assertEqual(item["content_description"], "")
        self.assertTrue(item["password"])

    def test_malformed_hierarchy_fails_closed(self):
        with self.assertRaises(PhoneCommandError) as ctx:
            _parse_ui_hierarchy(b"not xml")
        self.assertEqual(ctx.exception.category, "ui_hierarchy_invalid")

    def test_empty_hierarchy_rejected(self):
        with self.assertRaises(PhoneCommandError) as ctx:
            _parse_ui_hierarchy(b'<hierarchy></hierarchy>')
        self.assertEqual(ctx.exception.category, "ui_hierarchy_invalid")

    def test_oversize_hierarchy_rejected(self):
        with self.assertRaises(PhoneCommandError) as ctx:
            _parse_ui_hierarchy(b"x" * 2_000_001)
        self.assertEqual(ctx.exception.category, "ui_hierarchy_too_large")

    def test_ui_hierarchy_uses_fixed_command_and_preserves_correlation(self):
        transport = PhoneTransport(adb_path="unused-adb.exe")
        sent = []

        def fake_text(*args, **kwargs):
            sent.append(args)
            return "UI hierchary dumped to: /sdcard/alan_grounding_ui.xml"

        def fake_bytes(*args, **kwargs):
            sent.append(args)
            return self.XML.encode("utf-8")

        with patch.object(transport, "require_display", return_value=5), \
                patch.object(transport, "_adb_text", side_effect=fake_text), \
                patch.object(transport, "_adb_bytes", side_effect=fake_bytes):
            result = transport.ui_hierarchy("obs_fixed")
        self.assertEqual(result["correlation_id"], "obs_fixed")
        self.assertEqual(result["display_id"], 5)
        self.assertEqual(result["display_association"], UNVERIFIED)
        self.assertEqual(result["count"], 1)
        dump = next(call for call in sent if "uiautomator" in call)
        self.assertEqual(dump, ("shell", "uiautomator", "dump", "/sdcard/alan_grounding_ui.xml"))
        self.assertTrue(any("rm" in call for call in sent))


class FreshnessAndCoordinateTests(unittest.TestCase):
    def test_parse_aware_rejects_naive(self):
        self.assertIsNone(_parse_aware("2026-11-22T12:00:00"))
        self.assertIsNotNone(_parse_aware("2026-11-22T12:00:00+00:00"))

    def test_freshness_policy_default_and_bounds(self):
        self.assertEqual(GroundingFreshness().max_age_seconds, 5.0)
        self.assertEqual(GroundingFreshness(max_age_seconds=99).max_age_seconds, 10.0)
        self.assertEqual(GroundingFreshness(max_age_seconds=0).max_age_seconds, 1.0)
        self.assertEqual(GroundingFreshness(max_age_seconds="bad").max_age_seconds, 5.0)

    def test_bounds_validation(self):
        self.assertEqual(_validate_bounds((10, 20, 110, 60), 720, 1280), (60, 40))
        for bad in ((-1, 0, 10, 10), (0, -1, 10, 10), (0, 0, 0, 10),
                    (0, 0, 10, 0), (10, 20, 10, 60), (10, 20, 110, 20)):
            with self.assertRaises(GroundingRejected) as ctx:
                _validate_bounds(bad, 720, 1280)
            self.assertEqual(ctx.exception.category, "invalid_bounds")
        with self.assertRaises(GroundingRejected) as ctx:
            _validate_bounds((0, 0, 721, 10), 720, 1280)
        self.assertEqual(ctx.exception.category, "out_of_bounds")
        with self.assertRaises(GroundingRejected):
            _validate_bounds(None, 720, 1280)

    def _resolver(self):
        return GroundingResolver(clock=lambda: NOW)

    def test_stale_observation_is_blocked(self):
        old = NOW - timedelta(seconds=30)
        result = self._resolver().resolve("OK", bundle(element("el_000", "OK"), at=old))
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "stale_observation")

    def test_stale_screenshot_is_blocked_even_with_fresh_hierarchy(self):
        fresh = verified_bundle(element("el_000", "OK"))
        old_shot = replace(fresh, captured_at=stamp(NOW - timedelta(seconds=30)))
        result = self._resolver().resolve("OK", old_shot)
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "stale_observation")
        self.assertIsNone(result.bounds)

    def test_mismatched_correlation_is_blocked(self):
        b = bundle(element("el_000", "OK"))
        b.hierarchy["correlation_id"] = "obs_other"
        result = self._resolver().resolve("OK", b)
        self.assertEqual(result.rejection_category, "missing_correlation_id")

    def test_display_mismatch_is_blocked(self):
        b = bundle(element("el_000", "OK"), display=5)
        b.hierarchy["display_id"] = 9
        result = self._resolver().resolve("OK", b)
        self.assertEqual(result.rejection_category, "display_mismatch")

    def test_missing_dimensions_is_blocked(self):
        result = self._resolver().resolve("OK", bundle(element("el_000", "OK"), width=0))
        self.assertEqual(result.rejection_category, "missing_dimensions")

    def test_cycle_reuse_is_blocked(self):
        resolver = self._resolver()
        b = verified_bundle(element("el_000", "OK"))
        self.assertEqual(resolver.resolve("OK", b).status, VALIDATED)
        self.assertEqual(
            resolver.resolve("OK", b).rejection_category, "cycle_reuse"
        )


class DisplayAssociationTests(unittest.TestCase):
    """3C.1: only a verified association may produce actionable geometry."""

    def resolver(self, vision=None):
        return GroundingResolver(clock=lambda: NOW, vision=vision)

    def test_verified_association_single_match_is_validated_with_geometry(self):
        result = self.resolver().resolve(
            "OK", verified_bundle(
                element("el_000", "OK", resource_id="com.app:id/ok")
            )
        )
        self.assertEqual(result.status, VALIDATED)
        self.assertEqual(result.bounds, (10, 20, 110, 60))
        self.assertEqual(result.center, (60, 40))
        self.assertEqual(result.candidates[0].source, "structural")
        self.assertEqual(result.candidates[0].resource_id, "com.app:id/ok")
        self.assertIn("verified", result.evidence[0])

    def test_unverified_association_is_blocked_with_diagnostic_candidates(self):
        result = self.resolver().resolve(
            "OK", bundle(element("el_000", "OK", resource_id="com.app:id/ok"))
        )
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "unverified_display_association")
        self.assertIsNone(result.bounds)
        self.assertIsNone(result.center)
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.candidates[0].source, "structural_unverified")
        self.assertEqual(result.candidates[0].text, "")
        self.assertEqual(result.candidates[0].content_description, "")
        self.assertNotIn("bounds", result.to_dict())
        self.assertNotIn("center", result.to_dict())

    def test_missing_association_metadata_is_blocked(self):
        b = verified_bundle(element("el_000", "OK"))
        b.hierarchy.pop("display_association")
        result = self.resolver().resolve("OK", b)
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "unverified_display_association")

    def test_association_without_display_id_is_blocked(self):
        b = verified_bundle(element("el_000", "OK"))
        b.hierarchy["display_association"] = "verified"
        b.hierarchy.pop("associated_display_id", None)
        result = self.resolver().resolve("OK", b)
        self.assertEqual(result.rejection_category, "unverified_display_association")

    def test_non_positive_associated_display_is_blocked(self):
        b = verified_bundle(element("el_000", "OK"), associated_display=0)
        result = self.resolver().resolve("OK", b)
        self.assertEqual(result.rejection_category, "unverified_display_association")

    def test_associated_display_conflict_is_blocked(self):
        b = verified_bundle(element("el_000", "OK"), display=5, associated_display=9)
        result = self.resolver().resolve("OK", b)
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "conflicting_evidence")
        self.assertIn("conflict", result.evidence[0])
        self.assertIsNone(result.bounds)

    def test_unverified_association_never_calls_vision(self):
        engine = FakeEngine(vision_json([
            {"text": "OK", "bounds": [10, 20, 110, 60], "confidence": 0.9}
        ]))
        adapter = VisionGroundingAdapter(
            engine, converter=lambda _: JPEG, min_confidence=0.5
        )
        result = self.resolver(vision=adapter).resolve(
            "OK", bundle(element("el_000", "OK"), element("el_001", "OK"))
        )
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "unverified_display_association")
        self.assertEqual(engine.calls, [])
        self.assertIsNone(result.bounds)

    def test_verified_multiple_matches_are_ambiguous_without_vision(self):
        engine = FakeEngine(vision_json([
            {"text": "OK", "bounds": [200, 20, 300, 60], "confidence": 0.9}
        ]))
        adapter = VisionGroundingAdapter(
            engine, converter=lambda _: JPEG, min_confidence=0.5
        )
        result = self.resolver(vision=adapter).resolve(
            "OK", verified_bundle(
                element("el_000", "OK", bounds=(10, 20, 110, 60)),
                element("el_001", "OK", bounds=(200, 20, 300, 60)),
            )
        )
        self.assertEqual(result.status, AMBIGUOUS)
        self.assertEqual(result.rejection_category, "ambiguous_match")
        self.assertEqual(len(result.candidates), 2)
        self.assertIsNone(result.bounds)
        self.assertIsNone(result.center)
        self.assertIn("vision_unverified", result.evidence)
        self.assertEqual(engine.calls, [])

    def test_no_action_surface_is_exposed(self):
        action_names = {"tap", "swipe", "click", "execute", "input", "key"}
        self.assertFalse(action_names.intersection(vars(grounding)))


class ScreenshotOnlyTests(unittest.TestCase):
    """Screenshot-only grounding stays blocked until vision support is proven."""

    def test_vision_only_is_blocked_without_calling_the_model(self):
        engine = FakeEngine(vision_json([
            {"text": "Allow", "bounds": [100, 200, 200, 240], "confidence": 0.9}
        ]))
        adapter = VisionGroundingAdapter(
            engine, converter=lambda _: JPEG, min_confidence=0.5
        )
        result = GroundingResolver(clock=lambda: NOW, vision=adapter).resolve(
            "Allow", verified_bundle()
        )
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "vision_capability_unverified")
        self.assertEqual(engine.calls, [])
        self.assertIsNone(result.bounds)
        self.assertNotIn("bounds", result.to_dict())

    def test_vision_only_without_adapter_is_no_match(self):
        result = GroundingResolver(clock=lambda: NOW).resolve(
            "Allow", verified_bundle()
        )
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "no_match")


class VisionChannelTests(unittest.TestCase):
    """Strict adapter parsing only; a mocked reply is not capability evidence."""

    def adapter(self, description):
        engine = FakeEngine(description)
        return VisionGroundingAdapter(
            engine, converter=lambda _: JPEG, min_confidence=0.5
        ), engine

    def test_valid_json_yields_geometry_candidate(self):
        reply = vision_json([
            {"text": "Allow", "bounds": [100, 200, 200, 240], "confidence": 0.9}
        ])
        adapter, engine = self.adapter(reply)
        candidates = adapter.locate(bundle(), "Allow")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].bounds, (100, 200, 200, 240))
        self.assertEqual(engine.calls[0][2], "phone_grounding")
        frame = engine.calls[0][0]
        self.assertEqual(frame.jpeg, JPEG)
        self.assertEqual(frame.size, (720, 1280))
        self.assertEqual(frame.captured_at, stamp(NOW))

    def test_invalid_json_is_rejected(self):
        adapter, _ = self.adapter("I think the button is near the middle")
        with self.assertRaises(GroundingRejected) as ctx:
            adapter.locate(bundle(), "Allow")
        self.assertEqual(ctx.exception.category, "invalid_vision_response")

    def test_out_of_bounds_vision_candidate_rejected(self):
        adapter, _ = self.adapter(vision_json([
            {"text": "Allow", "bounds": [10, 10, 9999, 40], "confidence": 0.9}
        ]))
        with self.assertRaises(GroundingRejected) as ctx:
            adapter.locate(bundle(), "Allow")
        self.assertEqual(ctx.exception.category, "out_of_bounds")

    def test_low_confidence_candidate_not_returned(self):
        adapter, _ = self.adapter(vision_json([
            {"text": "Allow", "bounds": [10, 10, 20, 20], "confidence": 0.1}
        ]))
        self.assertEqual(adapter.locate(bundle(), "Allow"), ())

    def test_fabricated_resource_id_is_ignored(self):
        adapter, _ = self.adapter(vision_json([
            {
                "text": "Allow", "bounds": [10, 10, 20, 20], "confidence": 0.9,
                "resource_id": "com.fake:id/button", "class_name": "Fake",
            }
        ]))
        candidate = adapter.locate(bundle(), "Allow")[0]
        self.assertEqual(candidate.text, "Allow")
        self.assertFalse(hasattr(candidate, "resource_id"))
        self.assertFalse(hasattr(candidate, "class_name"))

    def test_non_png_input_rejected(self):
        adapter, engine = self.adapter(vision_json([]))
        with self.assertRaises(GroundingRejected) as ctx:
            adapter.locate(bundle(png=b"not a png"), "Allow")
        self.assertEqual(ctx.exception.category, "invalid_vision_response")
        self.assertEqual(engine.calls, [])

    def test_too_many_candidates_rejected(self):
        adapter, _ = self.adapter(vision_json([
            {"text": "x", "bounds": [0, 0, 1, 1], "confidence": 0.9}
            for _ in range(11)
        ]))
        with self.assertRaises(GroundingRejected) as ctx:
            adapter.locate(bundle(), "x")
        self.assertEqual(ctx.exception.category, "invalid_vision_response")


class SafetyAndContractTests(unittest.TestCase):
    def test_sensitive_screen_is_blocked(self):
        result = GroundingResolver(clock=lambda: NOW).resolve(
            "Pay", verified_bundle(element("el_000", "Pay now"))
        )
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "sensitive_screen")

    def test_invalid_target_has_no_geometry(self):
        result = GroundingResolver(clock=lambda: NOW).resolve(
            "", verified_bundle(element("el_000", "OK"))
        )
        self.assertEqual(result.status, INVALID)
        self.assertEqual(result.rejection_category, "invalid_target")
        self.assertIsNone(result.bounds)

    def test_non_clickable_element_is_not_a_candidate(self):
        result = GroundingResolver(clock=lambda: NOW).resolve(
            "OK", verified_bundle(element("el_000", "OK", clickable=False))
        )
        self.assertEqual(result.status, BLOCKED)
        self.assertEqual(result.rejection_category, "no_match")

    def test_non_validated_results_never_expose_geometry(self):
        resolver = GroundingResolver(clock=lambda: NOW)
        results = (
            resolver.resolve("X", verified_bundle()),
            resolver.resolve("OK", verified_bundle(element("a", "OK"), element("b", "OK"))),
            resolver.resolve("OK", bundle(element("a", "OK"))),
        )
        for result in results:
            with self.assertRaises(ValueError):
                GroundedResult(
                    status=result.status,
                    correlation_id=result.correlation_id,
                    display_id=result.display_id,
                    captured_at=result.captured_at,
                    bounds=(1, 2, 3, 4),
                    center=(2, 3),
                    rejection_category=result.rejection_category,
                )
            self.assertNotIn("bounds", result.to_dict())
            self.assertNotIn("center", result.to_dict())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
