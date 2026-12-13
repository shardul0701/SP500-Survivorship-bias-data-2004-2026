"""PR Newswire as a second official channel for S&P DJI's releases.

press.spglobal.com refuses GitHub-hosted runners (HTTP 403 since 2026-12), so the
weekday refresh could not see a single announcement and went red at the 5-day
freshness gate. S&P DJI distributes the same releases on its PR Newswire channel,
which serves the runners (probe run 49130064487, 2026-12-13). Fixtures are that
channel's listing and its copy of the 2026-12-04 Cheniere/Roivant release, saved
2026-12-13 with scripts and styles stripped.
"""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import refresh_lib as R

FIX = ROOT / "tests" / "fixtures"
LISTING_URL = "https://www.prnewswire.com/news/s%26p-dow-jones-indices/"
RELEASE_URL = (
    "https://www.prnewswire.com/news-releases/cheniere-energy-and-roivant-sciences-set-to-join-"
    "sp-500-others-to-join-sp-midcap-400-and-sp-smallcap-600-302958354.html"
)


def release_html() -> bytes:
    return (FIX / "prnewswire_cheniere_roivant_2026-12-04.html").read_bytes()


def parse(html: bytes, url: str = RELEASE_URL):
    from bs4 import BeautifulSoup

    text = BeautifulSoup(html, "html.parser").get_text(" ")
    return R.parse_announcement("sp500", html, text, url, R.document_title(html, "fallback"))


def test_listing_discovers_the_spdji_join_releases():
    links = R.discover_links("sp500", (FIX / "prnewswire_spdji_listing.html").read_bytes(), LISTING_URL)
    urls = [u for u, _ in links]
    assert len(urls) == 6
    assert RELEASE_URL in urls
    assert all(R.official_url(u, R.profile("sp500")["official_domains"]) for u in urls)


def test_release_parses_to_the_recorded_change():
    [change] = parse(release_html())
    assert change.effective_date == "2026-12-21"
    assert sorted(change.added_tickers) == ["LNG", "ROIV"]
    assert sorted(change.removed_tickers) == ["ARE", "MOS"]
    assert change.manual_review_required is False
    assert change.confidence_score >= R.load_registry()["confidence_threshold"]


def test_announcement_date_is_the_new_york_date():
    # The page stamps the 17:59 ET release with a non-New-York offset; the
    # announcement date must stay 2026-12-04, as on press.spglobal.com.
    [change] = parse(release_html())
    assert change.announcement_date == "2026-12-04"


@pytest.mark.parametrize("value,expected", [
    ("2026-09-05T00:15:00+01:00", "2026-09-04"),   # 19:15 ET on 09-04 (the Bloom release)
    ("2026-12-04T22:59:00Z", "2026-12-04"),
    ("2026-12-04", "2026-12-04"),                   # bare dates are taken as written
])
def test_timestamps_with_a_zone_resolve_to_new_york(value, expected):
    assert R._announcement_day_et(value) == expected


def test_a_newswire_release_without_the_spdji_issuer_goes_to_manual_review():
    forged = release_html().replace(b"SOURCE S&amp;P Dow Jones Indices", b"SOURCE Some Company Inc.")
    forged = forged.replace(b"SOURCE S&P Dow Jones Indices", b"SOURCE Some Company Inc.")
    [change] = parse(forged)
    assert change.manual_review_required is True
    assert change.added_tickers == [] and "official issuer" in change.parser_notes


def test_the_issuer_rule_does_not_touch_press_spglobal():
    assert "press.spglobal.com" not in R.profile("sp500")["issuer_required"]


def test_registry_enables_the_channel_without_history_mode():
    [src] = [s for s in R.load_registry()["sources"] if "prnewswire" in s["source_url"]]
    assert src["enabled"] and src["official_source"] and src["discovery"]
    assert src["archive_history"] is False


# --------------------------------------------------------------------------- #
# Safety net: every official channel refused, live check passing
# --------------------------------------------------------------------------- #
def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


@pytest.fixture
def meta(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "METADATA_DIR", tmp_path)
    monkeypatch.setattr(R, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(R, "latest_yaml_change", lambda index: date.today().isoformat())
    return tmp_path


def _write(meta, state, live_status="pass"):
    (meta / "sp500_fetch_state.json").write_text(json.dumps(state), encoding="utf-8")
    (meta / "live_check_state.json").write_text(json.dumps(
        {"status": live_status, "checked_at": _iso(0), "last_pass_at": _iso(0),
         "sources": [{"name": "ssga_spy", "as_of": date.today().isoformat()}]}), encoding="utf-8")


def _refused(last_ok, blocked=6, failed=6):
    return {"fetched_at": _iso(0), "successful": False, "successful_fetches": 0,
            "failed_fetches": failed, "blocked_fetches": blocked, "discovery_sources": 2,
            "crawled_urls": 0, "errors": ["403"] * failed, "last_successful_fetch_at": last_ok}


def test_all_channels_refused_with_live_check_passing_is_live_check_only(meta):
    _write(meta, _refused(_iso(R.FETCH_GRACE_DAYS + 3)))
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "high"
    assert out["verification"] == "live_check_only"
    assert out["warnings"] == []


def test_refused_with_a_live_mismatch_is_still_stale(meta):
    _write(meta, _refused(_iso(R.FETCH_GRACE_DAYS + 3)), live_status="mismatch")
    assert R.check_freshness("sp500")["confidence_level"] == "stale_or_incomplete"


def test_a_failure_that_is_not_a_refusal_is_still_stale(meta):
    _write(meta, _refused(_iso(R.FETCH_GRACE_DAYS + 3), blocked=2, failed=6))
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "stale_or_incomplete"
    assert out["verification"] == "official_and_live_check"


def test_one_channel_reachable_counts_as_an_official_read(meta):
    # press.spglobal.com refused (3), PR Newswire served (7): an official read.
    state = {**_refused(_iso(10), blocked=3, failed=3), "successful": True,
             "successful_fetches": 7, "crawled_urls": 6, "last_successful_fetch_at": _iso(0)}
    _write(meta, state)
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "high"
    assert out["verification"] == "official_and_live_check"
