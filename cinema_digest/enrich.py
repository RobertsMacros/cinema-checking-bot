"""Enrich films with review scores from OMDb, RT scraping, and TMDB."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from cinema_digest.config import CINEMA_CODES, PH_WHATS_ON_URL
from cinema_digest.models import Film, Scores
from cinema_digest.scraper import normalize_title

logger = logging.getLogger(__name__)

OMDB_API_URL = "https://www.omdbapi.com/"
CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"

# Cache entries: {"v": CACHE_VERSION, "cached_at": epoch seconds, "data": OMDb dict or None}.
# "data" is only ever a result that passed the identity check; None means "not
# found". Every entry expires within a day: scores move for weeks after a
# release, and until Dec 2026 a found film kept its first score for ever.
CACHE_VERSION = 3
CACHE_TTL = 20 * 60 * 60

# Every score source is optional, so keep retries and timeouts short: a slow or
# blocked site must not stall the run. (connect, read) timeouts in seconds.
_RETRY = Retry(total=1, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
_TIMEOUT = (5, 15)

# Title/year identity check
MIN_TITLE_SIMILARITY = 0.6
YEAR_TOLERANCE = 1  # UK release year can differ from the production year by one

DEFAULT_MAX_WORKERS = 4

_thread_local = threading.local()


def _make_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=_RETRY)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _thread_session() -> requests.Session:
    """One session per worker thread (requests.Session is not thread-safe)."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = _make_session()
        _thread_local.session = session
    return session




def _read_cache(key: str) -> dict | None:
    """Return a cache entry, or None if missing, corrupt, or in an old format."""
    path = CACHE_DIR / key
    if path.exists():
        try:
            entry = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Corrupt cache file: %s", path)
            return None
        if isinstance(entry, dict) and entry.get("v") == CACHE_VERSION:
            return entry
        return None  # pre-v2 files held raw, unvalidated OMDb responses
    return None


def _write_cache(key: str, data: dict | None) -> None:
    """Cache a validated OMDb result, or None for "not found"."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"v": CACHE_VERSION, "cached_at": time.time(), "data": data}
    try:
        (CACHE_DIR / key).write_text(json.dumps(entry))
    except OSError:
        logger.warning("Could not write cache file: %s", key)


# Picturehouse series and event labels put in front of a film's title, e.g.
# "MUBI FEST LIVE: A LONG WINTER" or "Parent & Baby Screening: Wicked". Only
# these known labels are removed: real titles often contain a colon.
_EVENT_PREFIX = re.compile(
    r"^(?:mubi fest live|(?:exclusive\s+)?preview|parent\s*&\s*baby(?:\s+screening)?|toddler time|"
    r"kids'?\s+club|silver screen|members'?\s+screening|bar trash|culture shock|discover tuesdays|"
    r"throwback)\s*:\s*|^disney['\u2019]s\s+",
    re.IGNORECASE,
)
# Extras added after the title: "+ Q&A", "+ Intro", "+ Recorded Q&A with ..."
# ("Romeo + Juliet" is left alone: only these event words count).
_EVENT_SUFFIX = re.compile(
    r"\s*\+\s*(?:live\s+|recorded\s+|satellite\s+|director\s+)?"
    r"(?:q\s*[&+]\s*a|intro(?:duction)?|panel|discussion|talk)\b.*$",
    re.IGNORECASE,
)


def _clean_title_for_search(title: str) -> str:
    """Strip noise from a title before querying OMDb and the other score sites."""
    t = title.strip()
    t = _EVENT_PREFIX.sub("", t)
    t = _EVENT_SUFFIX.sub("", t)
    # "The Debut - Preview" -> "The Debut"
    t = re.sub(r"\s+[-\u2013]\s+preview\s*$", "", t, flags=re.IGNORECASE)
    # Remove trailing year in parens: "Film Name (2026)" -> "Film Name"
    t = re.sub(r"\s*\(\d{4}\)\s*$", "", t)
    # Remove trailing exclamation marks that some listings add
    t = re.sub(r"!+$", "", t).strip()
    return t


def _search_title(film: Film) -> str:
    """The title to look a film up by, without a possessive director credit
    ("Ken Russell's The Devils" by Ken Russell -> "The Devils")."""
    title = _clean_title_for_search(film.title)
    for name in _director_names(film.director):
        title = re.sub(rf"^{re.escape(name)}['\u2019]s\s+", "", title, flags=re.IGNORECASE) or title
    return title


_LEADING_ARTICLE = re.compile(r"^(the|a|an)\s+")

# Credits that name nobody, so they can't tell two films apart
_NO_DIRECTOR = {"", "na", "tbc", "tba", "various", "unknown"}


def _director_names(credit: object) -> list[str]:
    """Names from "A, B", ["A", "B"] or JSON-LD people ([{"name": "A"}])."""
    if isinstance(credit, dict):
        credit = [credit]
    if isinstance(credit, str):
        credit = re.split(r",|&|\band\b", credit)
    names = [str(c.get("name") or "") if isinstance(c, dict) else str(c) for c in credit or []]
    return [" ".join(n.split()) for n in names if _identity_title(n) not in _NO_DIRECTOR]


def _same_director(a: object, b: object) -> bool | None:
    """Do two director credits share a name? None when either is unknown.

    Surnames are enough ("Joe Russo" and "J. Russo"): the titles already match.
    """
    surnames_a, surnames_b = (
        {_identity_title(name).split()[-1] for name in _director_names(credit)} for credit in (a, b)
    )
    if not surnames_a or not surnames_b:
        return None
    return bool(surnames_a & surnames_b)


def _recent_years() -> list[int]:
    """Production years a film showing now most likely has."""
    this_year = datetime.now().year
    return [this_year, this_year - 1]


def _identity_title(title: str) -> str:
    """Normalize a title for identity checks.

    Like normalize_title but keeps leading articles: "The Drama" and
    "Drama" are different films.
    """
    t = unicodedata.normalize("NFKD", title)
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.lower()
    t = re.sub(r"[^\w\s]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _cache_key(title: str, year: int | None) -> str:
    # Articles are kept so "The Drama" and "Drama" do not share an entry
    raw = f"{_identity_title(title)}|{year or ''}"
    return hashlib.md5(raw.encode()).hexdigest() + ".json"


def _title_similarity(a: str, b: str) -> float:
    """Compute similarity ratio between two titles (articles kept)."""
    return SequenceMatcher(None, _identity_title(a), _identity_title(b)).ratio()


def _year_from(value: object) -> int | None:
    """Pull a 4-digit year out of '2026', '2019–2020', '2026-03-01', 2026, etc."""
    if value is None:
        return None
    match = re.search(r"(19|20)\d{2}", str(value))
    return int(match.group(0)) if match else None


def _is_same_film(
    title: str,
    year: int | None,
    candidate_title: str,
    candidate_year: int | None,
    director: object = None,
    candidate_director: object = None,
) -> bool:
    """Decide whether a search result is the film we asked about.

    - Titles must be at least MIN_TITLE_SIMILARITY alike, articles included.
    - Titles that differ only by a leading article are different films.
    - Different known directors mean different films. The same director proves
      an identical title whatever the years say (Data Thistle dated Jesse
      Eisenberg's 2026 film "The Debut" 2019).
    - Otherwise, when both years are known they must be within YEAR_TOLERANCE,
      which keeps remakes and older films of the same name apart.
    """
    a = _identity_title(title)
    b = _identity_title(candidate_title)
    if not a or not b:
        return False
    if a != b and _LEADING_ARTICLE.sub("", a) == _LEADING_ARTICLE.sub("", b):
        return False
    if SequenceMatcher(None, a, b).ratio() < MIN_TITLE_SIMILARITY:
        return False
    same_director = _same_director(director, candidate_director)
    if same_director is False:
        return False
    if year and candidate_year and abs(year - candidate_year) <= YEAR_TOLERANCE:
        return True
    if same_director:
        # Sequels share a director and most of a title, so without a year
        # that agrees the titles must be identical
        return a == b
    return not (year and candidate_year)


def _correct_year(film: Film, found_year: int | None, found_director: object) -> None:
    """Take the year from a match that the director proved, if ours is missing or wrong."""
    if found_year and _same_director(film.director, found_director):
        if not film.year or abs(film.year - found_year) > YEAR_TOLERANCE:
            film.year = found_year


def _is_omdb_match(title: str, film: Film, data: dict) -> bool:
    return _is_same_film(
        title, film.year, data.get("Title", ""), _year_from(data.get("Year")),
        film.director, data.get("Director"),
    )


def _parse_scores(data: dict) -> Scores:
    """Extract Metacritic, IMDb, and Rotten Tomatoes scores from OMDb response."""
    mc_raw = data.get("Metascore", "N/A")
    metacritic = int(mc_raw) if mc_raw and mc_raw != "N/A" else None

    imdb_raw = data.get("imdbRating", "N/A")
    imdb = float(imdb_raw) if imdb_raw and imdb_raw != "N/A" else None

    rt = None
    for r in data.get("Ratings", []):
        if r.get("Source") == "Rotten Tomatoes":
            val = r["Value"].rstrip("%")
            try:
                rt = int(val)
            except ValueError:
                pass
            break

    imdb_id = data.get("imdbID")
    return Scores(metacritic=metacritic, imdb=imdb, rotten_tomatoes=rt, imdb_id=imdb_id)


def fetch_omdb(
    title: str,
    year: int | None,
    api_key: str,
    session: requests.Session | None = None,
) -> dict:
    """Query OMDb API for a film. Returns raw JSON dict."""
    s = session or _make_session()
    params: dict[str, str] = {"apikey": api_key, "t": title, "type": "movie"}
    if year:
        params["y"] = str(year)

    return _omdb_get(s, params)


class OmdbUnavailable(requests.RequestException):
    """OMDb refused this run (bad key or daily limit); stop asking it."""


_OMDB_RETRY_DELAYS = (2, 4, 8)   # seconds; OMDb's free tier throttles bursts
_OMDB_MIN_GAP = 0.25              # seconds between OMDb calls, across threads
_omdb_call_lock = threading.Lock()
_omdb_last_call = 0.0
_omdb_blocked: str | None = None
_sleep = time.sleep               # patched in tests


def _omdb_error(response) -> str:
    try:
        return str(response.json().get("Error") or "")
    except ValueError:
        return ""


def _omdb_get(s: requests.Session, params: dict[str, str]) -> dict:
    """Every OMDb request goes through here: spaced out, retried when OMDb
    says it is rate limited, and switched off for the rest of the run once
    the key is rejected or the daily limit is really used up."""
    global _omdb_last_call, _omdb_blocked
    for attempt in range(len(_OMDB_RETRY_DELAYS) + 1):
        if _omdb_blocked:
            raise OmdbUnavailable(_omdb_blocked)
        with _omdb_call_lock:
            wait = _OMDB_MIN_GAP - (time.monotonic() - _omdb_last_call)
            if wait > 0:
                _sleep(wait)
            _omdb_last_call = time.monotonic()
        try:
            response = s.get(OMDB_API_URL, params=params, timeout=_TIMEOUT)
        except requests.RequestException as e:
            _note_omdb_problem(f"OMDb unreachable ({type(e).__name__})")
            raise
        error = _omdb_error(response)
        limited = response.status_code == 429 or "limit" in error.lower()
        if limited or response.status_code >= 500:
            if attempt < len(_OMDB_RETRY_DELAYS):
                logger.info("OMDb busy (%s); retrying in %ss", error or response.status_code, _OMDB_RETRY_DELAYS[attempt])
                _sleep(_OMDB_RETRY_DELAYS[attempt])
                continue
            if limited:
                _omdb_blocked = "OMDb request limit reached (free keys allow 1,000 a day)"
                _note_omdb_problem(_omdb_blocked)
                raise OmdbUnavailable(_omdb_blocked)
        if response.status_code == 401:
            _omdb_blocked = f"OMDb rejected the API key: {error or 'HTTP 401'}"
            _note_omdb_problem(_omdb_blocked)
            raise OmdbUnavailable(_omdb_blocked)
        response.raise_for_status()
        data = response.json()
        error = data.get("Error")
        if data.get("Response") != "True" and error and error != "Movie not found!":
            _note_omdb_problem(f"OMDb said: {error}")
        return data
    raise OmdbUnavailable("OMDb kept failing")


# Account-level OMDb problems (bad key, daily limit, outage) seen during one run.
# They are reported in the digest so missing scores are explained, not silent.
_omdb_problems: set[str] = set()
_omdb_problems_lock = threading.Lock()


def _note_omdb_problem(message: str) -> None:
    with _omdb_problems_lock:
        _omdb_problems.add(message)


def _apply_metadata(film: Film, data: dict) -> None:
    """Apply year, director and logline from OMDb data to a film."""
    _correct_year(film, _year_from(data.get("Year")), data.get("Director"))
    director = data.get("Director")
    if director and director != "N/A" and not film.director:
        film.director = director

    logline_from_omdb = data.get("Plot")
    if logline_from_omdb and logline_from_omdb != "N/A":
        # Always prefer OMDb plot when it's shorter than scraped logline
        if not film.logline or len(logline_from_omdb) < len(film.logline):
            film.logline = logline_from_omdb


def _lookup_omdb(
    title: str,
    film: Film,
    api_key: str,
    session: requests.Session | None = None,
) -> tuple[dict | None, bool]:
    """Search OMDb by title (+ year, then without year) and validate the result.

    When the director is known, this year and last year are tried too: OMDb
    returns one film per title, often an older one ("Paper Tiger", 1975).

    Returns (data, definitive). data is an OMDb response that passed the
    title/year check, or None. definitive is False when OMDb answered with an
    error other than "not found" (rate limit, bad key...), so the caller must
    not cache the outcome.
    """
    definitive = True
    year = film.year
    query_years = [year, None] if year else [None]
    if film.director:
        query_years += [y for y in _recent_years() if y != year]
    for query_year in query_years:
        data = fetch_omdb(title, query_year, api_key, session)
        if data.get("Response") != "True":
            error = data.get("Error", "")
            if error == "Movie not found!":
                logger.info("OMDb: no result for %r (year=%s)", title, query_year)
            else:
                logger.warning("OMDb error for %r: %s", title, error or "unknown")
                definitive = False
            continue

        returned_title = data.get("Title", "")
        returned_year = _year_from(data.get("Year"))
        if not _is_omdb_match(title, film, data):
            logger.warning(
                "Possible mismatch for %r (%s): OMDb returned %r (%s). Ignoring.",
                title,
                year,
                returned_title,
                returned_year,
            )
            continue

        similarity = _title_similarity(title, returned_title)
        if similarity < 0.85:
            logger.info(
                "Weak match for %r: OMDb returned %r (similarity=%.2f). Accepting cautiously.",
                title,
                returned_title,
                similarity,
            )
        return data, True

    return None, definitive


def enrich_film(
    film: Film,
    api_key: str,
    session: requests.Session | None = None,
) -> None:
    """Enrich a single film with scores. Mutates film.scores in place."""
    if not api_key:
        logger.warning("No OMDb API key configured; skipping enrichment")
        film.scores = Scores()
        return

    clean_title = _search_title(film)
    cache_key = _cache_key(clean_title, film.year)

    # Check cache first. Entries expire, and are re-validated (the rules may
    # have changed since they were written).
    cached = _read_cache(cache_key)
    if cached is not None and time.time() - cached.get("cached_at", 0) < CACHE_TTL:
        data = cached.get("data")
        if data is None:
            film.scores = Scores()
            logger.debug("Cache hit (not found) for %r", film.title)
            return
        if _is_omdb_match(clean_title, film, data):
            film.scores = _parse_scores(data)
            _apply_metadata(film, data)
            logger.debug("Cache hit for %r", film.title)
            return
        logger.info("Cached OMDb result for %r failed the identity check; refetching", film.title)

    data, definitive = _lookup_omdb(clean_title, film, api_key, session)
    if definitive:
        _write_cache(cache_key, data)

    if data is None:
        film.scores = Scores()
        return

    film.scores = _parse_scores(data)
    _apply_metadata(film, data)


TMDB_API_URL = "https://api.themoviedb.org/3"


def _search_tmdb(
    title: str,
    year: int | None,
    api_key: str,
    session: requests.Session,
) -> list[dict]:
    """Search TMDB for a film. Returns the plausible results, best first."""
    params: dict[str, str] = {"api_key": api_key, "query": title}
    if year:
        params["year"] = str(year)

    resp = session.get(f"{TMDB_API_URL}/search/movie", params=params, timeout=_TIMEOUT)
    resp.raise_for_status()
    results = resp.json().get("results", [])
    if not results:
        if year:
            # Retry without year (the year check below still applies)
            params.pop("year")
            resp = session.get(f"{TMDB_API_URL}/search/movie", params=params, timeout=_TIMEOUT)
            resp.raise_for_status()
            results = resp.json().get("results", [])

    matches = [
        r
        for r in results[:10]
        if _is_same_film(title, year, r.get("title", ""), _year_from(r.get("release_date")))
    ]
    if not matches:
        logger.info("TMDB: no good match for %r (%s)", title, year)

    # Prefer an exact year match, then the closest title
    return sorted(
        matches,
        key=lambda r: (
            year is not None and _year_from(r.get("release_date")) == year,
            _title_similarity(title, r.get("title", "")),
        ),
        reverse=True,
    )


def _find_on_tmdb(
    film: Film, api_key: str, session: requests.Session
) -> tuple[dict, str | None] | None:
    """The film's TMDB entry and its IMDb ID, checked against the director.

    A result with another director is skipped, so an older film of the same
    name can't stand in for one TMDB doesn't rate yet.
    """
    title = _search_title(film)
    # A year we were given may be wrong, so the director is checked without it
    year = None if film.director else film.year
    for result in _search_tmdb(title, year, api_key, session)[:5]:
        resp = session.get(
            f"{TMDB_API_URL}/movie/{result['id']}",
            params={"api_key": api_key, "append_to_response": "credits"},
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        detail = resp.json()
        directors = [
            c.get("name") for c in detail.get("credits", {}).get("crew", []) if c.get("job") == "Director"
        ]
        found_year = _year_from(result.get("release_date"))
        if _is_same_film(title, film.year, result.get("title", ""), found_year, film.director, directors):
            _correct_year(film, found_year, directors)
            return result, detail.get("imdb_id")
    return None


def _fetch_omdb_by_imdb_id(
    imdb_id: str,
    api_key: str,
    session: requests.Session,
) -> dict:
    """Query OMDb by IMDb ID for full scores."""
    params: dict[str, str] = {"apikey": api_key, "i": imdb_id, "type": "movie"}
    return _omdb_get(session, params)


def _apply_tmdb_data(film: Film, data: dict) -> None:
    """Apply TMDB data as fallback for missing scores/metadata."""
    vote = data.get("vote_average")
    vote_count = data.get("vote_count", 0)
    if vote and vote_count >= 10 and film.scores is not None:
        if film.scores.imdb is None:
            film.scores.imdb = round(vote, 1)
            logger.debug("TMDB: filled IMDb-style score %.1f for %r", vote, film.title)

    overview = data.get("overview")
    if overview and (not film.logline or len(overview) < len(film.logline)):
        film.logline = overview


# ---------------------------------------------------------------------------
# IMDb scraping (no API key needed)
# ---------------------------------------------------------------------------

IMDB_SUGGEST_URL = "https://v2.sg.media-imdb.com/suggestion"
IMDB_GRAPHQL_URL = "https://caching.graphql.imdb.com/"

_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}


def _find_imdb_id(
    title: str, year: int | None, session: requests.Session, exact: bool = False
) -> str | None:
    """Search IMDb suggestions for a film and return the IMDb ID.

    Suggestions don't name the director. With exact=True (we know the director
    and OMDb had no film by them) several same-title films are left unmatched.
    """
    query = re.sub(r"[^\w\s]", "", title.lower()).replace(" ", "_")[:20]
    first_char = query[0] if query else "a"
    url = f"{IMDB_SUGGEST_URL}/{first_char}/{query}.json"

    resp = session.get(url, headers=_BROWSER_HEADERS, timeout=_TIMEOUT)
    if resp.status_code != 200:
        return None

    results = resp.json().get("d", [])
    # Filter to movies only
    movies = [r for r in results if r.get("qid") in ("movie", "tvMovie")]
    if not movies:
        return None

    matches = [m for m in movies if _is_same_film(title, year, m.get("l", ""), m.get("y"))]
    if not matches:
        return None

    if exact and year is None and len(matches) > 1:
        return None

    # Prefer an exact year match, then the closest title
    best = max(
        matches,
        key=lambda m: (year is not None and m.get("y") == year, _title_similarity(title, m.get("l", ""))),
    )
    return best["id"]


def _fetch_imdb_rating(
    imdb_id: str, session: requests.Session
) -> float | None:
    """Fetch IMDb rating via the public GraphQL endpoint."""
    query = (
        '{ title(id: "' + imdb_id + '") { '
        "ratingsSummary { aggregateRating voteCount } } }"
    )
    resp = session.post(
        IMDB_GRAPHQL_URL,
        json={"query": query},
        headers={**_BROWSER_HEADERS, "content-type": "application/json"},
        timeout=_TIMEOUT,
    )
    if resp.status_code != 200:
        return None

    data = resp.json()
    rating = (
        data.get("data", {})
        .get("title", {})
        .get("ratingsSummary", {})
        .get("aggregateRating")
    )
    if rating and isinstance(rating, (int, float)):
        return round(float(rating), 1)
    return None


def _enrich_from_imdb(film: Film, session: requests.Session) -> None:
    """Fill missing IMDb score and ID by scraping IMDb directly."""
    if film.scores and film.scores.imdb is not None and film.scores.imdb_id:
        return

    imdb_id = _find_imdb_id(_search_title(film), film.year, session, exact=bool(film.director))
    if not imdb_id:
        logger.debug("IMDb: no ID found for %r", film.title)
        return

    if film.scores is None:
        film.scores = Scores()
    film.scores.imdb_id = imdb_id

    if film.scores.imdb is None:
        rating = _fetch_imdb_rating(imdb_id, session)
        if rating:
            film.scores.imdb = rating
            logger.info("IMDb scrape: %r → %.1f (ID=%s)", film.title, rating, imdb_id)


# ---------------------------------------------------------------------------
# Metacritic scraping (no API key needed)
# ---------------------------------------------------------------------------

MC_PAGE = "https://www.metacritic.com/movie/{slug}/"
RT_PAGE = "https://www.rottentomatoes.com/m/{slug}"

_RT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; CinemaDigestBot/1.0)",
    "Accept": "text/html",
}


@dataclass
class ScorePage:
    """A film's own page on Metacritic or Rotten Tomatoes."""

    slug: str
    score: int | None  # None: the page has no score yet
    year: int | None
    director: object


def _slug(title: str, separator: str) -> str:
    """Film title as those sites write it in links (keeps articles)."""
    t = unicodedata.normalize("NFKD", title)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower().replace("&", " and ")
    t = re.sub(r"[^\w\s-]", "", t)
    return re.sub(r"[\s_-]+", separator, t).strip(separator)


def _slug_candidates(title: str, year: int | None, director: object, separator: str) -> list[str]:
    """Links to try, likeliest first. Both sites add the year to the newer of
    two same-title films, so with no year given a recent film is tried first."""
    slug = _slug(title, separator)
    before = [year] if year else [] if director else _recent_years()
    after = _recent_years() if director else []
    candidates = [f"{slug}{separator}{y}" for y in before] + [slug]
    candidates += [f"{slug}{separator}{y}" for y in after]
    candidates.append(re.sub(rf"^(the|a|an){separator}", "", slug))
    return list(dict.fromkeys(candidates))


def _find_score_page(
    address: str,
    separator: str,
    headers: dict[str, str],
    title: str,
    year: int | None,
    session: requests.Session,
    director: object = None,
) -> ScorePage | None:
    """Find a film's page by its link, checking title, director and year
    against the page's own data. Raises if the site refuses a request."""
    for slug in _slug_candidates(title, year, director, separator):
        resp = session.get(address.format(slug=slug), headers=headers, timeout=_TIMEOUT)
        if resp.status_code == 404:
            continue
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict) or data.get("@type") != "Movie":
                continue
            page_year = _year_from(data.get("dateCreated") or data.get("datePublished"))
            page_title = _clean_title_for_search(str(data.get("name") or ""))
            if not _is_same_film(title, year, page_title, page_year, director, data.get("director")):
                logger.debug("%s is %r (%s), not %r (%s)", address.format(slug=slug), page_title, page_year, title, year)
                continue
            value = (data.get("aggregateRating") or {}).get("ratingValue")
            score = int(value) if re.fullmatch(r"\d+", str(value)) else None
            return ScorePage(slug, score, page_year, data.get("director"))
    return None


def _find_mc_page(title, year, session, director=None) -> ScorePage | None:
    return _find_score_page(MC_PAGE, "-", _BROWSER_HEADERS, title, year, session, director)


def _find_rt_page(title, year, session, director=None) -> ScorePage | None:
    # Read by link, not through RT's search, which its robots.txt rules out
    return _find_score_page(RT_PAGE, "_", _RT_HEADERS, title, year, session, director)


def _enrich_from_page(film: Film, find_page, field: str, slug_field: str, session: requests.Session) -> None:
    """Take a score from the site's own page, which beats OMDb's copy of it.

    OMDb's copy lags by days or weeks. If the page can't be read it is kept,
    but marked unchecked so the digest says so.
    """
    if film.scores is None:
        film.scores = Scores()
    page = None
    try:
        page = find_page(_search_title(film), film.year, session, film.director)
    finally:
        if page and page.score is not None:
            setattr(film.scores, field, page.score)
        elif getattr(film.scores, field) is not None:
            film.scores.unchecked.append(field)
    if page:
        setattr(film.scores, slug_field, page.slug)
        _correct_year(film, page.year, page.director)
        logger.info("%s page: %r is %s (%s)", field, film.title, page.score, page.slug)


def _enrich_from_mc(film: Film, session: requests.Session) -> None:
    _enrich_from_page(film, _find_mc_page, "metacritic", "mc_slug", session)


def _enrich_from_rt(film: Film, session: requests.Session) -> None:
    _enrich_from_page(film, _find_rt_page, "rotten_tomatoes", "rt_slug", session)


# ---------------------------------------------------------------------------
# Picturehouse film page: who directed it
# ---------------------------------------------------------------------------


def parse_ph_director(html: str) -> str | None:
    """The director named on a Picturehouse film page."""
    soup = BeautifulSoup(html, "html.parser")
    for label in soup.select(".directorDiv li.directorInner"):
        value = label.find_next_sibling("li")
        if label.get_text(strip=True).lower().startswith("director") and value:
            return ", ".join(_director_names(value.get_text(" ", strip=True))) or None
    return None


def _enrich_director(film: Film, session: requests.Session) -> None:
    """Read the director from the film's Picturehouse page.

    The cinema listings give only a title, and many films share one, so this
    is what proves a score belongs to the film being shown.
    """
    if not (film.ph_url or "").startswith("https://www.picturehouses.com/"):
        return
    resp = session.get(film.ph_url, headers=_BROWSER_HEADERS, timeout=_TIMEOUT)
    resp.raise_for_status()
    film.director = parse_ph_director(resp.text) or film.director


# ---------------------------------------------------------------------------
# Logline fallback — check multiple sources for a short logline
# ---------------------------------------------------------------------------

LOGLINE_CAP = 180


def _fetch_imdb_plot(imdb_id: str, session: requests.Session) -> str | None:
    """Get a short plot summary from IMDb GraphQL (clean, concise)."""
    try:
        query = (
            '{ title(id: "' + imdb_id + '") { '
            "plot { plotText { plainText } } } }"
        )
        resp = session.post(
            IMDB_GRAPHQL_URL,
            json={"query": query},
            headers={**_BROWSER_HEADERS, "content-type": "application/json"},
            timeout=_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        plot = (
            resp.json()
            .get("data", {})
            .get("title", {})
            .get("plot", {})
            .get("plotText", {})
            .get("plainText")
        )
        if plot and len(plot) > 20:
            return plot
    except Exception:
        pass
    return None


def _is_real_logline(text: str) -> bool:
    """Filter out SEO filler that isn't a real plot description."""
    filler = [
        "discover reviews",
        "stay updated",
        "critic and audience scores",
        "rotten tomatoes",
        "metacritic",
    ]
    lower = text.lower()
    return not any(f in lower for f in filler)


def _enrich_logline(film: Film, session: requests.Session) -> None:
    """For a film with a long logline, check IMDb for a shorter alternative."""
    if film.logline and len(film.logline) <= LOGLINE_CAP:
        return  # already short enough

    candidates: list[str] = []
    if film.logline and _is_real_logline(film.logline):
        candidates.append(film.logline)

    # Best source: IMDb plot (concise, always a real synopsis)
    if film.scores and film.scores.imdb_id:
        alt = _fetch_imdb_plot(film.scores.imdb_id, session)
        if alt and _is_real_logline(alt):
            candidates.append(alt)

    if not candidates:
        return

    # Prefer one that fits the cap; if none fit, take shortest
    under_cap = [c for c in candidates if len(c) <= LOGLINE_CAP]
    if under_cap:
        film.logline = max(under_cap, key=len)
    else:
        film.logline = min(candidates, key=len)

    logger.debug(
        "Logline for %r: %d chars %s",
        film.title,
        len(film.logline),
        "(OK)" if len(film.logline) <= LOGLINE_CAP else "(long)",
    )


# ---------------------------------------------------------------------------
# Picturehouse booking links (scrape film codes from PH website)
# ---------------------------------------------------------------------------


def _fetch_ph_film_codes(session: requests.Session) -> dict[str, tuple[str, str]]:
    """Fetch film HO codes from Picturehouse whats-on page.

    Returns dict mapping normalized title -> (ho_code, slug).
    """
    resp = session.get(PH_WHATS_ON_URL, headers=_BROWSER_HEADERS, timeout=_TIMEOUT)
    if resp.status_code != 200:
        logger.warning("Failed to fetch PH whats-on: %d", resp.status_code)
        return {}

    codes: dict[str, tuple[str, str]] = {}
    for match in re.finditer(r'/movie-details/\d+/(HO\d+)/([^?"]+)', resp.text):
        ho_code, slug = match.group(1), match.group(2)
        norm = normalize_title(slug.replace("-", " "))
        codes[norm] = (ho_code, slug)

    logger.info("Fetched %d PH film codes", len(codes))
    return codes


def _build_ph_url(ho_code: str, slug: str, cinema: str) -> str:
    """Build a Picturehouse movie-details URL."""
    code = CINEMA_CODES.get(cinema, "000")
    return f"https://www.picturehouses.com/movie-details/{code}/{ho_code}/{slug}"


def _enrich_ph_links(films: list[Film], session: requests.Session) -> None:
    """Set ph_url on films that have none by matching titles on the PH website.

    Films read from a cinema's Picturehouse page already carry their own
    link; that link is kept (title matching here is only a guess), and the
    what's-on page is not fetched at all when every film has one.
    """
    missing = [f for f in films if not f.ph_url]
    if not missing:
        return
    try:
        codes = _fetch_ph_film_codes(session)
    except Exception:
        logger.exception("Failed to fetch PH film codes")
        return

    for film in missing:
        norm = normalize_title(film.title)
        match = codes.get(norm)
        if match:
            ho_code, slug = match
            first = min(film.screenings, key=lambda s: s.date)
            film.ph_url = _build_ph_url(ho_code, slug, first.cinema)
            logger.debug("PH link: %r → %s", film.title, film.ph_url)
        else:
            logger.debug("PH: no match for %r", film.title)


def _enrich_tmdb_fallback(
    film: Film,
    omdb_key: str,
    tmdb_key: str,
    session: requests.Session,
) -> None:
    """TMDB → IMDb ID → OMDb, then basic TMDB data, for films with no scores yet."""
    scores = film.scores
    has_any = scores and (
        scores.metacritic is not None
        or scores.imdb is not None
        or scores.rotten_tomatoes is not None
    )
    if has_any:
        return

    match = _find_on_tmdb(film, tmdb_key, session)
    if match is None:
        return
    tmdb_data, imdb_id = match
    if imdb_id:
        data = _fetch_omdb_by_imdb_id(imdb_id, omdb_key, session)
        if data.get("Response") == "True":
            film.scores = _parse_scores(data)
            _apply_metadata(film, data)
            logger.info("TMDB to OMDb: enriched %r via IMDb ID %s", film.title, imdb_id)
            return
        film.scores = Scores(imdb_id=imdb_id)
    # Not on OMDb yet: basic TMDB data (vote_average as IMDb-style)
    _apply_tmdb_data(film, tmdb_data)
    logger.info("TMDB fallback enriched %r", film.title)


def _expired(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _enrich_one(
    film: Film,
    api_key: str,
    tmdb_api_key: str,
    session: requests.Session,
    deadline: float | None,
) -> Film:
    """Run every score source for one film, stopping early at the deadline.

    Each source's failure is logged and skipped. If the deadline passes before
    a score source was tried, the film is marked scores_incomplete.
    """
    # (name, is_score_source, step)
    # The director comes first: every score source is checked against it
    steps: list[tuple[str, bool, object]] = [
        ("Picturehouse film page", False, lambda: _enrich_director(film, session)),
    ]
    if api_key:
        steps.append(("OMDb", True, lambda: enrich_film(film, api_key, session=session)))
        if tmdb_api_key:
            steps.append(
                ("TMDB", True, lambda: _enrich_tmdb_fallback(film, api_key, tmdb_api_key, session))
            )
    steps += [
        ("Metacritic", True, lambda: _enrich_from_mc(film, session)),
        ("Rotten Tomatoes", True, lambda: _enrich_from_rt(film, session)),
        # After those two, which can supply the year IMDb is searched by
        ("IMDb", True, lambda: _enrich_from_imdb(film, session)),
        ("logline", False, lambda: _enrich_logline(film, session)),
    ]

    for i, (name, _is_score_source, step) in enumerate(steps):
        if _expired(deadline):
            if any(is_score_source for _, is_score_source, _ in steps[i:]):
                film.scores_incomplete = True
                logger.warning("Time budget used up before %s lookup for %r", name, film.title)
            break
        try:
            step()
        except Exception:
            logger.exception("%s lookup failed for %r", name, film.title)

    if film.scores is None:
        film.scores = Scores()
    return film


def _copy_enrichment(src: Film, dst: Film) -> None:
    dst.scores = src.scores
    dst.director = src.director
    dst.year = src.year
    dst.logline = src.logline
    dst.scores_incomplete = src.scores_incomplete


def _mark_incomplete(film: Film) -> None:
    if film.scores is None:
        film.scores = Scores()
    film.scores_incomplete = True


def _enrich_concurrently(
    films: list[Film],
    api_key: str,
    tmdb_api_key: str,
    deadline: float | None,
    max_workers: int,
) -> None:
    """Enrich films in parallel, each worker on a copy with its own session.

    Results are copied back only for films that finished before the deadline;
    the rest are marked scores_incomplete. Stragglers are abandoned (they stop
    at their next deadline check, within one request timeout).
    """

    def work(film: Film) -> Film:
        return _enrich_one(copy.deepcopy(film), api_key, tmdb_api_key, _thread_session(), deadline)

    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="enrich")
    try:
        futures = {executor.submit(work, film): film for film in films}
        timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        done, _ = wait(futures, timeout=timeout)
        for future, film in futures.items():
            if future in done and future.exception() is None:
                _copy_enrichment(future.result(), film)
            else:
                _mark_incomplete(film)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def enrich_films(
    films: list[Film],
    api_key: str,
    tmdb_api_key: str = "",
    session: requests.Session | None = None,
    time_budget: float | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> list[str]:
    """Enrich all films with scores. Failures are logged but do not propagate.

    Returns account-level OMDb problems seen this run (missing or rejected
    key, daily limit, outage) so the digest can explain missing scores.

    time_budget (seconds) caps the whole enrichment: films whose lookups did
    not finish in time keep whatever they have and are marked
    scores_incomplete. With an explicit session (or max_workers=1) films are
    processed one at a time on that session; otherwise up to max_workers
    films are looked up concurrently.
    """
    deadline = time.monotonic() + time_budget if time_budget is not None else None
    global _omdb_blocked
    with _omdb_problems_lock:
        _omdb_problems.clear()
    _omdb_blocked = None

    if not api_key:
        logger.warning("No OMDb API key configured; OMDb scores will be N/A")
    if not tmdb_api_key:
        logger.warning("No TMDB API key configured; the TMDB fallback for score lookups is off")

    if session is not None or max_workers <= 1:
        s = session or _make_session()
        for film in films:
            if _expired(deadline):
                _mark_incomplete(film)
                continue
            _enrich_one(film, api_key, tmdb_api_key, s, deadline)
    else:
        _enrich_concurrently(films, api_key, tmdb_api_key, deadline, max_workers)

    # Picturehouse booking links
    if _expired(deadline):
        logger.warning("Skipping Picturehouse film links: time budget used up")
    else:
        _enrich_ph_links(films, session or _make_session())

    incomplete = sum(1 for f in films if f.scores_incomplete)
    if incomplete:
        logger.warning("Scores incomplete for %d film(s): time budget used up", incomplete)

    if not api_key:
        return ["no OMDb API key is set"]
    with _omdb_problems_lock:
        problems = sorted(_omdb_problems)
    for p in problems:
        logger.warning("OMDb problem this run: %s", p)
    return problems
