"""Data models for cinema digest."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Screening:
    """A single screening of a film at a specific cinema."""

    cinema: str  # "Clapham" or "Ritzy"
    date: datetime  # timezone-aware (Europe/London)
    booking_url: str
    screening_type: str | None = None  # "Senior", "Kids", "Subtitled", etc.


@dataclass
class Scores:
    """Review scores from external sources."""

    metacritic: int | None = None  # 0-100
    imdb: float | None = None  # 0.0-10.0
    rotten_tomatoes: int | None = None  # 0-100
    imdb_id: str | None = None  # e.g. "tt1234567"
    mc_slug: str | None = None  # e.g. "sinners"
    rt_slug: str | None = None  # e.g. "the_great_gatsby_2013"
    # Scores that are OMDb's copy because the site's own page couldn't be read
    unchecked: list[str] = field(default_factory=list)  # e.g. ["metacritic"]


@dataclass
class Film:
    """A film with its metadata, screenings, and scores."""

    title: str
    year: int | None = None
    duration: str | None = None  # raw string like "2h 6min"
    logline: str | None = None
    director: str | None = None
    listing_url: str | None = None  # Data Thistle listing page
    ph_url: str | None = None  # Picturehouse movie-details page
    screenings: list[Screening] = field(default_factory=list)
    scores: Scores | None = None
    # True when enrichment ran out of time before every score source was tried
    scores_incomplete: bool = False
    # Set when the film is on What's On's Wait and see list: {"bar": 75}
    considering: dict | None = None


@dataclass
class ScrapeResult:
    """Films scraped from all cinemas, plus anything worth flagging in the digest."""

    films: list[Film] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # True when the listings are probably wrong or incomplete (fetch failed, no
    # showtimes, too few films, or a fallback to Data Thistle only). The email
    # subject is flagged when this is set.
    listings_suspect: bool = False
    # Where the listings came from this run, e.g. ["Picturehouse", "Data Thistle"]
    sources: list[str] = field(default_factory=list)
    # Rendered Picturehouse page HTML by cinema, kept for the run report
    pages: dict[str, str] = field(default_factory=dict)
    # Data Thistle page HTML by cinema, kept for the run report (real fixtures)
    dt_pages: dict[str, str] = field(default_factory=dict)
