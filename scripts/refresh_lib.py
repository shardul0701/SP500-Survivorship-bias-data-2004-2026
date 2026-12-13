"""Official-source PIT membership refresh helpers.

The two membership repositories intentionally keep their existing YAML schema:

    year
    tickers_on_Jan_1
    changes.<effective date>.difference / union

New automated changes add source metadata beside ``difference`` and ``union``.
Legacy entries are never rewritten merely to satisfy the new metadata policy.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import requests
import yaml
from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from pypdf import PdfReader
from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass


ROOT = Path(__file__).resolve().parents[1]
AUDIT_DIR = ROOT / "audit"
RAW_DIR = AUDIT_DIR / "raw_sources"
METADATA_DIR = ROOT / "metadata"
REFUSED_STATUS_CODES = {401, 403, 429}

CANDIDATE_FIELDS = [
    "index_name",
    "announcement_date",
    "effective_date",
    "added_tickers",
    "removed_tickers",
    "source_url",
    "source_title",
    "raw_file_path",
    "confidence_score",
    "parser_notes",
    "manual_review_required",
]
MANUAL_FIELDS = CANDIDATE_FIELDS + ["review_reason"]

INDEX_PROFILES = {
    "nq100": {
        "index_name": "Nasdaq-100",
        "data_dir": ROOT / "src" / "nasdaq_100_ticker_history",
        "filename": "n100-ticker-changes-{year}.yaml",
        "glob": "n100-ticker-changes-*.yaml",
        "min_members": 95,
        "max_members": 110,
        # 120 observed gaps between real membership changes, max 364 days
        "quiet_period_days": 400,
        "candidate_file": AUDIT_DIR / "nq100_official_candidates.csv",
        "official_domains": {
            "nasdaq.com",
            "www.nasdaq.com",
            "ir.nasdaq.com",
            "indexes.nasdaq.com",
            "indexes.nasdaqomx.com",
        },
    },
    "sp500": {
        "index_name": "S&P 500",
        "data_dir": ROOT / "src" / "sp500_ticker_history",
        "filename": "sp500-ticker-changes-{year}.yaml",
        "glob": "sp500-ticker-changes-*.yaml",
        # 481 observed gaps between real membership changes, max 99 days
        "quiet_period_days": 120,
        "min_members": 450,
        "max_members": 560,
        "candidate_file": AUDIT_DIR / "sp500_official_candidates.csv",
        "official_domains": {
            "spglobal.com",
            "www.spglobal.com",
            "press.spglobal.com",
            # S&P DJI's own releases, distributed on its PR Newswire channel.
            # press.spglobal.com refuses GitHub-hosted runners (Cloudflare,
            # since 2026-12); PR Newswire serves them (checked 2026-12-13).
            "www.prnewswire.com",
            "prnewswire.com",
        },
        # A newswire carries anyone's releases, including a company announcing
        # its own inclusion. A release from these hosts counts as official only
        # when it states S&P DJI as the issuer; otherwise it goes to manual review.
        "issuer_required": {
            "www.prnewswire.com": "SOURCE S&P Dow Jones Indices",
            "prnewswire.com": "SOURCE S&P Dow Jones Indices",
        },
        # When every official request is refused but the live check confirms the
        # YAML against SPY's holdings, report "live_check_only" instead of
        # failing (same rule as the nq100 repo). Other failures still fail.
        "refusal_is_standing": True,
    },
}

MONTH_DATE = (
    r"(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+\d{1,2},\s+20\d{2}"
)
SHORT_MONTH_DATE = (
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"(?:uary|ruary|ch|il|e|y|ust|tember|ober|ember)?\.?\s+\d{1,2},\s+20\d{2}"
)
DATE_PATTERN = re.compile(rf"\b{MONTH_DATE}\b", re.IGNORECASE)
TICKER_PATTERN = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}$")
# Nasdaq's newswire copy is not consistent about spacing inside the exchange
# parenthetical. The Moderna release (2026-10-01) prints "( Nasdaq : MRNA)" --
# a space after the bracket -- and the old pattern, which demanded "(Nasdaq",
# matched nothing in it: no add, no remove, confidence 0.40, manual review, and
# because a manual-review item changes no YAML the run reported nothing at all.
EXCHANGE_TICKER_PATTERN = re.compile(
    r"\(\s*(?:Nasdaq|NYSE American|NYSE|NASD)\s*:\s*([A-Z][A-Z0-9.\-/]{0,11})\s*\)",
    re.IGNORECASE,
)
# Corporate-suffix abbreviations whose full stop is not a sentence end. The
# sentence-scoped patterns in parse_nq100 use [^.] to stay inside one sentence,
# so "replacing CoStar Group, Inc. (Nasdaq: CSGP)" ended the match at "Inc."
# and never reached CSGP -- the Lumentum release (2026-05-08) parsed as an
# addition with no removal, and the add-without-remove guard sent it to review.
# Masking those periods before matching keeps the sentence boundary where it
# actually is.
_ABBREVIATION_PERIOD = re.compile(
    r"\b(Inc|Corp|Co|Cos|Ltd|Bros|Plc|PLC|Hldgs|Intl|Mfg|Grp)\.(?=[\s,)(])"
    r"|\b([A-Z])\.([A-Z])\.(?=[\s,)(])"
)
_PERIOD_MASK = "․"  # ONE DOT LEADER: not "." so [^.] passes over it


def mask_abbreviation_periods(text: str) -> str:
    def repl(match: re.Match) -> str:
        if match.group(1):
            return match.group(1) + _PERIOD_MASK
        return f"{match.group(2)}{_PERIOD_MASK}{match.group(3)}{_PERIOD_MASK}"

    return _ABBREVIATION_PERIOD.sub(repl, text)


@dataclass
class ParsedChange:
    index_name: str
    announcement_date: str
    effective_date: str
    added_tickers: list[str]
    removed_tickers: list[str]
    source_url: str
    source_title: str
    confidence_score: float
    parser_notes: str
    manual_review_required: bool = False

    def row(self, raw_file_path: str) -> dict[str, str]:
        return {
            "index_name": self.index_name,
            "announcement_date": self.announcement_date,
            "effective_date": self.effective_date,
            "added_tickers": ";".join(self.added_tickers),
            "removed_tickers": ";".join(self.removed_tickers),
            "source_url": self.source_url,
            "source_title": self.source_title,
            "raw_file_path": raw_file_path,
            "confidence_score": f"{self.confidence_score:.2f}",
            "parser_notes": self.parser_notes,
            "manual_review_required": str(self.manual_review_required).lower(),
        }


def profile(index: str) -> dict:
    key = index.lower()
    if key not in INDEX_PROFILES:
        raise ValueError(f"Unsupported index {index!r}; expected nq100 or sp500")
    result = dict(INDEX_PROFILES[key])
    if not result["data_dir"].exists():
        raise FileNotFoundError(
            f"This repository does not contain the {key} YAML directory: "
            f"{result['data_dir']}"
        )
    result["key"] = key
    return result


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def load_registry() -> dict:
    path = METADATA_DIR / "source_registry.yaml"
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data.get("sources"), list):
        raise ValueError("metadata/source_registry.yaml must contain a sources list")
    return data


def load_ticker_mapping() -> dict[str, str]:
    path = METADATA_DIR / "ticker_mapping.yaml"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return {
        str(key).upper(): str(value).upper()
        for key, value in (data.get("aliases") or {}).items()
    }


def normalize_ticker(raw: str, aliases: dict[str, str]) -> str | None:
    ticker = raw.strip().upper().replace("/", ".")
    ticker = aliases.get(ticker, ticker)
    return ticker if TICKER_PATTERN.fullmatch(ticker) else None


def normalize_ticker_cell(raw: str, aliases: dict[str, str]) -> list[str]:
    compact = raw.strip().upper()
    if compact in aliases:
        return [aliases[compact]]
    if "/" in compact:
        slash_values = [
            value
            for part in compact.split("/")
            if (value := normalize_ticker(part, aliases))
        ]
        if len(slash_values) > 1:
            return list(dict.fromkeys(slash_values))
    values = []
    for token in re.findall(r"[A-Z][A-Z0-9.\-/]{0,11}", compact):
        ticker = normalize_ticker(token, aliases)
        if ticker and ticker not in values:
            values.append(ticker)
    return values


def official_url(url: str, allowed_domains: set[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in allowed_domains


def request_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "PITMembershipRefresh/1.0 "
                "(official-source audit; https://github.com/shardul0701)"
            )
        }
    )
    return session


def fetch_url(session: requests.Session, url: str) -> requests.Response:
    response = session.get(url, timeout=45)
    response.raise_for_status()
    return response


def safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return slug[:100] or "source"


def save_raw(index: str, url: str, content: bytes, content_type: str) -> Path:
    target_dir = RAW_DIR / index
    target_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
    suffix = ".pdf" if "pdf" in content_type.lower() or url.lower().endswith(".pdf") else ".html"
    name = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{digest}-{safe_slug(Path(urlparse(url).path).name)}"
    path = target_dir / f"{name}{suffix}"
    path.write_bytes(content)
    return path


def text_from_content(content: bytes, content_type: str, raw_path: Path) -> tuple[str, str]:
    if raw_path.suffix.lower() == ".pdf" or "pdf" in content_type.lower():
        try:
            reader = PdfReader(str(raw_path))
            return "\n".join(page.extract_text() or "" for page in reader.pages), "pdf"
        except Exception as exc:
            return "", f"pdf extraction failed: {exc}"
    soup = BeautifulSoup(content, "html.parser")
    for node in soup(["script", "style", "noscript"]):
        node.decompose()
    return soup.get_text("\n", strip=True), "html"


def discover_links(index: str, html: bytes, base_url: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, str] = {}
    if index == "nq100":
        title_pattern = re.compile(
            r"(Nasdaq[- ]100).*(join|change|reconstitution|replace)|"
            r"(join|change|reconstitution|replace).*(Nasdaq[- ]100)",
            re.IGNORECASE,
        )
    else:
        title_pattern = re.compile(
            r"(S&P|S-P)\s*500.*(join|add|replace|change)|"
            r"(join|add|replace|change).*(S&P|S-P)\s*500",
            re.IGNORECASE,
        )
    for anchor in soup.find_all("a", href=True):
        title = " ".join(anchor.get_text(" ", strip=True).split())
        href = urljoin(base_url, anchor["href"])
        if title and title_pattern.search(title):
            found[href] = title
    return sorted(found.items())


def press_release_date(url: str) -> date | None:
    match = re.search(r"/(20\d{2}-\d{2}-\d{2})-", urlparse(url).path)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _query_url(url: str, **updates: object) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({key: str(value) for key, value in updates.items()})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _archive_dates(html: bytes, base_url: str) -> list[date]:
    soup = BeautifulSoup(html, "html.parser")
    values = {
        value
        for anchor in soup.find_all("a", href=True)
        if (value := press_release_date(urljoin(base_url, anchor["href"]))) is not None
    }
    return sorted(values)


def discover_archive_history(
    session: requests.Session,
    index: str,
    source_url: str,
    start: date,
    end: date,
    page_size: int = 100,
    max_pages: int = 50,
) -> tuple[dict[str, str], list[str], int]:
    """Discover dated official releases from a paginated press archive."""
    discovered: dict[str, str] = {}
    errors: list[str] = []
    successful_fetches = 0

    for page_number in range(max_pages):
        page_url = _query_url(source_url, l=page_size, o=page_number * page_size)
        try:
            response = fetch_url(session, page_url)
            successful_fetches += 1
            save_raw(index, page_url, response.content, response.headers.get("content-type", ""))
        except Exception as exc:
            errors.append(f"{page_url}: {exc}")
            break

        archive_dates = _archive_dates(response.content, page_url)
        for link, title in discover_links(index, response.content, page_url):
            release_date = press_release_date(link)
            if release_date is None or start <= release_date <= end:
                discovered[link] = title

        if not archive_dates:
            errors.append(f"{page_url}: no dated press releases found")
            break
        if min(archive_dates) < start:
            break
    else:
        errors.append(
            f"{source_url}: historical discovery reached max_pages={max_pages} "
            f"before finding releases older than {start.isoformat()}"
        )

    return discovered, errors, successful_fetches


def parse_date_value(value: str, default_year: int | None = None) -> str:
    parsed = date_parser.parse(value, fuzzy=True, default=datetime(default_year or 2000, 1, 1))
    return parsed.date().isoformat()


def _announcement_day_et(value: str) -> str:
    """A timestamp WITH a timezone is the release instant: report its New York
    date, since S&P DJI dates its releases in ET. PR Newswire stamps a 19:15 ET
    release as the next day at +01:00. A bare date is taken as written."""
    parsed = date_parser.parse(value)
    if parsed.tzinfo is None:
        return parse_date_value(value)
    from zoneinfo import ZoneInfo

    return parsed.astimezone(ZoneInfo("America/New_York")).date().isoformat()


def announcement_date_from_html(html: bytes, text: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for attrs in (
        {"property": "article:published_time"},
        {"name": "date"},
        {"name": "Date"},
    ):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            try:
                return _announcement_day_et(tag["content"])
            except Exception:
                pass
    dateline = re.search(
        rf"\b(?:NEW YORK|PHILADELPHIA|SAN FRANCISCO|LONDON)\s*,?\s*({SHORT_MONTH_DATE})",
        text,
        re.IGNORECASE,
    )
    if dateline:
        return parse_date_value(dateline.group(1))
    heading_date = re.search(
        rf"\b{SHORT_MONTH_DATE}\b",
        text[:1500],
        re.IGNORECASE,
    )
    if heading_date:
        return parse_date_value(heading_date.group(0))
    match = DATE_PATTERN.search(text[:3000])
    return parse_date_value(match.group(0)) if match else ""


def effective_dates(text: str, announcement_date: str) -> list[str]:
    phrases = re.findall(
        r"(?:effective|prior to (?:the )?(?:market )?open(?:ing of trading)?|"
        r"before (?:the )?(?:market )?open|after (?:the )?close)"
        rf"[^.\n]{{0,140}}?({MONTH_DATE})",
        text,
        flags=re.IGNORECASE,
    )
    dates = []
    for phrase in phrases:
        try:
            parsed = parse_date_value(phrase)
            if parsed not in dates:
                dates.append(parsed)
        except Exception:
            continue
    if not dates:
        short_dates = re.findall(
            r"(?:effective|prior to (?:the )?(?:market )?open(?:ing of trading)?|"
            r"before (?:the )?(?:market )?open|after (?:the )?close)"
            r"[^.\n]{0,100}?\b("
            r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
            r"(?:uary|ruary|ch|il|e|y|ust|tember|ober|ember)?\.?\s+\d{1,2})\b",
            text,
            flags=re.IGNORECASE,
        )
        year = int(announcement_date[:4]) if announcement_date else utc_now().year
        for phrase in short_dates:
            try:
                value = parse_date_value(phrase, default_year=year)
                if value not in dates:
                    dates.append(value)
            except Exception:
                continue
    return dates


def _tickers_in_section(text: str, start_pattern: str, end_pattern: str) -> list[str]:
    match = re.search(start_pattern + r"(?P<body>.*?)" + end_pattern, text, re.IGNORECASE | re.DOTALL)
    return EXCHANGE_TICKER_PATTERN.findall(match.group("body")) if match else []


def parse_nq100(
    html: bytes,
    text: str,
    source_url: str,
    title: str,
    aliases: dict[str, str],
) -> list[ParsedChange]:
    announcement_date = announcement_date_from_html(html, text)
    dates = effective_dates(text, announcement_date)
    text = mask_abbreviation_periods(text)
    added = _tickers_in_section(
        text,
        r"(?:following\s+\w+\s+companies\s+will\s+be\s+added|"
        r"companies\s+will\s+be\s+added|will\s+be\s+added\s+to\s+the\s+Index)\s*:?",
        r"(?:As a result|The Nasdaq-100 Index|Information|About Nasdaq)",
    )
    removed = _tickers_in_section(
        text,
        r"(?:following\s+\w+\s+companies\s+will\s+be\s+removed|"
        r"companies\s+will\s+be\s+removed)\s*:?",
        r"(?:Information|About Nasdaq|Media Relations)",
    )

    replacement = re.search(
        r"(?P<before>[^.]{0,500}?)(?:will become|will be added|will join)"
        r"[^.]{0,220}?replac(?:e|ing)(?P<after>[^.]{0,250})",
        text,
        re.IGNORECASE,
    )
    if replacement:
        before_tickers = EXCHANGE_TICKER_PATTERN.findall(replacement.group("before"))
        after_tickers = EXCHANGE_TICKER_PATTERN.findall(replacement.group("after"))
        if before_tickers:
            added.append(before_tickers[-1])
        if after_tickers:
            removed.append(after_tickers[0])

    normalized_add = sorted(
        {value for raw in added if (value := normalize_ticker(raw, aliases))}
    )
    normalized_remove = sorted(
        {value for raw in removed if (value := normalize_ticker(raw, aliases))}
    )
    overlap = sorted(set(normalized_add) & set(normalized_remove))
    date_value = dates[0] if len(dates) == 1 else ""
    reasons = []
    if not date_value:
        reasons.append("effective date missing or ambiguous")
    if not normalized_add and not normalized_remove:
        reasons.append("no confident add/remove tickers")
    if overlap:
        reasons.append(f"same ticker added and removed: {','.join(overlap)}")
    confidence = 0.98 if not reasons and normalized_add and normalized_remove else 0.92 if not reasons else 0.40
    return [
        ParsedChange(
            index_name="Nasdaq-100",
            announcement_date=announcement_date,
            effective_date=date_value,
            added_tickers=normalized_add,
            removed_tickers=normalized_remove,
            source_url=source_url,
            source_title=title,
            confidence_score=confidence,
            parser_notes="; ".join(reasons) or "official Nasdaq announcement parsed",
            manual_review_required=bool(reasons),
        )
    ]


def _sp500_table_events(
    html: bytes, announcement_date: str, source_url: str, title: str, aliases: dict[str, str]
) -> list[ParsedChange]:
    soup = BeautifulSoup(html, "html.parser")
    grouped: dict[str, dict[str, list[str]]] = {}
    for table in soup.find_all("table"):
        rows = [
            [" ".join(cell.get_text(" ", strip=True).split()) for cell in row.find_all(["th", "td"])]
            for row in table.find_all("tr")
        ]
        if not rows:
            continue
        headers = [cell.lower() for cell in rows[0]]
        required = {"effective date", "index name", "action", "ticker"}
        if not required.issubset(set(headers)):
            continue
        positions = {name: headers.index(name) for name in required}
        current_effective_date = ""
        for row in rows[1:]:
            if len(row) <= max(positions.values()):
                continue
            if row[positions["index name"]].strip().lower() not in {"s&p 500", "s & p 500"}:
                continue
            raw_effective_date = row[positions["effective date"]].strip()
            if raw_effective_date:
                try:
                    current_effective_date = parse_date_value(
                        raw_effective_date,
                        default_year=(
                            int(announcement_date[:4]) if announcement_date else utc_now().year
                        ),
                    )
                except Exception:
                    current_effective_date = ""
            if not current_effective_date:
                continue
            tickers = normalize_ticker_cell(row[positions["ticker"]], aliases)
            if not tickers:
                continue
            action = row[positions["action"]].lower()
            bucket = grouped.setdefault(
                current_effective_date, {"added": [], "removed": []}
            )
            if "add" in action:
                bucket["added"].extend(tickers)
            elif "delet" in action or "remov" in action:
                bucket["removed"].extend(tickers)
    return [
        ParsedChange(
            index_name="S&P 500",
            announcement_date=announcement_date,
            effective_date=effective_date,
            added_tickers=sorted(set(values["added"])),
            removed_tickers=sorted(set(values["removed"])),
            source_url=source_url,
            source_title=title,
            confidence_score=0.99,
            parser_notes="official S&P summary table parsed",
        )
        for effective_date, values in sorted(grouped.items())
        if values["added"] or values["removed"]
    ]


def parse_sp500(
    html: bytes,
    text: str,
    source_url: str,
    title: str,
    aliases: dict[str, str],
) -> list[ParsedChange]:
    announcement_date = announcement_date_from_html(html, text)
    table_events = _sp500_table_events(html, announcement_date, source_url, title, aliases)
    if table_events:
        return table_events

    dates = effective_dates(text, announcement_date)
    additions: list[str] = []
    removals: list[str] = []
    exchange_ticker = (
        r"\(\s*(?:Nasdaq|NYSE American|NYSE|NASD)\s*:\s*"
        r"([A-Z][A-Z0-9.\-/]{0,11})\s*\)"
    )
    replacement_pattern = re.compile(
        exchange_ticker
        + r"\s+will replace\s+(?:(?!\bwill replace\b).){0,280}?"
        + exchange_ticker
        + r"\s+in (?:the )?S&P 500\b",
        re.IGNORECASE,
    )
    for match in replacement_pattern.finditer(text):
        additions.append(match.group(1))
        removals.append(match.group(2))

    # Same abbreviation trap as parse_nq100: "Reddit Inc. (NYSE: RDDT)" would
    # otherwise end the sentence at "Inc." and separate the pair.
    for sentence in re.split(r"(?<=[.!?])\s+", mask_abbreviation_periods(text)):
        if "S&P 500" not in sentence:
            continue
        tickers = EXCHANGE_TICKER_PATTERN.findall(sentence)
        if len(tickers) < 2 or not re.search(r"\bwill replace\b", sentence, re.IGNORECASE):
            continue
        additions.append(tickers[0])
        removals.append(tickers[1])
    normalized_add = sorted(
        {value for raw in additions if (value := normalize_ticker(raw, aliases))}
    )
    normalized_remove = sorted(
        {value for raw in removals if (value := normalize_ticker(raw, aliases))}
    )
    reasons = []
    if len(dates) != 1:
        reasons.append("effective date missing or ambiguous")
    if not normalized_add or not normalized_remove:
        reasons.append("S&P 500 replacement pair not confidently parsed")
    overlap = sorted(set(normalized_add) & set(normalized_remove))
    if overlap:
        reasons.append(f"same ticker added and removed: {','.join(overlap)}")
    return [
        ParsedChange(
            index_name="S&P 500",
            announcement_date=announcement_date,
            effective_date=dates[0] if len(dates) == 1 else "",
            added_tickers=normalized_add,
            removed_tickers=normalized_remove,
            source_url=source_url,
            source_title=title,
            confidence_score=0.95 if not reasons else 0.40,
            parser_notes="; ".join(reasons) or "official S&P replacement sentence parsed",
            manual_review_required=bool(reasons),
        )
    ]


def parse_announcement(
    index: str, html: bytes, text: str, source_url: str, title: str
) -> list[ParsedChange]:
    prof = profile(index)
    if not official_url(source_url, prof["official_domains"]):
        return [
            ParsedChange(
                index_name=prof["index_name"],
                announcement_date="",
                effective_date="",
                added_tickers=[],
                removed_tickers=[],
                source_url=source_url,
                source_title=title,
                confidence_score=0.0,
                parser_notes="source domain is not official",
                manual_review_required=True,
            )
        ]
    text = " ".join(text.split())
    marker = (prof.get("issuer_required") or {}).get(urlparse(source_url).hostname or "")
    if marker and marker not in text:
        return [
            ParsedChange(
                index_name=prof["index_name"],
                announcement_date="",
                effective_date="",
                added_tickers=[],
                removed_tickers=[],
                source_url=source_url,
                source_title=title,
                confidence_score=0.0,
                parser_notes=f"newswire release does not state the official issuer ({marker!r})",
                manual_review_required=True,
            )
        ]
    aliases = load_ticker_mapping()
    if index == "nq100":
        return parse_nq100(html, text, source_url, title, aliases)
    return parse_sp500(html, text, source_url, title, aliases)


def document_title(html: bytes, fallback: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    og = soup.find("meta", attrs={"property": "og:title"})
    if og and og.get("content"):
        return " ".join(og["content"].split())
    heading = soup.find("h1")
    if heading:
        return " ".join(heading.get_text(" ", strip=True).split())
    if soup.title:
        return " ".join(soup.title.get_text(" ", strip=True).split())
    return fallback


def write_csv(path: Path, rows: Iterable[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _refused(exc: Exception) -> bool:
    """True when the server refused the request (HTTP 401, 403 or 429)."""
    response = getattr(exc, "response", None)
    return (isinstance(exc, requests.HTTPError) and response is not None
            and response.status_code in REFUSED_STATUS_CODES)


def last_successful_fetch(fetch_state: dict) -> str | None:
    """When the official source was last read successfully, from a fetch state."""
    if fetch_state.get("last_successful_fetch_at"):
        return fetch_state["last_successful_fetch_at"]
    return fetch_state.get("fetched_at") if fetch_state.get("successful") else None


def fetch_official_candidates(
    index: str,
    history_start: date | None = None,
    history_end: date | None = None,
) -> list[dict[str, str]]:
    prof = profile(index)
    registry = load_registry()
    sources = [
        source
        for source in registry["sources"]
        if source.get("enabled", True)
        and source.get("official_source") is True
        and source.get("index_name") == prof["index_name"]
    ]
    session = request_session()
    discovered: dict[str, str] = {}
    # Which of those came from the CRAWLER rather than from seed_urls. A
    # discovery source that contributes nothing beyond its own hardcoded seeds
    # is not "no changes were announced", it is a crawler that cannot see. That
    # was silently true of the nq100 sibling repo for its entire life -- the
    # title pattern was matched against anchor text that is always the literal
    # string "HTML" -- and the only thing that ever revealed it was counting.
    crawled: set[str] = set()
    fetch_errors: list[str] = []
    successful_fetches = 0
    failed_fetches = 0
    # Requests the source REFUSED (HTTP 401/403/429), as opposed to ones that
    # broke. A refusal says nothing about the crawler or the archive's markup:
    # on 2026-12-01 press.spglobal.com answered 403 to every request from the
    # Actions runner, and the freshness report blamed the markup.
    blocked_fetches = 0
    for source in sources:
        if history_start and not source.get("archive_history", True):
            continue  # a listing page without a dated archive; live discovery only
        if history_start and source.get("discovery", False):
            historical, errors, fetch_count = discover_archive_history(
                session,
                index,
                source["source_url"],
                history_start,
                history_end or date.today(),
                page_size=int(source.get("archive_page_size", 100)),
                max_pages=int(source.get("archive_max_pages", 50)),
            )
            discovered.update(historical)
            crawled.update(historical)
            fetch_errors.extend(errors)
            successful_fetches += fetch_count
            urls = [
                (url, source.get("source_name", url), False)
                for url in source.get("seed_urls", [])
                if (
                    (release_date := press_release_date(url)) is None
                    or history_start <= release_date <= (history_end or date.today())
                )
            ]
        else:
            urls = [
                (
                    source["source_url"],
                    source.get("source_name", source["source_url"]),
                    source.get("discovery", False),
                )
            ]
            urls.extend(
                (url, source.get("source_name", url), False)
                for url in source.get("seed_urls", [])
            )
        for url, fallback_title, is_discovery in urls:
            if not official_url(url, prof["official_domains"]):
                fetch_errors.append(f"registry rejected unofficial URL: {url}")
                continue
            try:
                response = fetch_url(session, url)
                successful_fetches += 1
                raw = save_raw(index, url, response.content, response.headers.get("content-type", ""))
                if is_discovery:
                    for link, title in discover_links(index, response.content, url):
                        if official_url(link, prof["official_domains"]):
                            discovered[link] = title
                            crawled.add(link)
                else:
                    discovered[url] = fallback_title
                _ = raw
            except Exception as exc:
                fetch_errors.append(f"{url}: {exc}")
                failed_fetches += 1
                if _refused(exc):
                    blocked_fetches += 1

    rows: list[dict[str, str]] = []
    manual_rows: list[dict[str, str]] = []
    for url, title in sorted(discovered.items()):
        try:
            response = fetch_url(session, url)
            content_type = response.headers.get("content-type", "")
            raw_path = save_raw(index, url, response.content, content_type)
            text, extraction_note = text_from_content(response.content, content_type, raw_path)
            resolved_title = document_title(response.content, title)
            changes = parse_announcement(index, response.content, text, url, resolved_title)
            for change in changes:
                change.parser_notes = f"{change.parser_notes}; extracted={extraction_note}"
                row = change.row(str(raw_path.relative_to(ROOT)))
                rows.append(row)
                if change.manual_review_required:
                    manual_rows.append({**row, "review_reason": change.parser_notes})
        except Exception as exc:
            row = {
                "index_name": prof["index_name"],
                "announcement_date": "",
                "effective_date": "",
                "added_tickers": "",
                "removed_tickers": "",
                "source_url": url,
                "source_title": title,
                "raw_file_path": "",
                "confidence_score": "0.00",
                "parser_notes": f"fetch/parse failed: {exc}",
                "manual_review_required": "true",
            }
            rows.append(row)
            manual_rows.append({**row, "review_reason": row["parser_notes"]})

    write_csv(prof["candidate_file"], rows, CANDIDATE_FIELDS)
    existing_manual = [
        row for row in read_csv(AUDIT_DIR / "manual_review_required.csv")
        if row.get("index_name") != prof["index_name"]
    ]
    write_csv(
        AUDIT_DIR / "manual_review_required.csv",
        existing_manual + manual_rows,
        MANUAL_FIELDS,
    )
    state_path = METADATA_DIR / f"{index}_fetch_state.json"
    previous = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    fetched_at = iso_now()
    state = {
        "index_name": prof["index_name"],
        "fetched_at": fetched_at,
        "sources_attempted": len(sources),
        "candidate_urls": len(discovered),
        "discovery_sources": sum(1 for src in sources if src.get("discovery", False)),
        "crawled_urls": len(crawled),
        "parsed_candidates": len(rows),
        "manual_review_items": len(manual_rows),
        "errors": fetch_errors,
        "successful_fetches": successful_fetches,
        "failed_fetches": failed_fetches,
        "blocked_fetches": blocked_fetches,
        "successful": successful_fetches > 0,
        # Carried across runs, so one refused run does not erase the record
        # of when the source was last read.
        "last_successful_fetch_at": (
            fetched_at if successful_fetches > 0 else last_successful_fetch(previous)
        ),
        "history_start": history_start.isoformat() if history_start else None,
        "history_end": (history_end or date.today()).isoformat() if history_start else None,
    }
    METADATA_DIR.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return rows


def reconcile_official_history(
    index: str,
    start_year: int,
    end_year: int,
    threshold: float = 0.90,
) -> dict:
    """Compare official candidates with existing YAML without changing membership."""
    prof = profile(index)
    yaml_events: dict[str, dict] = {}
    for year in range(start_year, end_year + 1):
        data = load_year(index, year)
        if not data:
            continue
        for raw_date, entry in (data.get("changes") or {}).items():
            effective_date = str(raw_date)
            yaml_events[effective_date] = {
                "effective_date": effective_date,
                "added": sorted((entry or {}).get("union") or []),
                "removed": sorted((entry or {}).get("difference") or []),
            }

    official_events: dict[tuple[str, tuple[str, ...], tuple[str, ...]], dict] = {}
    rejected_rows: list[dict] = []
    for row in read_csv(prof["candidate_file"]):
        effective_date = row.get("effective_date", "")
        try:
            effective_year = date.fromisoformat(effective_date).year
            confidence = float(row.get("confidence_score", 0))
        except (TypeError, ValueError):
            rejected_rows.append({**row, "reason": "missing or invalid effective date/confidence"})
            continue
        if not start_year <= effective_year <= end_year:
            continue
        if row.get("manual_review_required", "").lower() == "true" or confidence < threshold:
            rejected_rows.append({**row, "reason": "parser marked for review or below threshold"})
            continue
        added = tuple(sorted(filter(None, row.get("added_tickers", "").split(";"))))
        removed = tuple(sorted(filter(None, row.get("removed_tickers", "").split(";"))))
        signature = (effective_date, added, removed)
        event = official_events.setdefault(
            signature,
            {
                "effective_date": effective_date,
                "added": list(added),
                "removed": list(removed),
                "sources": [],
            },
        )
        event["sources"].append(
            {
                "announcement_date": row.get("announcement_date", ""),
                "source_title": row.get("source_title", ""),
                "source_url": row.get("source_url", ""),
                "confidence_score": confidence,
            }
        )

    official_by_date: dict[str, dict] = {}
    for event in official_events.values():
        combined = official_by_date.setdefault(
            event["effective_date"],
            {
                "effective_date": event["effective_date"],
                "added": [],
                "removed": [],
                "sources": [],
            },
        )
        combined["added"] = sorted(set(combined["added"]) | set(event["added"]))
        combined["removed"] = sorted(set(combined["removed"]) | set(event["removed"]))
        known_urls = {source["source_url"] for source in combined["sources"]}
        combined["sources"].extend(
            source for source in event["sources"] if source["source_url"] not in known_urls
        )

    exact_matches: list[dict] = []
    conflicts: list[dict] = []
    official_missing_from_yaml: list[dict] = []
    for effective_date, event in sorted(official_by_date.items()):
        yaml_event = yaml_events.get(effective_date)
        if yaml_event is None:
            official_missing_from_yaml.append(event)
        elif event["added"] == yaml_event["added"] and event["removed"] == yaml_event["removed"]:
            exact_matches.append({**event, "yaml": yaml_event})
        else:
            conflicts.append({**event, "yaml": yaml_event})

    matched_dates = {event["effective_date"] for event in exact_matches}
    matched_dates.update(event["effective_date"] for event in conflicts)
    yaml_without_official_match = [
        event
        for effective_date, event in sorted(yaml_events.items())
        if effective_date not in matched_dates
    ]

    result = {
        "index_name": prof["index_name"],
        "generated_at": iso_now(),
        "start_year": start_year,
        "end_year": end_year,
        "summary": {
            "yaml_events": len(yaml_events),
            "official_events": len(official_by_date),
            "exact_matches": len(exact_matches),
            "conflicts": len(conflicts),
            "official_missing_from_yaml": len(official_missing_from_yaml),
            "yaml_without_official_match": len(yaml_without_official_match),
            "rejected_official_rows": len(rejected_rows),
        },
        "exact_matches": exact_matches,
        "conflicts": conflicts,
        "official_missing_from_yaml": official_missing_from_yaml,
        "yaml_without_official_match": yaml_without_official_match,
        "rejected_official_rows": rejected_rows,
    }
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = AUDIT_DIR / f"{index}_{start_year}_{end_year}_reconciliation.json"
    json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    summary = result["summary"]
    lines = [
        f"# {prof['index_name']} Official Reconciliation ({start_year}-{end_year})",
        "",
        f"Generated: {result['generated_at']}",
        "",
        "This report is read-only. It does not modify membership YAML.",
        "",
        "## Summary",
        "",
        f"- YAML events: {summary['yaml_events']}",
        f"- Distinct official events parsed: {summary['official_events']}",
        f"- Exact date and membership matches: {summary['exact_matches']}",
        f"- Same-date conflicts: {summary['conflicts']}",
        f"- Official events missing from YAML: {summary['official_missing_from_yaml']}",
        f"- YAML dates without a parsed official match: {summary['yaml_without_official_match']}",
        f"- Official rows requiring review: {summary['rejected_official_rows']}",
        "",
        "## Actionable Differences",
        "",
    ]
    actionable = conflicts + official_missing_from_yaml
    if actionable:
        for event in actionable:
            lines.append(
                f"- {event['effective_date']}: add={','.join(event['added']) or '-'}; "
                f"remove={','.join(event['removed']) or '-'}"
            )
    else:
        lines.append("- None")
    lines.extend(
        [
            "",
            "## Interpretation",
            "",
            "- Exact matches are eligible for official source metadata backfill.",
            "- Conflicts and missing events require evidence review before correction mode.",
            "- Unmatched YAML dates are not automatically errors; some may be corporate actions",
            "  announced outside title-filtered S&P 500 membership releases.",
        ]
    )
    (AUDIT_DIR / f"{index}_{start_year}_{end_year}_reconciliation.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return result


def yaml_rt() -> YAML:
    parser = YAML()
    parser.preserve_quotes = True
    parser.indent(mapping=2, sequence=4, offset=2)
    parser.width = 4096
    return parser


# ruamel writes YAML 1.2, where ON is a plain string, so it emits ON unquoted.
# Every consumer of these files (july-backtester, data_gate, live_check) reads
# them with PyYAML, which is YAML 1.1: bare ON/YES/NO/OFF/TRUE/FALSE load as
# booleans and NULL/~ as None. ON Semiconductor is a real NDX ticker, and a bare
# ON already turned into True on main once (PR #3). Quote any such word.
_YAML11_NON_STRINGS = {"y", "yes", "n", "no", "on", "off", "true", "false", "null", "~"}


def yaml_tickers(tickers) -> list:
    return [
        DoubleQuotedScalarString(t) if str(t).lower() in _YAML11_NON_STRINGS else t
        for t in tickers
    ]


def yaml_path(index: str, year: int) -> Path:
    prof = profile(index)
    return prof["data_dir"] / prof["filename"].format(year=year)


def load_year(index: str, year: int):
    path = yaml_path(index, year)
    if not path.exists():
        return None
    parser = yaml_rt()
    with path.open(encoding="utf-8") as handle:
        return parser.load(handle)


def final_membership(data: dict) -> set[str]:
    members = set(data.get("tickers_on_Jan_1") or [])
    for _, change in sorted((data.get("changes") or {}).items(), key=lambda item: str(item[0])):
        change = change or {}
        members -= set(change.get("difference") or [])
        members |= set(change.get("union") or [])
    return members


def rollover_year(index: str, today: date | None = None) -> Path | None:
    """Create this year's file, seeded from last year's final membership.

    A year file used to appear only when that year's first change was applied.
    A quiet January (the Nasdaq-100 can go months without a change) leaves the
    year with no file at all -- and every consumer that resolves membership by year
    (july-backtester's tickers_as_of, data_gate) fails closed on the missing
    file from January 1. Returns the path written, or None if nothing to do.
    """
    today = today or date.today()
    path = yaml_path(index, today.year)
    if path.exists():
        return None
    previous = load_year(index, today.year - 1)
    if previous is None:
        raise FileNotFoundError(f"cannot roll over to {today.year}: no {today.year - 1} file")
    data = {
        "year": today.year,
        "tickers_on_Jan_1": yaml_tickers(sorted(final_membership(previous))),
        "changes": {},
    }
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        yaml_rt().dump(data, handle)
    return path


def expire_elapsed_pending(index: str, today: date | None = None) -> list[str]:
    """Drop ``pending`` from changes whose effective date has arrived.

    apply_candidates marks a future change pending, and nothing ever cleared
    the flag once the date passed -- the S&P 500 2026-06-22 and 2026-09-21
    changes still carried it weeks later. No consumer filters on it today, but
    one that skipped pending entries would silently drop real membership
    changes. Checks last year too, for a late-December change seen after
    rollover. Returns the dates cleared.
    """
    today = today or date.today()
    cleared: list[str] = []
    for year in (today.year - 1, today.year):
        data = load_year(index, year)
        if data is None:
            continue
        due = [
            key
            for key, entry in (data.get("changes") or {}).items()
            if (entry or {}).get("pending") and date.fromisoformat(str(key)) <= today
        ]
        if not due:
            continue
        for key in due:
            del data["changes"][key]["pending"]
        with yaml_path(index, year).open("w", encoding="utf-8", newline="\n") as handle:
            yaml_rt().dump(data, handle)
        cleared.extend(str(key) for key in due)
    return cleared


def entry_covers(entry: dict, removed: list[str], added: list[str]) -> bool:
    """True if a recorded entry already reflects a candidate's changes.

    Exact equality, or -- only when the entry carries evidence_url -- a
    superset. A ticker rename effective the same day as an announced change
    shares its date key, and the release covers only its own half: on
    2026-08-18 the S&P release says AVB -> RDDT, while EQR -> VMRK (a rename,
    never announced by S&P) is recorded in the same entry with evidence. An
    exact-match test reported that release as a contradiction on every run.
    Without evidence the extra tickers are unexplained, so a superset still
    goes to manual review.
    """
    old_removed = set(entry.get("difference") or [])
    old_added = set(entry.get("union") or [])
    if old_removed == set(removed) and old_added == set(added):
        return True
    return bool(entry.get("evidence_url")) and set(removed) <= old_removed and set(added) <= old_added


def candidate_changes(index: str, threshold: float = 0.90) -> list[dict]:
    prof = profile(index)
    accepted = []
    for row in read_csv(prof["candidate_file"]):
        if row.get("manual_review_required", "").lower() == "true":
            continue
        try:
            confidence = float(row.get("confidence_score", 0))
        except ValueError:
            continue
        if confidence < threshold or not row.get("effective_date"):
            continue
        accepted.append(
            {
                **row,
                "confidence_score": confidence,
                "added": sorted(filter(None, row.get("added_tickers", "").split(";"))),
                "removed": sorted(filter(None, row.get("removed_tickers", "").split(";"))),
            }
        )
    return accepted


def apply_candidates(
    index: str,
    apply: bool = False,
    correction_mode: bool = False,
    threshold: float = 0.90,
) -> list[dict]:
    changes = candidate_changes(index, threshold)
    actions: list[dict] = []
    today = date.today()
    parser = yaml_rt()
    touched: dict[int, object] = {}

    for candidate in changes:
        effective = date.fromisoformat(candidate["effective_date"])
        if effective.year < today.year and not correction_mode:
            # The archive keeps last December's annual reconstitution in view
            # for months. Checked only after the year gate, a change ALREADY
            # recorded exactly was reported as needing a correction on every
            # run -- a permanent manual-review row, which now raises an issue.
            prior = (load_year(index, effective.year) or {}).get("changes") or {}
            recorded = next(
                (entry for key, entry in prior.items() if str(key) == candidate["effective_date"]),
                None,
            ) or {}
            if recorded and entry_covers(recorded, candidate["removed"], candidate["added"]):
                actions.append({**candidate, "status": "already_present", "reason": "historical change already recorded"})
                continue
            actions.append({**candidate, "status": "manual_review", "reason": "historical correction flag required"})
            continue
        data = touched.get(effective.year) or load_year(index, effective.year)
        if data is None:
            previous = load_year(index, effective.year - 1)
            if previous is None:
                actions.append({**candidate, "status": "manual_review", "reason": "previous-year anchor missing"})
                continue
            data = {
                "year": effective.year,
                "tickers_on_Jan_1": yaml_tickers(sorted(final_membership(previous))),
                "changes": {},
            }
        touched[effective.year] = data
        date_key = candidate["effective_date"]
        entries = data.setdefault("changes", {})
        existing = entries.get(date_key)
        desired_removed = candidate["removed"]
        desired_added = candidate["added"]
        if existing:
            if not entry_covers(existing, desired_removed, desired_added):
                actions.append({**candidate, "status": "manual_review", "reason": "contradicts existing same-day change"})
                continue
            status = "source_metadata_added" if not existing.get("source_url") else "already_present"
            if not existing.get("source_url"):
                existing["source_url"] = candidate["source_url"]
                existing["source_title"] = candidate["source_title"]
                existing["announcement_date"] = candidate["announcement_date"]
                existing["confidence_score"] = candidate["confidence_score"]
            actions.append({**candidate, "status": status, "reason": "membership already matches"})
            continue

        current = set(data.get("tickers_on_Jan_1") or [])
        for key, entry in sorted(entries.items(), key=lambda item: str(item[0])):
            if str(key) >= date_key:
                break
            current -= set(entry.get("difference") or [])
            current |= set(entry.get("union") or [])
        invalid_remove = sorted(set(desired_removed) - current)
        duplicate_add = sorted(set(desired_added) & current)
        if invalid_remove or duplicate_add:
            reason = f"state conflict remove_missing={invalid_remove} add_existing={duplicate_add}"
            actions.append({**candidate, "status": "manual_review", "reason": reason})
            continue
        entry = {}
        if desired_removed:
            entry["difference"] = yaml_tickers(desired_removed)
        if desired_added:
            entry["union"] = yaml_tickers(desired_added)
        entry["source_url"] = candidate["source_url"]
        entry["source_title"] = candidate["source_title"]
        entry["announcement_date"] = candidate["announcement_date"]
        entry["confidence_score"] = candidate["confidence_score"]
        if effective > today:
            entry["pending"] = True
        entries[date_key] = entry
        actions.append({**candidate, "status": "add", "reason": "validated official change"})

    if apply:
        for year, data in touched.items():
            ordered = dict(sorted((data.get("changes") or {}).items(), key=lambda item: str(item[0])))
            data["changes"] = ordered
            path = yaml_path(index, year)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as handle:
                parser.dump(data, handle)

    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    (AUDIT_DIR / f"{index}_update_plan.json").write_text(
        json.dumps(actions, indent=2, default=str) + "\n", encoding="utf-8"
    )
    if correction_mode:
        lines = ["# Membership Correction Report", "", f"Generated: {iso_now()}", ""]
        lines.extend(
            f"- {item['effective_date']}: {item['status']} - {item['reason']}"
            for item in actions
        )
        (AUDIT_DIR / "correction_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return actions


def validate_dataset(index: str) -> tuple[list[str], list[str], dict]:
    prof = profile(index)
    errors: list[str] = []
    warnings: list[str] = []
    loaded: dict[int, dict] = {}
    paths = sorted(prof["data_dir"].glob(prof["glob"]))
    mapping = load_ticker_mapping()

    for path in paths:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            year = data.get("year")
            if not isinstance(year, int):
                errors.append(f"{path.name}: year must be an integer")
                continue
            loaded[year] = data
            members = data.get("tickers_on_Jan_1")
            if not isinstance(members, list) or not members:
                errors.append(f"{path.name}: tickers_on_Jan_1 must be a non-empty list")
                continue
            if len(members) != len(set(members)):
                errors.append(f"{path.name}: duplicate Jan 1 tickers")
            if any(not str(ticker).strip() for ticker in members):
                errors.append(f"{path.name}: blank Jan 1 ticker")
            if not prof["min_members"] <= len(members) <= prof["max_members"]:
                errors.append(f"{path.name}: unreasonable Jan 1 count {len(members)}")

            current = set(members)
            for raw_date, entry in sorted((data.get("changes") or {}).items(), key=lambda item: str(item[0])):
                effective = date.fromisoformat(str(raw_date))
                entry = entry or {}
                removed = entry.get("difference") or []
                added = entry.get("union") or []
                if not removed and not added:
                    errors.append(f"{path.name} {effective}: empty change")
                if len(removed) != len(set(removed)) or len(added) != len(set(added)):
                    errors.append(f"{path.name} {effective}: duplicate ticker in change")
                overlap = sorted(set(removed) & set(added))
                if overlap:
                    errors.append(f"{path.name} {effective}: same ticker added and removed {overlap}")
                if effective > date.today() and not entry.get("pending", False):
                    errors.append(f"{path.name} {effective}: future change is not marked pending")
                missing = sorted(set(removed) - current)
                duplicate = sorted(set(added) & current)
                if missing:
                    errors.append(f"{path.name} {effective}: removes non-members {missing}")
                if duplicate:
                    errors.append(f"{path.name} {effective}: adds existing members {duplicate}")
                for ticker in removed + added:
                    normalized = normalize_ticker(str(ticker), mapping)
                    if normalized is None:
                        errors.append(f"{path.name} {effective}: unknown ticker format {ticker!r}")
                current -= set(removed)
                current |= set(added)
                if entry.get("source_url"):
                    if not official_url(str(entry["source_url"]), prof["official_domains"]):
                        errors.append(f"{path.name} {effective}: source URL is not official")
                elif entry.get("evidence_url"):
                    # Spin-offs, take-privates and exchange transfers are never
                    # announced as press releases, so they cannot carry an
                    # official source_url. They are recorded with secondary
                    # evidence and confirmed by the live-constituent check.
                    if not entry.get("evidence_note"):
                        errors.append(f"{path.name} {effective}: evidence_url without evidence_note")
                    warnings.append(
                        f"{path.name} {effective}: no official press release; recorded from "
                        f"secondary evidence ({entry['evidence_url']})"
                    )
                else:
                    warnings.append(f"{path.name} {effective}: legacy change has no official source metadata")
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")

    years = sorted(loaded)
    for left, right in zip(years, years[1:]):
        if right != left + 1:
            errors.append(f"missing year between {left} and {right}")
            continue
        expected = final_membership(loaded[left])
        actual = set(loaded[right].get("tickers_on_Jan_1") or [])
        if expected != actual:
            errors.append(
                f"continuity {left}->{right}: missing={sorted(expected-actual)} "
                f"extra={sorted(actual-expected)}"
            )
    summary = {
        "index_name": prof["index_name"],
        "files": len(paths),
        "first_year": years[0] if years else None,
        "last_year": years[-1] if years else None,
        "errors": len(errors),
        "warnings": len(warnings),
        "validated_at": iso_now(),
    }
    return errors, warnings, summary


def write_validation_report(index: str) -> tuple[list[str], list[str], dict]:
    errors, warnings, summary = validate_dataset(index)
    lines = [
        "# Membership Validation Report",
        "",
        f"- Index: {summary['index_name']}",
        f"- Generated: {summary['validated_at']}",
        f"- YAML files: {summary['files']}",
        f"- Errors: {len(errors)}",
        f"- Warnings: {len(warnings)}",
        "",
        "## Errors",
        "",
    ]
    lines.extend(f"- {item}" for item in errors)
    if not errors:
        lines.append("- None")
    lines.extend(["", "## Warnings", ""])
    lines.extend(f"- {item}" for item in warnings)
    if not warnings:
        lines.append("- None")
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    (AUDIT_DIR / "validation_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return errors, warnings, summary


def build_audit_reports() -> dict:
    all_rows = []
    for key in INDEX_PROFILES:
        path = INDEX_PROFILES[key]["candidate_file"]
        if path.exists():
            all_rows.extend(read_csv(path))
    action_lookup = {}
    for plan_path in AUDIT_DIR.glob("*_update_plan.json"):
        for action in json.loads(plan_path.read_text(encoding="utf-8")):
            lookup_key = (
                action.get("index_name"),
                action.get("effective_date"),
                action.get("source_url"),
            )
            action_lookup[lookup_key] = action

    manual = read_csv(AUDIT_DIR / "manual_review_required.csv")
    manual_keys = {
        (row.get("index_name"), row.get("effective_date"), row.get("source_url"))
        for row in manual
    }
    for row in all_rows:
        lookup_key = (row.get("index_name"), row.get("effective_date"), row.get("source_url"))
        action = action_lookup.get(lookup_key, {})
        if action.get("status") == "manual_review" and lookup_key not in manual_keys:
            manual.append({**row, "review_reason": action.get("reason", "manual review required")})
            manual_keys.add(lookup_key)
    write_csv(AUDIT_DIR / "manual_review_required.csv", manual, MANUAL_FIELDS)

    lines = [
        "# PIT Membership Update Diff",
        "",
        f"Generated: {iso_now()}",
        "",
        "| Index | Effective date | Added | Removed | Confidence | Manual review | Source |",
        "|---|---|---|---|---:|---|---|",
    ]
    for row in all_rows:
        action = action_lookup.get(
            (row.get("index_name"), row.get("effective_date"), row.get("source_url")),
            {},
        )
        requires_review = (
            row.get("manual_review_required", "").lower() == "true"
            or action.get("status") == "manual_review"
        )
        source = f"[{row['source_title']}]({row['source_url']})"
        lines.append(
            f"| {row['index_name']} | {row['effective_date'] or 'unknown'} | "
            f"{row['added_tickers'] or '-'} | {row['removed_tickers'] or '-'} | "
            f"{row['confidence_score']} | {str(requires_review).lower()} | {source} |"
        )
    if not all_rows:
        lines.append("| - | - | - | - | - | - | No candidates fetched |")
    (AUDIT_DIR / "update_diff_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    confidence_lines = [
        "# Source Confidence Report",
        "",
        f"Generated: {iso_now()}",
        "",
        f"- Candidate changes: {len(all_rows)}",
        f"- Manual-review items: {len(manual)}",
        f"- High confidence (>= 0.90): {sum(float(r.get('confidence_score') or 0) >= 0.90 for r in all_rows)}",
        "",
        "Only official domains listed in `metadata/source_registry.yaml` are accepted.",
    ]
    (AUDIT_DIR / "source_confidence_report.md").write_text(
        "\n".join(confidence_lines) + "\n", encoding="utf-8"
    )
    return {"candidates": len(all_rows), "manual_review": len(manual)}


def latest_yaml_change(index: str) -> str:
    prof = profile(index)
    latest = ""
    for path in prof["data_dir"].glob(prof["glob"]):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for value, entry in (data.get("changes") or {}).items():
            effective = date.fromisoformat(str(value))
            if effective > date.today() and (entry or {}).get("pending", False):
                continue
            latest = max(latest, str(value))
    return latest


# Set above the longest gap each index has ever actually produced, so the
# quiet-period warning means "never seen before" and not "ordinary".
# S&P 500: 481 observed gaps, max 99 days. Nasdaq-100: 120 gaps, max 364.
QUIET_PERIOD_DAYS_DEFAULT = 120

# The live check runs every weekday; Friday to Monday is 3 days, so 4 means a
# run was genuinely missed.
LIVE_CHECK_MAX_AGE_DAYS = 4
# How long a refused or failed official-source fetch is tolerated, given a
# passing live check: one missed weekday run plus a weekend.
FETCH_GRACE_DAYS = 5


def needs_live_attention(state: dict) -> bool:
    from live_check import needs_attention

    return needs_attention(state)


def check_freshness(index: str) -> dict:
    prof = profile(index)
    fetch_state_path = METADATA_DIR / f"{index}_fetch_state.json"
    fetch_state = json.loads(fetch_state_path.read_text(encoding="utf-8")) if fetch_state_path.exists() else {}
    latest_change = latest_yaml_change(index)
    trusted = date.fromisoformat(latest_change) if latest_change else None
    # The age of the newest membership CHANGE is a property of the index, not
    # of this repository, and the two indices behave nothing alike: measured on
    # the change dates these repos already hold, S&P 500 gaps run median 11
    # days / p95 59 / max 99, while Nasdaq-100 runs median 46 / p95 188 / max
    # 364. A single 30-day threshold therefore fired on 19% of real S&P gaps
    # and 68% of real Nasdaq ones -- i.e. a fully current repo spent much of
    # its life labelled "stale_or_incomplete", which is the exact field a
    # consumer reads to decide whether to trust the data. An alarm that is
    # usually wrong gets ignored, and then the once it is right nobody looks.
    #
    # Freshness is whether WE CHECKED; that is the fetch-state test below. A
    # quiet stretch is kept separately, warning only past a threshold set above
    # everything this index has ever actually done, so it means "longer than
    # any gap on record" rather than "it is Tuesday".
    quiet_days = int(prof.get("quiet_period_days", QUIET_PERIOD_DAYS_DEFAULT))
    quiet_after = (
        trusted.fromordinal(trusted.toordinal() + quiet_days) if trusted else None
    )
    warnings, notes = [], []
    if not trusted:
        warnings.append("no dated membership changes found")
    elif date.today() > quiet_after:
        warnings.append(
            f"no membership change in over {quiet_days} days ({latest_change}) "
            f"-- longer than any gap on record; verify discovery is still "
            f"reaching the official source"
        )
    elif (date.today() - trusted).days > 30:
        notes.append(
            f"latest membership change is {(date.today() - trusted).days} days "
            f"old ({latest_change}); within this index's normal cadence"
        )
    live_state_path = METADATA_DIR / "live_check_state.json"
    live = json.loads(live_state_path.read_text(encoding="utf-8")) if live_state_path.exists() else {}
    live_status = live.get("status")
    last_ok = last_successful_fetch(fetch_state)
    verification = "official_and_live_check"
    if not fetch_state.get("successful"):
        failed = int(fetch_state.get("failed_fetches", len(fetch_state.get("errors") or [])))
        blocked = int(fetch_state.get("blocked_fetches", 0))
        why = (
            f"the official source refused every request this run "
            f"(HTTP 401/403/429 on {blocked} of {failed})"
            if failed and blocked == failed
            else "every official-source request failed this run"
        )
        age = (
            (datetime.now(timezone.utc) - datetime.fromisoformat(last_ok)).total_seconds() / 86400
            if last_ok else None
        )
        # One refused run is not stale data: the live check below compares the
        # YAML with the provider's current list, independently of the crawler.
        # A refusal that outlasts the grace period still fails the run.
        refused_only = bool(failed) and blocked == failed
        if refused_only and prof.get("refusal_is_standing") and live_status == "pass":
            verification = "live_check_only"
            notes.append(
                f"{why}; every official channel refused automated access. Membership is "
                f"verified by the live constituent check only (last successful official "
                f"fetch {last_ok or 'never'}), so a change is caught when it takes "
                f"effect, not when it is announced"
            )
        elif age is not None and age <= FETCH_GRACE_DAYS and live_status == "pass":
            notes.append(
                f"{why}; last successful fetch {last_ok} ({age:.1f} days ago) is within "
                f"the {FETCH_GRACE_DAYS}-day grace and the live constituent check passes"
            )
        elif last_ok:
            warnings.append(
                f"no successful official-source fetch since {last_ok} "
                f"({age:.1f} days); {why}"
            )
        else:
            warnings.append(f"no successful official-source fetch on record; {why}")
    # The defect that actually hides here is a blind crawler, and it does not
    # show up as an error: every fetch succeeds, the parse succeeds, and the
    # only candidates are the hardcoded seeds. Counting is what reveals it.
    # Only meaningful when pages were actually read: a run whose every request
    # was refused crawls nothing for a reason that has nothing to do with markup.
    if (fetch_state.get("discovery_sources", 0) and not fetch_state.get("crawled_urls", 0)
            and int(fetch_state.get("successful_fetches", 0)) > 0):
        warnings.append(
            "discovery found no URLs beyond the hardcoded seed_urls -- the "
            "crawler is probably not matching the archive's markup"
        )
    # Every check above measures the CRAWLER, and in 2026 the crawler was
    # healthy by all of them while five changes went unrecorded: it cannot
    # report an announcement it never saw, and spin-offs, take-privates and
    # exchange transfers are never announced at all. The live check compares
    # names against the provider's current list instead, so it is the one test
    # here that a blind crawler cannot pass. See scripts/live_check.py.
    if not live:
        warnings.append("live constituent check has never run (scripts/check_live_constituents.py)")
    else:
        checked = datetime.fromisoformat(live["checked_at"])
        age_days = (datetime.now(timezone.utc) - checked).days
        official = (live.get("sources") or [{}])[0]
        if age_days > LIVE_CHECK_MAX_AGE_DAYS:
            warnings.append(
                f"live constituent check last ran {age_days} days ago ({live['checked_at']}); "
                f"the schedule is every weekday"
            )
        if live_status == "mismatch":
            warnings.append(
                f"YAML disagrees with the official current list: missing "
                f"{official.get('missing_from_pit') or '-'}, extra {official.get('extra_in_pit') or '-'}"
            )
        elif live_status == "source_error":
            msg = f"official current list unreachable: {official.get('error')}"
            (warnings if needs_live_attention(live) else notes).append(msg)
    result = {
        "index_name": prof["index_name"],
        "latest_yaml_year": max(
            [int(path.stem.rsplit("-", 1)[-1]) for path in prof["data_dir"].glob(prof["glob"])],
            default=None,
        ),
        "latest_change_date": latest_change or None,
        "latest_official_source_checked": fetch_state.get("fetched_at"),
        "latest_successful_fetch": last_ok,
        "latest_trusted_date": latest_change or None,
        "stale_after_date": quiet_after.isoformat() if quiet_after else None,
        "live_check_status": live_status,
        "latest_live_check": live.get("checked_at"),
        "latest_live_check_pass": live.get("last_pass_at"),
        "confidence_level": "high" if not warnings else "stale_or_incomplete",
        # How "high" was reached: with the official announcements, or with the
        # live check alone because every official channel refused us.
        "verification": verification,
        "warnings": warnings,
        "notes": notes,
    }
    METADATA_DIR.mkdir(parents=True, exist_ok=True)
    (METADATA_DIR / "data_freshness.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    lines = ["# Data Freshness Report", "", f"Generated: {iso_now()}", ""]
    lines.extend(f"- **{key}**: {value}" for key, value in result.items() if key != "warnings")
    lines.extend(["", "## Warnings", ""])
    lines.extend(f"- {warning}" for warning in warnings)
    if not warnings:
        lines.append("- None")
    (AUDIT_DIR / "freshness_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return result
