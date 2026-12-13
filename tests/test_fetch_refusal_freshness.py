"""A refused official-source fetch is not stale data, until it outlasts the grace period.

On 2026-12-01 press.spglobal.com answered HTTP 403 to every request from the
Actions runner. The fetch state recorded no success, the freshness report said
"no recent successful official-source fetch" and blamed the crawler's markup,
and the run failed, although the last successful fetch was four days earlier
and the live constituent check (YAML against the official current list) passed.
"""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import refresh_lib as R


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


@pytest.fixture
def meta(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "METADATA_DIR", tmp_path)
    monkeypatch.setattr(R, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(R, "latest_yaml_change", lambda index: date.today().isoformat())
    return tmp_path


def _write(meta, fetch_state, live_status="pass"):
    (meta / "sp500_fetch_state.json").write_text(json.dumps(fetch_state), encoding="utf-8")
    (meta / "live_check_state.json").write_text(json.dumps(
        {"status": live_status, "checked_at": _iso(0), "last_pass_at": _iso(0), "sources": [{}]}),
        encoding="utf-8")


def _refused_run(last_ok):
    return {"fetched_at": _iso(0), "successful": False, "successful_fetches": 0,
            "failed_fetches": 3, "blocked_fetches": 3, "discovery_sources": 1,
            "crawled_urls": 0, "errors": ["403"] * 3, "last_successful_fetch_at": last_ok}


def test_one_refused_run_within_grace_is_a_note_not_stale(meta):
    last_ok = _iso(3.2)                                   # 2026-11-27 -> 2026-12-01
    _write(meta, _refused_run(last_ok))
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "high"
    assert out["warnings"] == []
    assert out["latest_successful_fetch"] == last_ok
    assert any("refused every request this run (HTTP 401/403/429 on 3 of 3)" in n for n in out["notes"])


def test_a_refusal_past_the_grace_period_is_stale(meta, monkeypatch):
    # The rule without the standing-refusal safety net (see
    # tests/test_prnewswire_source.py for the net itself).
    original = R.profile
    monkeypatch.setattr(R, "profile", lambda index: {
        k: v for k, v in original(index).items() if k != "refusal_is_standing"})
    _write(meta, _refused_run(_iso(R.FETCH_GRACE_DAYS + 0.5)))
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "stale_or_incomplete"
    assert any(w.startswith("no successful official-source fetch since") for w in out["warnings"])


def test_no_grace_when_the_live_check_does_not_pass(meta):
    _write(meta, _refused_run(_iso(1)), live_status="mismatch")
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "stale_or_incomplete"
    assert any("no successful official-source fetch since" in w for w in out["warnings"])


def test_refused_run_is_not_blamed_on_markup(meta):
    _write(meta, _refused_run(None))
    out = R.check_freshness("sp500")
    assert not any("markup" in w for w in out["warnings"])
    assert any("last successful official fetch never" in n for n in out["notes"])


def test_a_blind_crawler_is_still_reported(meta):
    # Pages fetched fine, but discovery found nothing beyond the seeds: the
    # original reason for the markup warning, which must survive this change.
    _write(meta, {"fetched_at": _iso(0), "successful": True, "successful_fetches": 4,
                  "failed_fetches": 0, "blocked_fetches": 0, "discovery_sources": 1,
                  "crawled_urls": 0, "errors": []})
    out = R.check_freshness("sp500")
    assert any("not matching the archive's markup" in w for w in out["warnings"])


def test_old_format_state_still_reads(meta):
    # A state written before this change has no last_successful_fetch_at.
    _write(meta, {"fetched_at": _iso(1), "successful": True, "successful_fetches": 3,
                  "discovery_sources": 1, "crawled_urls": 9, "errors": []})
    out = R.check_freshness("sp500")
    assert out["confidence_level"] == "high"
    assert out["latest_successful_fetch"] is not None


def test_fetch_records_refusals_and_carries_the_last_success(tmp_path, monkeypatch):
    registry = R.METADATA_DIR / "source_registry.yaml"
    (tmp_path / "source_registry.yaml").write_bytes(registry.read_bytes())
    monkeypatch.setattr(R, "METADATA_DIR", tmp_path)
    monkeypatch.setattr(R, "AUDIT_DIR", tmp_path)
    original = R.profile
    monkeypatch.setattr(R, "profile", lambda index: {**original(index), "candidate_file": tmp_path / "c.csv"})
    previous = "2026-11-27T20:17:03+00:00"
    (tmp_path / "sp500_fetch_state.json").write_text(json.dumps(
        {"fetched_at": previous, "successful": True, "successful_fetches": 3}), encoding="utf-8")

    def refuse(session, url):
        response = requests.Response()
        response.status_code = 403
        response.url = url
        raise requests.HTTPError(f"403 Client Error: Forbidden for url: {url}", response=response)
    monkeypatch.setattr(R, "fetch_url", refuse)
    R.fetch_official_candidates("sp500")
    state = json.loads((tmp_path / "sp500_fetch_state.json").read_text(encoding="utf-8"))
    assert state["successful"] is False
    assert state["failed_fetches"] == state["blocked_fetches"] > 0
    assert state["last_successful_fetch_at"] == previous
