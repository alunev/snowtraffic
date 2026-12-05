"""Tests that call the real Google Maps Routes API. Every call is billed.

They never run by default: pytest.ini deselects the `real_google` marker, so a key in
the environment or in a .env file is not enough. Run them only on purpose, with the key
in the environment (no .env file is read):

    GOOGLE_MAPS_API_KEY=... pytest -m real_google tests/test_real_google_maps_api.py

They print nothing and their failure messages carry only the HTTP status, never the
response headers or body.
"""
import os

import pytest
import requests

pytestmark = pytest.mark.real_google

API_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"


@pytest.fixture
def google_api_key():
    """The key from the environment only."""
    api_key = os.getenv("GOOGLE_MAPS_API_KEY", "")
    if not api_key or api_key == "your_google_maps_api_key_here":
        pytest.skip("GOOGLE_MAPS_API_KEY not set in the environment")
    return api_key


def compute_route(api_key, origin, destination, field_mask):
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": field_mask,
    }
    payload = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "travelMode": "DRIVE",
    }
    return requests.post(API_URL, json=payload, headers=headers, timeout=30)


def first_route(response):
    """The first route of a 200 answer; fails with the status alone otherwise."""
    if response.status_code != 200:
        pytest.fail(f"Routes API answered HTTP {response.status_code}")
    routes = response.json().get("routes") or []
    if not routes:
        pytest.fail("Routes API answered 200 with no routes")
    return routes[0]


class TestRealGoogleMapsAPI:
    def test_routes_api_basic_request(self, google_api_key):
        route = first_route(compute_route(google_api_key, "Seattle, WA", "Spokane, WA",
                                          "routes.duration,routes.distanceMeters"))
        assert "duration" in route or "distanceMeters" in route

    def test_routes_api_with_stevens_pass(self, google_api_key):
        route = first_route(compute_route(
            google_api_key, "Duvall, WA 98019", "Stevens Pass Ski Area, WA",
            "routes.duration,routes.distanceMeters,routes.staticDuration"))
        assert route.get("duration", "").endswith("s")
        assert route.get("staticDuration", "").endswith("s")
