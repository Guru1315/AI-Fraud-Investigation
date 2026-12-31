"""Tests for the app's own logic. They need no API keys and never use the network."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from agno.agent import Agent
from streamlit.testing.v1 import AppTest

import fraud_investigation_agent as app

APP_FILE = Path(__file__).resolve().parent.parent / "fraud_investigation_agent.py"
PIN = "12345678901234"


class FakeResponse:
    """The parts of a requests response that the app reads."""

    def __init__(self, data=None, text="", status_code=200):
        self._data = data
        self.text = text
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Stop any test that would open a real website."""

    def blocked(self, method, url, *args, **kwargs):
        raise AssertionError(f"a test tried to open {url}")

    monkeypatch.setattr(requests.Session, "request", blocked)


# ── Capacity formula ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("sqft, children", [
    (900, 16),    # the example in the README
    (1200, 22),   # 780 usable sq ft is 22.3 children, rounded down
    (50, 0),      # too small for even one child
])
def test_capacity_is_usable_space_divided_by_35_rounded_down(sqft, children):
    result = json.loads(app.calculate_max_capacity(sqft))

    assert result["status"] == "ok"
    assert result["max_legal_capacity"] == children
    assert result["sqft_per_child_required"] == 35


@pytest.mark.parametrize("sqft, state", [(0, "IL"), (-10, "IL"), (1200, "TX")])
def test_capacity_refuses_a_bad_size_or_an_unsupported_state(sqft, state):
    assert json.loads(app.calculate_max_capacity(sqft, state))["status"] == "error"


# ── Address parsing ───────────────────────────────────────────────────────────

def test_address_is_split_into_the_parts_the_county_search_uses():
    assert app._parse_address("3456 W Example Street, Chicago, IL 60623") == {
        "house": "3456", "direction": "W", "street": "EXAMPLE", "suffix": "ST",
    }


def test_empty_address_gives_no_parts():
    assert app._parse_address("") == {}


# ── Provider search ───────────────────────────────────────────────────────────

def provider_row(license_number, zip_code, capacity="50"):
    row = [""] * 17
    row[0], row[1], row[2], row[3] = license_number, "Example Day Care", "1 W Example St", "Chicago"
    row[5], row[7], row[14], row[16] = zip_code, "Day Care Center", capacity, "Active"
    return row


def fake_dcfs_site(monkeypatch, rows):
    """Serve a search form, then the given rows, and return what the app posted."""
    form = (
        '<input name="__VIEWSTATE" value="token">'
        '<input name="ctl00$ContentPlaceHolderContent$ASPxSearch" value="">'
    )
    answer = io.StringIO()
    csv.writer(answer).writerows(rows)
    posted = {}

    def post(self, url, data=None, **kwargs):
        posted.update(data)
        return FakeResponse(text=answer.getvalue())

    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kwargs: FakeResponse(text=form))
    monkeypatch.setattr(requests.Session, "post", post)
    return posted


def test_search_keeps_only_providers_in_the_chosen_zip(monkeypatch):
    posted = fake_dcfs_site(monkeypatch, [
        ["License", "Name"],                        # heading row, too short
        provider_row("111111", "60623-1234", "75"),
        provider_row("222222", "60629"),            # another ZIP code
        provider_row("not-an-id", "60623"),         # not a license number
        provider_row("333333", "60623", ""),        # no capacity on record
    ])

    result = json.loads(app.search_childcare_providers("60623"))

    assert result["status"] == "ok"
    assert [(p["license_number"], p["zip"], p["capacity"]) for p in result["providers"]] == [
        ("111111", "60623", 75), ("333333", "60623", 0),
    ]
    assert posted["__VIEWSTATE"] == "token"
    assert posted["ctl00$ContentPlaceHolderContent$ASPxSearch"] == "Search"


def test_search_returns_at_most_100_providers(monkeypatch):
    fake_dcfs_site(monkeypatch, [provider_row(str(100000 + n), "60623") for n in range(101)])

    result = json.loads(app.search_childcare_providers("60623"))

    assert (result["total_found"], result["providers_returned"]) == (101, 100)
    assert result["note"] == "Showing 100 of 101 providers."


@pytest.mark.parametrize("zip_code, state", [("6062", "IL"), ("abcde", "IL"), ("60623", "MN")])
def test_search_refuses_a_bad_zip_or_state_before_going_online(zip_code, state):
    result = json.loads(app.search_childcare_providers(zip_code, state))

    assert result["status"] == "error"
    assert "tried to open" not in result["error"]


# ── Property records ──────────────────────────────────────────────────────────

def fake_county_data(monkeypatch, answers):
    """Answer each county dataset from a dict and return the list of requests made."""
    calls = []

    def get(url, params=None, **kwargs):
        calls.append((url, params))
        return FakeResponse(answers.get(url, []))

    monkeypatch.setattr(requests, "get", get)
    return calls


def test_property_data_comes_from_the_residential_record(monkeypatch):
    fake_county_data(monkeypatch, {
        app._COOK_ADDR_URL: [{"pin": PIN}],
        app._COOK_RES_URL: [{"char_bldg_sf": "1200.0", "char_land_sf": "3125", "char_yrblt": "1910", "class": "203"}],
    })

    result = json.loads(app.get_property_data("3456 W Example Street, Chicago, IL"))

    assert result["status"] == "ok"
    assert (result["building_sqft"], result["lot_size"], result["year_built"]) == (1200.0, "3125", 1910)


def test_property_data_falls_back_to_the_commercial_record(monkeypatch):
    calls = fake_county_data(monkeypatch, {
        app._COOK_ADDR_URL: [{"pin": PIN}],
        app._COOK_COMMERCIAL_URL: [{"bldgsf": "8000", "landsf": "9000", "yearbuilt": "1975"}],
    })

    result = json.loads(app.get_property_data("3456 W Example Street"))

    assert result["building_sqft"] == 8000.0
    assert dict(calls)[app._COOK_COMMERCIAL_URL]["keypin"] == "12-34-567-890-1234"


def test_unknown_address_is_reported_as_not_found(monkeypatch):
    fake_county_data(monkeypatch, {})

    assert json.loads(app.get_property_data("3456 W Example Street"))["status"] == "not_found"


def test_quotes_in_an_address_are_escaped_in_the_county_query(monkeypatch):
    calls = fake_county_data(monkeypatch, {})

    app.get_property_data("12 O'Example Street")

    assert calls[0][1]["$where"] == "prop_address_full='12 O''EXAMPLE ST'"


# ── Google and business registration lookups ──────────────────────────────────

@pytest.mark.parametrize("tool", [app.geocode_address, app.get_street_view, app.get_places_info])
def test_google_tools_say_so_when_there_is_no_key(monkeypatch, tool):
    monkeypatch.setattr(app, "_google_key", lambda: "")

    assert json.loads(tool("3456 W Example Street"))["status"] == "no_key"


def test_places_rejects_a_listing_at_another_street_number(monkeypatch):
    monkeypatch.setattr(app, "_google_key", lambda: "example-key")

    def get(url, params=None, **kwargs):
        if url.endswith("/findplacefromtext/json"):
            return FakeResponse({"candidates": [{"place_id": "example"}]})
        return FakeResponse({"result": {"name": "Example Day Care", "formatted_address": "99 W Example St"}})

    monkeypatch.setattr(requests, "get", get)

    result = json.loads(app.get_places_info("3456 W Example Street", "Example Day Care"))

    assert result["status"] == "address_mismatch"


def test_blocked_registration_lookup_suggests_a_manual_one(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda url, **kwargs: FakeResponse(status_code=403))

    result = json.loads(app.check_business_registration("Example Day Care"))

    assert result["status"] == "blocked"
    assert "manual lookup" in result["note"]


# ── The page itself ───────────────────────────────────────────────────────────

def test_page_opens_and_start_waits_for_a_key():
    page = AppTest.from_file(str(APP_FILE), default_timeout=60).run()

    assert not page.exception
    assert page.selectbox[1].value == "60623"
    assert page.button[0].disabled


def test_start_builds_the_agent_and_shows_its_text(monkeypatch):
    seen = {}

    def fake_run(self, query, **kwargs):
        seen.update(query=query, model=self.model.id, tools=[tool.__name__ for tool in self.tools])
        yield SimpleNamespace(content="First part, ")
        yield SimpleNamespace(content=None)
        yield SimpleNamespace(content="second part.")

    monkeypatch.setattr(Agent, "run", fake_run)
    page = AppTest.from_file(str(APP_FILE), default_timeout=60).run()
    page.text_input[0].input("example-key").run()
    page.button[0].click().run()

    assert not page.exception
    assert not page.error
    assert "First part, second part." in [block.value for block in page.markdown]
    assert "60623" in seen["query"]
    assert seen["model"] == "anthropic/claude-sonnet-4.6"
    assert len(seen["tools"]) == 7
