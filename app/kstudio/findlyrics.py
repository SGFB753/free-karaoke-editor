"""Looking the lyrics up by the name of the song.

LRCLIB (lrclib.net) is open, fast, and can supply useful line timings. Genius
is also searched through the same public search its web site uses; no account
or API token is required. Results from both are offered so a timed record does
not hide a better version of the words.

Whatever comes back is a suggestion and nothing more. The words are shown for
a person to read before they are used, because a wrong text lays wrong lines
over the whole song.
"""

from __future__ import annotations

import json
import math
import os
import re
import difflib
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import urllib.error
import urllib.parse
import urllib.request
import time
import unicodedata

from . import __version__
from .i18n import tr

BASE = (os.environ.get("KARAOKE_LYRICS_API") or "https://lrclib.net").rstrip("/")
GENIUS_BASE = (os.environ.get("KARAOKE_GENIUS_URL") or "https://genius.com").rstrip("/")
TIMEOUT = int(os.environ.get("KARAOKE_LYRICS_TIMEOUT") or 12)
REQUEST_ATTEMPTS = 2
LRCLIB_ATTEMPTS = 3
LRCLIB_SOURCE = "LRCLIB"
GENIUS_SOURCE = "Genius"
SOURCE = "LRCLIB / Genius"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 Chrome/138.0 Safari/537.36")

# Used only by the words-only choice: remove [00:12.34] without touching text.
LRC_TAG = re.compile(r"^\s*(\[[0-9]{1,3}:[0-9]{2}(?:[.:][0-9]{1,3})?\]\s*)+")


class LyricsError(RuntimeError):
    pass


def _clean_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    return " ".join(re.findall(r"[^\W_]+", value, re.UNICODE))


def title_variants(value: str) -> list[str]:
    """Useful, conservative search spellings for a title from a media page.

    The untouched value stays first.  Every destructive cleanup is merely an
    additional query, so a real title containing punctuation is never lost.
    """
    original = re.sub(r"\s+", " ", (value or "").replace("_", " ")).strip()
    variants = []

    def add(candidate):
        candidate = re.sub(r"\s+", " ", candidate or "").strip(" -–—_|/")
        if candidate and _clean_name(candidate) and candidate not in variants:
            variants.append(candidate)

    add(original)
    add(re.sub(r"\s*(?://+|[|\u2022])\s*.*$", "", original))
    add(re.sub(r"\s*[\[(][^)\]]*[)\]]\s*$", "", original))
    add(re.sub(
        r"\s*(?:[-–—]|//+|[|\u2022])\s*(?:official(?:\s+music)?\s+video|"
        r"official\s+audio|lyrics?|lyric\s+video|visuali[sz]er|clip|\u043a\u043b\u0438\u043f|"
        r"album|\u0430\u043b\u044c\u0431\u043e\u043c|single|\u0441\u0438\u043d\u0433\u043b)\b.*$",
        "", original, flags=re.I))
    # Apply the bracket cleanup to already shortened forms too.
    for candidate in list(variants):
        add(re.sub(r"\s*[\[(][^)\]]*[)\]]\s*$", "", candidate))
    # Media titles often stack upload years and quality labels. Keep the
    # untouched title (including genuinely numeric titles such as 1984).
    for candidate in list(variants):
        cleaned = candidate
        for _ in range(6):
            shorter = re.sub(
                r"(?:\s*[\[(][^)\]]*[)\]]|\s+(?:(?:19|20)\d{2}|"
                r"official(?:\s+music)?\s+(?:video|audio)|lyrics?|"
                r"lyric\s+video|visuali[sz]er|hd|4k|1080p|720p))\s*$",
                "", cleaned, flags=re.I).strip(" -–—_|/")
            if not shorter or shorter == cleaned:
                break
            add(shorter)
            cleaned = shorter
    return variants


def exact_title(wanted: str, got: str) -> bool:
    """Ignore typography, but never remove years or other title words."""
    name = _clean_name(wanted)
    return bool(name) and name == _clean_name(got)


def _without_name_suffix(value: str) -> str:
    """The name before a trailing translation, alias or edition in brackets."""
    return re.sub(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])\s*$", "", value or "").strip()


def title_matches(wanted: str | list[str], got: str) -> bool:
    variants = title_variants(wanted) if isinstance(wanted, str) else wanted
    b = _clean_name(got).replace(" ", "")
    if not b:
        return False
    for variant in variants:
        a = _clean_name(variant).replace(" ", "")
        # Short real titles (ONI, X, 99) require equality, not fuzzy matching.
        # The length guard below is only for approximate/substring matches.
        if a == b:
            return True
        # A translation is metadata, but another word in the actual title
        # names a different song. Four-letter titles must not match an
        # unrelated longer title by containment.
        core = _clean_name(_without_name_suffix(got)).replace(" ", "")
        if a and a == core:
            return True
        if min(len(a), len(core or b)) <= 4:
            continue
        if min(len(a), len(b)) >= 4 and ((a in b or b in a)
                or difflib.SequenceMatcher(None, a, b).ratio() >= 0.68):
            return True
    return False


def _artist_parts(name):
    """A list of normalized artist names from a combined label.

    ``PYROKINESIS, РЭЙДИ`` and ``РЭЙДИ x PYROKINESIS`` are two ways of
    saying the same thing; the individual parts sorted alphabetically give
    a canonical form for comparison.
    """
    # Split on separators before cleaning, because _clean_name removes
    # punctuation (commas) and joins with spaces, losing the split points.
    # Comma/ampersand are punctuation separators; x means “with” only when it
    # is a word of its own. Matching a bare x used to split names such as
    # Xzibit and could make an unrelated result pass the artist filter.
    parts = re.split(r"\s*[,&;+×]\s*|(?:\s+(?:x|х|and|with)\s+)|"
                     r"(?:\s+(?:feat(?:uring)?|ft)\.?\s+)",
                     (name or "").replace("_", " "), flags=re.I)
    return sorted(_clean_name(p) for p in parts if _clean_name(p))


def fallback_queries(track: str, artist: str) -> list[str]:
    """Bounded alternatives, used only when ordinary queries find no match.

    Search each collaborator independently: Genius may index a collaboration
    under only one participant. Do not generate factorial artist permutations.
    """
    titles = title_variants(track)
    if not titles:
        return []
    queries = []
    for title in (titles[-1], titles[0]):
        for name in _artist_parts(artist)[:4]:
            query = f"{name} {_clean_name(title)}".strip()
            if query not in queries:
                queries.append(query)
    return queries


def artist_matches(wanted: str, got: str) -> bool:
    """Whether two artist labels plausibly name the same act.

    Video metadata often says ``MickeyMouse`` while a lyrics site says
    ``MickeyMouse (RUS)``; spaces, punctuation and such suffixes must not turn
    that into a mismatch.  Two artists listed in a different order --
    ``PYROKINESIS, РЭЙДИ`` vs ``РЭЙДИ x PYROKINESIS`` -- are the same act.
    A completely different act with the same song title must not be offered
    as if it were the requested recording.
    """
    if not _clean_name(wanted):
        return True
    if not _clean_name(got):
        return False
    # Exact short artist names remain exact when Genius appends their Latin
    # alias or region. Fuzzy ratios alone reject e.g. a three-letter name
    # repeated in another alphabet inside parentheses.
    base_wanted = _clean_name(_without_name_suffix(wanted))
    base_got = _clean_name(_without_name_suffix(got))
    if base_wanted and base_wanted == base_got:
        return True
    a = _clean_name(wanted).replace(" ", "")
    b = _clean_name(got).replace(" ", "")
    if min(len(a), len(b)) >= 4 and (a in b or b in a):
        return True
    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.68:
        return True
    # The same set of artists in a different order is the same act.
    # Split on separators BEFORE cleaning, because _clean_name removes
    # punctuation (commas) and joins with spaces, losing the split points.
    wp, gp = _artist_parts(wanted), _artist_parts(got)
    if wp and gp and wp == gp:
        return True
    # Genius exposes only ``primary_artist`` in its search result even when
    # the page and URL credit several performers.  A requested collaboration
    # must therefore accept a primary artist which matches one of its named
    # participants.  This remains deliberately component-to-component: a
    # random artist with the same song title still does not pass.
    for want_part in wp:
        for got_part in gp:
            a = want_part.replace(" ", "")
            b = got_part.replace(" ", "")
            if min(len(a), len(b)) >= 4 and (a in b or b in a):
                return True
            if min(len(a), len(b)) >= 4 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.68:
                return True
    return False


def timed(item: dict, every: int = 4, gap: float = 4.0) -> str:
    """The found record exactly as timed by its lyrics library.

    The UI deliberately offers two different actions for a synced result:
    “with timing” and “words only”.  The former must therefore keep every LRC
    timestamp.  Turning a fully timed record into sparse alignment pegs made
    Whisper move even the first timestamp (18.16 became 17.14 in a real
    project), despite the person explicitly choosing the library's timing.

    ``every`` and ``gap`` remain accepted for compatibility with callers from
    older releases; sparsifying is now solely the job of the words-only path.
    """
    synced = (item.get("syncedLyrics") or "").strip()
    return synced


def plain(item: dict) -> str:
    """The words of a found record, timed or not."""
    text = (item.get("plainLyrics") or "").strip()
    if text:
        return text
    synced = (item.get("syncedLyrics") or "").strip()
    if not synced:
        return ""
    lines = [LRC_TAG.sub("", ln).strip() for ln in synced.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _ask(path: str, params: dict) -> list:
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        # LRCLIB asks callers to name themselves, and it is only fair.
        "User-Agent": f"KaraokeStudio/{__version__} (open source karaoke maker)",
    })
    for attempt in range(LRCLIB_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            if attempt + 1 < LRCLIB_ATTEMPTS and e.code in (408, 425, 429, 500, 502, 503, 504):
                delay = 1.0 * 2 ** attempt
                try:
                    retry_after = float(e.headers.get("Retry-After", "0")) if e.headers else 0
                    if math.isfinite(retry_after):
                        delay = max(delay, min(5.0, retry_after))
                except (TypeError, ValueError):
                    pass
                e.close()
                time.sleep(delay)
                continue
            raise LyricsError(tr(f"{LRCLIB_SOURCE} answered with {e.code}",
                                 f"{LRCLIB_SOURCE} ответил кодом {e.code}"))
        except (urllib.error.URLError, OSError) as e:
            if attempt + 1 < LRCLIB_ATTEMPTS:
                time.sleep(1.0 * 2 ** attempt)
                continue
            raise LyricsError(tr(f"could not reach {LRCLIB_SOURCE}: {e.reason if hasattr(e, 'reason') else e}",
                                 f"не достучаться до {LRCLIB_SOURCE}: {e.reason if hasattr(e, 'reason') else e}"))
        except ValueError:
            raise LyricsError(tr(f"{LRCLIB_SOURCE} answered with something that is not a list of songs",
                                 f"{LRCLIB_SOURCE} ответил не списком песен"))
    return data if isinstance(data, list) else [data]


def _search_lrclib(track: str, artist: str, duration: float, limit: int) -> list:
    """Songs whose words might be the ones. Nearest length first.

    A record with no words in it is dropped: it would look like a suggestion
    and then turn out to be empty.
    """
    track = (track or "").strip()
    if not track:
        raise LyricsError(tr("There is no song name to look for.",
                             "Нет названия песни, по которому искать."))
    variants = title_variants(track)
    found, seen_queries = [], set()
    for title in variants:
        queries = [{"track_name": title, **({"artist_name": artist.strip()}
                                            if artist.strip() else {})}]
        if artist.strip():
            queries.append({"q": f"{artist.strip()} {title}"})
        queries.append({"q": title})
        for params in queries:
            key = tuple(sorted(params.items()))
            if key in seen_queries:
                continue
            seen_queries.add(key)
            found.extend(_ask("/api/search", params))
    out = []
    seen_records = set()
    if artist.strip() and not any(
            plain(item) and artist_matches(artist, item.get("artistName") or "")
            and title_matches(variants, item.get("trackName") or "") for item in found):
        for query in fallback_queries(track, artist):
            key = (("q", query),)
            if key not in seen_queries:
                seen_queries.add(key)
                found.extend(_ask("/api/search", {"q": query}))
    for item in found:
        words = plain(item)
        if not words:
            continue
        found_artist = item.get("artistName") or ""
        if artist.strip() and not artist_matches(artist, found_artist):
            continue
        if not title_matches(variants, item.get("trackName") or ""):
            continue
        record_key = (item.get("trackName"), found_artist, item.get("duration"), words)
        if record_key in seen_records:
            continue
        seen_records.add(record_key)
        # The same words with the library's complete line times, when it has
        # them: the window offers that and words-only as separate choices.
        timed_text = timed(item)
        out.append({"source": LRCLIB_SOURCE,
                    "title": item.get("trackName") or track,
                    "artist": found_artist,
                    "duration": item.get("duration") or 0,
                    "lines": len([ln for ln in words.splitlines() if ln.strip()]),
                    "text": words,
                    "timed": bool(timed_text),
                    "textTimed": timed_text})
    # Exact original title wins before duration and before truncating results.
    # A year may be a genuine part of the name, not upload metadata.
    out.sort(key=lambda x: (not exact_title(track, x["title"]),
                           abs((x["duration"] or 0) - duration) if duration else 0))
    return out[:limit]


class _GeniusPage(HTMLParser):
    """Text inside Genius' stable data-lyrics-container elements."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.depth and attrs.get("data-lyrics-container") == "true":
            if self.parts and self.parts[-1] != "\n":
                self.parts.append("\n")
            self.depth = 1
            return
        if self.depth:
            if tag == "br":
                self.parts.append("\n")
                return
            if tag not in ("img", "input", "meta", "link", "hr"):
                self.depth += 1
            if tag in ("p", "div"):
                self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if self.depth and tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag in ("p", "div") and self.parts and self.parts[-1] != "\n":
            self.parts.append("\n")
        self.depth -= 1

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)

    def text(self) -> str:
        text = "".join(self.parts).replace("\r", "")
        text = text.replace("\u00a0", " ").replace("\u2005", " ")
        text = re.sub(r"\n[ \t]+", "\n", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        # Genius places its small “Embed” control at the end of the container.
        text = re.sub(r"\s*\d*Embed\s*$", "", text, flags=re.I).strip()
        lines = text.splitlines()
        sections = [i for i, line in enumerate(lines)
                    if re.match(r"^\s*\[[^\]]+\]\s*$", line)]
        if sections:
            start = sections[0]
            # “[Текст песни «…»]” is a page caption, not a sung section. The
            # actual [Куплет]/[Verse] immediately after it is the useful start.
            caption = lines[start].strip("[] ").casefold()
            if ("текст песни" in caption or caption.endswith(" lyrics")) \
                    and len(sections) > 1:
                start = sections[1]
            text = "\n".join(lines[start:]).strip()
        else:
            # Some pages are one continuous verse with no [Verse] headings.
            # Their small page title is still present before the first word.
            heading = next((i for i, line in enumerate(lines[:8])
                            if re.search(r"\bLyrics\s*$", line, re.I)), None)
            if heading is not None and heading + 1 < len(lines):
                text = "\n".join(lines[heading + 1:]).strip()
        return text


def _genius_get(url: str, accept: str) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": WEB_UA,
        "Accept": accept,
        "Referer": GENIUS_BASE + "/",
    })
    for attempt in range(REQUEST_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return b""
            if attempt + 1 < REQUEST_ATTEMPTS and e.code in (408, 425, 429, 500, 502, 503, 504):
                time.sleep(0.25)
                continue
            raise LyricsError(tr(f"{GENIUS_SOURCE} answered with {e.code}",
                                 f"{GENIUS_SOURCE} ответил кодом {e.code}"))
        except (urllib.error.URLError, OSError) as e:
            if attempt + 1 < REQUEST_ATTEMPTS:
                time.sleep(0.25)
                continue
            why = e.reason if hasattr(e, "reason") else e
            raise LyricsError(tr(f"could not reach {GENIUS_SOURCE}: {why}",
                                 f"не достучаться до {GENIUS_SOURCE}: {why}"))


def genius_page(url: str) -> str:
    raw = _genius_get(url, "text/html,application/xhtml+xml")
    if not raw:
        return ""
    parser = _GeniusPage()
    parser.feed(raw.decode("utf-8", errors="replace"))
    return parser.text()


def search_genius(track: str, artist: str = "", limit: int = 5) -> list:
    candidates, seen = [], set()
    variants = title_variants(track)
    queries = []
    for title in variants:
        # Genius search is surprisingly sensitive to collaboration spelling:
        # “A X B title” can return nothing while the title alone finds the
        # exact page. Query both forms, then apply the artist filter below.
        # The title-only fallback therefore cannot admit a namesake by an
        # unrelated performer.
        for query in (" ".join(x for x in (artist.strip(), title) if x), title):
            if query and query not in queries:
                queries.append(query)
    ordinary_count = len(queries)
    queries.extend(q for q in fallback_queries(track, artist) if q not in queries)
    for index, query in enumerate(queries):
        if index >= ordinary_count and any(
                title_matches(variants, item.get("title") or "")
                and artist_matches(artist, (item.get("primary_artist") or {}).get("name", ""))
                for item in candidates):
            break
        url = GENIUS_BASE + "/api/search/multi?" + urllib.parse.urlencode({"q": query})
        raw = _genius_get(url, "application/json, text/plain, */*")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            sections = payload.get("response", {}).get("sections", [])
        except (ValueError, AttributeError):
            raise LyricsError(tr("Genius answered with invalid search results",
                                 "Genius ответил непонятными результатами поиска"))
        for section in sections:
            for hit in section.get("hits", []) if isinstance(section, dict) else []:
                item = hit.get("result", {}) if isinstance(hit, dict) else {}
                page = item.get("url") or ""
                if (hit.get("type") != "song" or not page or page in seen
                        or not page.startswith(GENIUS_BASE + "/")):
                    continue
                seen.add(page)
                candidates.append(item)

    wanted_title, wanted_artist = _clean_name(track), _clean_name(artist)

    def relevance(item: dict):
        primary = item.get("primary_artist") or {}
        got_artist = _clean_name(primary.get("name") if isinstance(primary, dict) else "")
        got_title = _clean_name(item.get("title") or "")
        artist_score = (difflib.SequenceMatcher(None, wanted_artist, got_artist).ratio()
                        if wanted_artist and got_artist else 0.0)
        title_score = difflib.SequenceMatcher(None, wanted_title, got_title).ratio()
        exact_artist = bool(wanted_artist and
                            (wanted_artist in got_artist or got_artist in wanted_artist))
        unwanted_cover = "cover" in got_title and "cover" not in wanted_title
        return (exact_title(track, item.get("title") or ""),
                1 if exact_artist else 0, artist_score,
                0 if unwanted_cover else 1, title_score)

    candidates.sort(key=relevance, reverse=True)
    # A title-only fallback returns the artist's other songs as well. Keep the
    # translated/suffixed spelling of the requested title, but never offer a
    # different song merely because its performer is correct.
    def same_title(item: dict) -> bool:
        return title_matches(variants, item.get("title") or "")

    candidates = [item for item in candidates if same_title(item)]
    if artist.strip():
        candidates = [item for item in candidates
                      if artist_matches(
                          artist,
                          ((item.get("primary_artist") or {}).get("name", "")
                           if isinstance(item.get("primary_artist") or {}, dict)
                           else ""))]

    out = []
    page_errors = []
    for item in candidates[:max(limit * 2, limit)]:
        try:
            words = genius_page(item.get("url") or "")
        except LyricsError as e:
            page_errors.append(e)
            continue
        if not words:
            continue
        primary = item.get("primary_artist") or {}
        artist_name = (primary.get("name") if isinstance(primary, dict) else "") or ""
        out.append({"source": GENIUS_SOURCE,
                    "title": item.get("title") or track,
                    "artist": artist_name,
                    "duration": 0,
                    "lines": len([ln for ln in words.splitlines() if ln.strip()]),
                    "text": words,
                    "timed": False,
                    "textTimed": ""})
        if len(out) >= limit:
            break
    if not out and candidates and page_errors:
        raise page_errors[0]
    return out


def search(track: str, artist: str = "", duration: float = 0, limit: int = 5) -> list:
    """Offer both LRCLIB and Genius instead of hiding one successful source.

    LRCLIB's timings are useful, but its words are not necessarily the version
    a person wants to sing. Genius is therefore a genuine alternative, not
    merely an error fallback. The independent requests run together so showing
    both choices does not make the dialog wait for them one after another.
    """
    track = (track or "").strip()
    if not track:
        raise LyricsError(tr("There is no song name to look for.",
                             "Нет названия песни, по которому искать."))
    errors = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = (
            pool.submit(_search_lrclib, track, artist, duration, limit),
            pool.submit(search_genius, track, artist, limit),
        )
        found = []
        for job in jobs:                         # LRCLIB stays first on screen
            try:
                found.extend(job.result())
            except LyricsError as e:
                errors.append(e)
    if found:
        # Stable sort retains source/duration ordering within each group, but
        # an exact Genius title must also precede a shortened LRCLIB result.
        found.sort(key=lambda item: not exact_title(track, item["title"]))
        return found
    if errors:
        raise LyricsError("; ".join(str(e) for e in errors))
    return []
