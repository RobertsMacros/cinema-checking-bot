"""Scores must belong to the film being shown, and be today's.

From the digest of 22 Dec 2026: "Paper Tiger" (James Gray, 2026) carried the
details of a 1975 film, "The Debut" those of another film, You Can See
Everything showed 98 while Metacritic said 97, and only some logos linked.
The pages in fixtures/scores were saved on 23 Dec 2026.
"""

import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import cinema_digest.enrich as enrich
from cinema_digest.formatter import format_digest_html, score_urls
from cinema_digest.main import enrichment_notes
from cinema_digest.models import Film, Scores, Screening
from cinema_digest.scraper import combine_sources
from cinema_digest.webapp import serialize_film
from tests.test_enrich import NOT_FOUND, FakeResponse, _omdb

SAVED = Path(__file__).parent / "fixtures" / "scores"
MC = "https://www.metacritic.com/movie/"
RT = "https://www.rottentomatoes.com/m/"
PH = "https://www.picturehouses.com/movie-details/004/HO00018940/paper-tiger"
DAY = datetime(2026, 12, 26, 20, 20, tzinfo=ZoneInfo("Europe/London"))


def saved(name):
    return FakeResponse(200, text=(SAVED / name).read_text())


class Web:
    """Offline web: exact addresses only, 404 for the rest. OMDb answers by year."""

    def __init__(self, pages=None, omdb=None):
        self.pages, self.omdb = pages or {}, omdb or {}

    def get(self, url, params=None, **kwargs):
        if url == enrich.OMDB_API_URL:
            return FakeResponse(200, self.omdb.get(params.get("y"), NOT_FOUND))
        return self.pages.get(url, FakeResponse(404))

    def post(self, url, **kwargs):
        return FakeResponse(404)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(enrich, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(enrich, "_sleep", lambda s: None)
    monkeypatch.setattr(enrich, "_recent_years", lambda: [2026, 2025])


def film(title, url="u", **kwargs):
    return Film(title=title, screenings=[Screening("Ritzy", DAY, url)], **kwargs)


def test_same_title_older_film_is_not_used():
    f = film("Paper Tiger", ph_url=PH)
    web = Web(
        {PH: saved("ph_paper-tiger.html"), MC + "paper-tiger/": saved("mc_paper-tiger.html"),
         MC + "paper-tiger-2026/": saved("mc_paper-tiger-2026.html")},
        {None: _omdb("Paper Tiger", 1975, Director="Ken Annakin", imdbID="tt0073511")},
    )
    enrich.enrich_films([f], "key", session=web)
    assert (f.director, f.year) == ("James Gray", 2026)
    assert (f.scores.metacritic, f.scores.mc_slug) == (82, "paper-tiger-2026")
    assert f.scores.imdb_id is None


def test_omdb_is_asked_for_the_recent_film_too():
    f = film("Paper Tiger", ph_url=PH)
    enrich.enrich_films([f], "key", session=Web(
        {PH: saved("ph_paper-tiger.html")},
        {None: _omdb("Paper Tiger", 1975, Director="Ken Annakin"),
         "2026": _omdb("Paper Tiger", 2026, Director="James Gray", imdbID="tt34385689")},
    ))
    assert f.scores.imdb_id == "tt34385689"


def test_director_outweighs_a_wrong_listed_year():
    f = film("The Debut - Preview", year=2019, director="Jesse Eisenberg")
    enrich.enrich_films([f], "", session=Web({RT + "the_debut_2026": saved("rt_the_debut_2026.html")}))
    assert (f.scores.rotten_tomatoes, f.year) == (92, 2026)


def test_other_directors_film_is_rejected():
    f = film("Disney's Hexed", director="Josie Trinidad, Jason Hand")
    enrich.enrich_films([f], "", session=Web({RT + "hexed": saved("rt_hexed.html")}))
    assert f.scores.rotten_tomatoes is None


@pytest.mark.parametrize("listed_year", [2003, None])
def test_sequel_by_the_same_director_is_rejected(listed_year):
    assert not enrich._is_same_film(
        "The Lord of the Rings: The Return of the King", listed_year,
        "The Lord of the Rings: The Fellowship of the Ring", 2001, "Peter Jackson", "Peter Jackson",
    )


def test_metacritics_own_page_beats_omdbs_copy():
    f = film("You Can See Everything", year=2026)
    enrich.enrich_films([f], "key", session=Web(
        {MC + "you-can-see-everything/": saved("mc_you-can-see-everything.html")},
        {"2026": _omdb("You Can See Everything", 2026, metascore="98")},
    ))
    assert f.scores.metacritic == 97
    assert f.scores.unchecked == []


def test_unreadable_metacritic_keeps_omdbs_copy_and_says_so():
    f = film("You Can See Everything", year=2026)
    enrich.enrich_films([f], "key", session=Web(
        {MC + "you-can-see-everything-2026/": FakeResponse(403)},
        {"2026": _omdb("You Can See Everything", 2026, metascore="98")},
    ))
    assert f.scores.metacritic == 98
    assert any("Metacritic's own page could not be read for You Can See Everything" in n
               for n in enrichment_notes([f], []))


def test_found_scores_expire(monkeypatch):
    def run(score):
        f = film("Fjord", year=2026)
        enrich.enrich_films([f], "key", session=Web(omdb={"2026": _omdb("Fjord", 2026, metascore=score)}))
        return f.scores.metacritic

    assert run("70") == 70
    assert run("78") == 70  # same day: from the cache
    later = time.time() + enrich.CACHE_TTL + 60
    monkeypatch.setattr(enrich.time, "time", lambda: later)
    assert run("78") == 78


def test_same_showing_under_two_titles_is_listed_once():
    link = "https://web.picturehouses.com/order/showtimes/020-82104/seats"
    films, extra, _ = combine_sources(
        [film("Disney's Hexed", link)], [film("Hexed", link, year=2026, director="Jason Hand")]
    )
    assert [(f.title, f.year, f.director) for f in films] == [("Disney's Hexed", 2026, "Jason Hand")]
    assert extra == 0


def test_showing_kept_with_the_title_picturehouse_gives_it():
    link = "https://web.picturehouses.com/order/showtimes/004-75768/seats"
    main = film("The Debut", "https://web.picturehouses.com/order/showtimes/004-9/seats")
    films, _, extra_times = combine_sources([main, film("The Debut - Preview", link)], [film("The Debut", link)])
    assert [len(f.screenings) for f in films] == [1, 1]
    assert extra_times == 0


@pytest.mark.parametrize("scores", [
    None,
    Scores(metacritic=97, imdb=7.9, rotten_tomatoes=96),
    Scores(97, 7.9, 96, "tt45368240", "you-can-see-everything", "you_can_see_everything"),
])
def test_every_logo_is_a_link(scores):
    f = film("You Can See Everything", scores=scores)
    html = format_digest_html([f]).replace("&amp;", "&")
    urls = score_urls(f)
    assert serialize_film(f)["score_urls"] == urls
    for source, name in (("metacritic", "Metacritic"), ("imdb", "IMDb"), ("rotten_tomatoes", "Rotten Tomatoes")):
        anchor = html[html.index(f'<a href="{urls[source]}"'):].split("</a>")[0]
        assert f'alt="{name}"' in anchor


def test_logo_links_to_the_films_own_pages_when_known():
    f = film("You Can See Everything", scores=Scores(
        imdb_id="tt45368240", mc_slug="you-can-see-everything", rt_slug="you_can_see_everything"))
    assert score_urls(f) == {
        "metacritic": MC + "you-can-see-everything/",
        "imdb": "https://www.imdb.com/title/tt45368240/",
        "rotten_tomatoes": RT + "you_can_see_everything",
    }
