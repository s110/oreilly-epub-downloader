"""O'Reilly API client for fetching book content."""

import json
import math
import os
import posixpath
import random
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import SplitResult, quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
)

from .cookie_auth import Session
from .epub import FOREIGN
from .models import (
    COVER_PAGE_WITHIN,
    Asset,
    Book,
    BookMetadata,
    Chapter,
    TocEntry,
    quote_path,
)

console = Console(emoji=False)  # ":100:" in a title is text

# OREILLY_DL_BASE_URL points the client at another server (the E2E suite runs
# it against a local fake of the API). Unset in normal use.
PUBLIC_SITE = "https://learning.oreilly.com/"
SITE = os.environ.get("OREILLY_DL_BASE_URL", "").rstrip("/") + "/"
if SITE == "/":
    SITE = PUBLIC_SITE
API_BASE = f"{SITE}api/v2/"
OREILLY_HOSTS = {"learning.oreilly.com", "www.oreilly.com", "oreilly.com", urlsplit(SITE).netloc}
SITE_HOST = (urlsplit(SITE).hostname or "").lower()
SITE_SCHEME = urlsplit(SITE).scheme.lower()


def _sends_cookies(url: httpx.URL) -> bool:
    """The session cookies go to oreilly.com, its subdomains and the host of
    OREILLY_DL_BASE_URL only; never to another host, even when a URL from the
    API (a cover, a redirect) points there. Nor in the clear: an http:// URL
    gets them once it redirects to https://, unless OREILLY_DL_BASE_URL itself
    is http://."""
    host = url.host.lower()
    if host == SITE_HOST:
        return url.scheme in ("https", SITE_SCHEME)
    return url.scheme == "https" and (host == "oreilly.com" or host.endswith(".oreilly.com"))


# Files of the original EPUB that are not copied as assets: chapters are fetched
# through the chapters API and the package/NCX files are regenerated on write.
HTML_TYPES = {"text/html", "application/xhtml+xml"}
PACKAGE_TYPES = {"application/oebps-package+xml", "application/x-dtbncx+xml"}


# Retries for transient failures. A request is tried at most MAX_ATTEMPTS
# times, waiting BACKOFF_SECONDS * 2**n (with jitter) between tries, or what
# the server's Retry-After asks for. A Retry-After above MAX_RETRY_AFTER is not
# waited for: the request fails right away. Worst case per request is
# MAX_ATTEMPTS timeouts plus (MAX_ATTEMPTS - 1) * MAX_RETRY_AFTER seconds.
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 1.0
MAX_RETRY_AFTER = 30.0
# 408 and 429 are the only client errors worth repeating; 501 and 505 are not
# transient.
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
# Timeouts, refused or reset connections, and servers that hang up mid-response.
# Proxy, URL and TLS-configuration errors are not retried.
RETRY_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
# Files in a row that may fail like that, after their retries, before the whole
# download stops: by then the connection dropped or O'Reilly refuses to serve
# more, and going on would write a book with most of it missing.
MAX_FAILED_IN_A_ROW = 3


class AuthError(Exception):
    """O'Reilly rejected the session: the cookies expired or are not valid.

    Deliberately not an httpx.HTTPError or ValueError, which several fetches
    catch to carry on without optional data; an expired session has to stop
    the download.
    """


class OutageError(Exception):
    """Several files in a row could not be downloaded: it is not about one file.

    Like AuthError, not one of the errors the fetches catch to carry on.
    """


def describe_error(e: Exception) -> str:
    """What went wrong with a request, in one line and without its URL."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code} {e.response.reason_phrase}".strip()
    if isinstance(e, httpx.TimeoutException):
        return "the server took too long to answer"
    if isinstance(e, json.JSONDecodeError):
        return "the answer is not valid JSON"
    return str(e) or type(e).__name__


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds the server asked to wait (Retry-After as seconds or HTTP date)."""
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def human_delay(min_ms: int = 300, max_ms: int = 1500) -> None:
    """Add a random human-like delay between requests."""
    time.sleep(random.randint(min_ms, max_ms) / 1000)


def _book_urn(book_id: str) -> str:
    return f"urn:orm:book:{book_id}"


def _item_path(item: dict) -> str:
    """Path of a chapter/TOC item inside the original EPUB (e.g. "ch01.html")."""
    reference_id = item.get("reference_id") or ""
    if "-/" in reference_id:
        return reference_id.split("-/", 1)[1]
    ourn = item.get("ourn") or ""
    if ":chapter:" in ourn:
        return ourn.split(":chapter:", 1)[1]
    return item.get("full_path") or ""


# Characters XML does not allow, not even escaped. One in a title would make
# ebooklib fail on the whole book; one in a page, an EPUB that readers reject.
NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", NOT_XML.sub("", text)).strip()


# Elements whose boundaries separate words even when the markup has no
# whitespace between them. Inline tags (em, a, code...) do not: in
# "<em>trees</em>." the period belongs to the same word.
BLOCK_TAGS = [
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "ol", "p", "pre", "section", "table", "td", "th",
    "tr", "ul",
]


def _inline_text(tag) -> str:
    """Text of `tag` with whitespace collapsed, spacing only at block boundaries.

    `get_text(" ")` also puts a space at every inline tag boundary, which turns
    "<em>trees</em>." into "trees .".
    """
    for block in tag.find_all(BLOCK_TAGS):
        block.insert_before(" ")
        block.insert_after(" ")
    return _collapse(tag.get_text())


def _html_to_text(html: str) -> str:
    """Flatten the catalogue's HTML description into plain paragraphs."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    # Cut at every block boundary, so that a heading or text outside any <p>
    # is kept too. NOT_XML characters never reach the output: one is the mark.
    for block in soup.find_all([t for t in BLOCK_TAGS if t != "br"]):
        block.insert_before("\x00")
        block.insert_after("\x00")
    for br in soup.find_all("br"):
        br.replace_with(" ")
    paragraphs = (_collapse(part) for part in soup.get_text().split("\x00"))
    return "\n\n".join(p for p in paragraphs if p)


def _localize_css(css: str) -> str:
    """Undo the web reader's rewrite of the publisher stylesheet.

    The reader scopes every rule under `#sbo-rt-content` and replaces `body`
    with `div` (which also mangles `tbody`); it drops the `@font-face` rules,
    which are regenerated in `_font_faces`.
    """
    css = re.sub(r"#sbo-rt-content(?=\s*[{,])", "body", css)
    css = re.sub(r"#sbo-rt-content\s*>?\s*", "", css)
    return re.sub(r"(?<![\w.#-])tdiv(?![\w-])", "tbody", css)


# Family names O'Reilly's stylesheet uses for the fonts it ships.
FONT_FAMILIES = {
    "UbuntuMono-Regular": ("Ubuntu Mono", "normal", "normal"),
    "UbuntuMono-Bold": ("Ubuntu Mono Bold", "bold", "normal"),
    "UbuntuMono-Italic": ("Ubuntu Mono Ital", "normal", "italic"),
    "UbuntuMono-BoldItalic": ("Ubuntu Mono BoldItal", "bold", "italic"),
    "DejaVuSerif": ("DejaVu Serif", "normal", "normal"),
    "DejaVuSans-Bold": ("DejaVu Sans", "bold", "normal"),
}
FONT_EXTENSIONS = (".otf", ".ttf", ".woff", ".woff2")


def _is_font(asset: Asset) -> bool:
    return asset.media_type.startswith("font/") or asset.path.lower().endswith(FONT_EXTENSIONS)


def _font_faces(fonts: list[Asset], css_path: str) -> str:
    """`@font-face` rules for the shipped fonts, relative to the stylesheet."""
    rules = []
    for font in fonts:
        stem = PurePosixPath(font.path).stem
        family, weight, style = FONT_FAMILIES.get(stem) or (
            re.sub(r"[-_]", " ", stem),
            "bold" if "bold" in stem.lower() else "normal",
            "italic" if re.search(r"ital|oblique", stem, re.I) else "normal",
        )
        url = posixpath.relpath(font.path, posixpath.dirname(css_path) or ".")
        rules.append(
            f'@font-face{{font-family:"{family}";font-weight:{weight};'
            f'font-style:{style};src:url("{quote_path(url)}")}}'
        )
    return "\n" + "\n".join(rules) + "\n"


# Attributes that can point at another file of the book.
REF_ATTRS = ("src", "href", "poster", "xlink:href", "data")
REF_IN_TEXT = re.compile(rf"""\b(?:{"|".join(REF_ATTRS)})=(?:"([^"]*)"|'([^']*)')""")

# Usual prefixes of formulas and drawings in XHTML ("<m:math>").
PREFIXES = {"m": FOREIGN["math"], "mml": FOREIGN["math"], "svg": FOREIGN["svg"]}


def _split_ref(ref: str) -> SplitResult | None:
    """urlsplit(), or None for what is not a URL: technical books link to
    placeholders such as "http://[your-domain]/", which urlsplit() rejects."""
    try:
        return urlsplit(ref)
    except ValueError:
        return None


def _is_relative_ref(ref: str) -> bool:
    """True for a path relative to the document ("../images/a.png#x")."""
    return bool(
        ref
        and not ref.startswith(("#", "/", "?"))
        and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", ref)
    )


def _walk(entries: list[TocEntry]) -> Iterator[TocEntry]:
    for entry in entries:
        yield entry
        yield from _walk(entry.children)


class OreillyClient:
    """Client for interacting with O'Reilly Learning API."""

    def __init__(self, session: Session):
        self.session = session
        self._failed_in_a_row = 0
        cookie_header = session.get_cookie_header()

        def cookies_for_oreilly_only(request: httpx.Request) -> None:
            # Runs for every request, redirect hops included. It replaces any
            # header built from Set-Cookie responses, so the session is always
            # the cookies.json one, as a single header.
            if _sends_cookies(request.url):
                request.headers["Cookie"] = cookie_header
            else:
                request.headers.pop("Cookie", None)

        self.http = httpx.Client(
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/html, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": SITE,
            },
            event_hooks={"request": [cookies_for_oreilly_only]},
            follow_redirects=True,
            timeout=30.0,
        )

    def get_book(self, book_id: str) -> Book:
        """Fetch a complete book: metadata, nested TOC, chapters and assets."""
        console.print(f"[bold]Fetching book:[/] {escape(book_id)}")

        metadata = self._get_metadata(book_id)
        console.print(f"[green]Found:[/] {escape(str(metadata))}")

        chapters = self._get_chapters(book_id)
        toc = self._get_toc(book_id, chapters)
        console.print(
            f"[green]Found[/] {len(chapters)} documents, "
            f"{sum(1 for _ in _walk(toc))} table-of-contents entries"
        )

        assets, failed = self._fetch_assets(book_id, chapters)
        console.print(f"[green]Downloaded[/] {len(assets)} assets")

        missing = self._fetch_chapters(book_id, chapters, assets, failed)
        if missing:
            self._fetch_missing_assets(book_id, missing, assets)
        self._drop_dangling_refs(chapters, assets)
        self._read_front_matter(metadata, chapters)
        cover = self._pick_cover(chapters, assets, metadata)

        return Book(metadata=metadata, chapters=chapters, assets=assets, toc=toc, cover=cover)

    # ------------------------------------------------------------------ HTTP

    def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        return self._request("GET", url, params=params)

    def _request(
        self,
        method: str,
        url: str,
        params: dict | None = None,
        json: Any = None,
        http: httpx.Client | None = None,
    ) -> httpx.Response:
        """Request with bounded retries on transient failures (see MAX_ATTEMPTS).

        Returns the last response without raising for its status, so callers
        handle a 404 or an exhausted 5xx as before; a transport error that is
        still failing on the last attempt is raised. A 401 from O'Reilly raises
        AuthError at once, wherever it happens, instead of producing a book
        with holes. `http` selects another client (one without the O'Reilly
        cookies, for third-party hosts).
        """
        http = http or self.http
        for attempt in range(1, MAX_ATTEMPTS + 1):
            last = attempt == MAX_ATTEMPTS
            try:
                response = http.request(method, url, params=params, json=json)
            except RETRY_ERRORS as e:
                if last:
                    raise
                wait, reason = None, type(e).__name__
            else:
                if (
                    response.status_code == 401
                    and urlsplit(str(response.url)).netloc in OREILLY_HOSTS
                ):
                    raise AuthError(
                        "O'Reilly answered 401 Unauthorized: the session cookies "
                        "have expired or are not valid."
                    )
                if response.status_code not in RETRY_STATUSES or last:
                    return response
                wait, reason = _retry_after(response), f"HTTP {response.status_code}"
                if wait is not None and wait > MAX_RETRY_AFTER:
                    return response
            if wait is None:
                wait = BACKOFF_SECONDS * 2 ** (attempt - 1) * random.uniform(0.75, 1.25)
            name = PurePosixPath(urlsplit(url).path).name or url
            console.print(
                f"[dim]{escape(reason)} on {escape(name)}, retrying in {wait:.1f} s[/]"
            )
            time.sleep(wait)
        raise AssertionError("unreachable")

    def _get_json(self, url: str, params: dict | None = None) -> Any:
        response = self._get(url, params=params)
        response.raise_for_status()
        return response.json()

    def _paginate(self, url: str, params: dict | None = None) -> Iterator[dict]:
        """Yield the results of a paginated API listing."""
        while url:
            data = self._get_json(url, params=params)
            params = None
            if isinstance(data, list):
                yield from data
                return
            yield from data.get("results", [])
            url = data.get("next")
            if url:
                human_delay(200, 500)

    @staticmethod
    def _progress() -> Progress:
        return Progress(
            SpinnerColumn(),
            TextColumn("{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            console=console,
            transient=True,
        )

    def _leave_out(self, name: str, error: Exception, page: bool = False) -> None:
        """Warn that a file will be missing from the book, or stop the download
        when it is one of MAX_FAILED_IN_A_ROW that failed for a passing reason.

        A 500 only counts for a page: one image that breaks the server answers
        that every time, and the book is still worth having without it.
        """
        reason = describe_error(error)
        console.print(f"[yellow]Warning: failed to fetch {escape(name)}: {escape(reason)}[/]")
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            passing = status in RETRY_STATUSES and (page or status != 500)
            if status == 404:  # an answer about that file: the server is there
                self._failed_in_a_row = 0
        else:
            passing = isinstance(error, RETRY_ERRORS)
        if not passing:
            return
        self._failed_in_a_row += 1
        if self._failed_in_a_row >= MAX_FAILED_IN_A_ROW:
            raise OutageError(
                f"{self._failed_in_a_row} downloads in a row failed (the last one: "
                f"{reason.rstrip('.')}). The connection dropped or O'Reilly is not serving "
                "more for now. Nothing was written, because the book would be incomplete: "
                "wait a while and run the command again."
            )

    # -------------------------------------------------------------- metadata

    def _get_metadata(self, book_id: str) -> BookMetadata:
        """Combine the EPUB record with the catalogue entry (authors, publisher, topics)."""
        response = self._get(f"{API_BASE}epubs/{_book_urn(book_id)}/")
        if response.status_code == 404:
            raise ValueError(f"Book not found: {book_id}")
        response.raise_for_status()
        info = response.json()

        catalog = self._get_catalog_entry(book_id)
        authors = list(catalog.get("authors") or [])
        publisher = next(iter(catalog.get("publishers") or []), "")
        if not authors or not publisher:
            page_authors, page_publisher = self._scrape_book_page(book_id)
            authors = authors or page_authors
            publisher = publisher or page_publisher

        description = catalog.get("description") or (info.get("descriptions") or {}).get(
            "text/html", ""
        )
        published = info.get("publication_date") or catalog.get("issued") or ""

        return BookMetadata(
            id=book_id,
            title=_collapse(info.get("title") or catalog.get("title") or f"Book {book_id}"),
            authors=authors,
            publisher=publisher,
            description=_html_to_text(description),
            isbn=info.get("isbn") or catalog.get("isbn") or "",
            language=info.get("language") or catalog.get("language") or "en",
            published=published[:10],
            subjects=[t["name"] for t in catalog.get("topics_payload") or [] if t.get("name")],
            cover_url=catalog.get("cover_url") or "",
        )

    def _get_catalog_entry(self, book_id: str) -> dict:
        """Search result for the book; it carries what the EPUB record lacks."""
        try:
            data = self._get_json(f"{API_BASE}search/", params={"query": book_id, "limit": 5})
        except (httpx.HTTPError, ValueError):
            return {}
        for result in data.get("results", []):
            if result.get("archive_id") == book_id:
                return result
        return {}

    def _scrape_book_page(self, book_id: str) -> tuple[list[str], str]:
        """Fallback: authors and publisher from the book page's Open Graph tags."""
        try:
            response = self._get(f"{SITE}library/view/-/{book_id}/")
            response.raise_for_status()
        except httpx.HTTPError:
            return [], ""
        soup = BeautifulSoup(response.text, "lxml")
        authors = [
            m["content"] for m in soup.find_all("meta", property="og:book:author") if m.get("content")
        ]
        publisher_tag = soup.find("meta", attrs={"name": "publisher"})
        publisher = publisher_tag["content"] if publisher_tag and publisher_tag.get("content") else ""
        return authors, publisher

    def _read_front_matter(self, metadata: BookMetadata, chapters: list[Chapter]) -> None:
        """Fill subtitle, rights and publisher from the title and copyright pages."""
        for chapter in chapters[:6]:
            if not chapter.html:
                continue
            soup = BeautifulSoup(chapter.html, "lxml")
            if not metadata.subtitle and (tag := soup.select_one("p.subtitle")):
                metadata.subtitle = _inline_text(tag)
            if not metadata.rights and (tag := soup.select_one("p.copyright")):
                metadata.rights = _inline_text(tag)
            if not metadata.publisher and (tag := soup.select_one("span.publishername")):
                metadata.publisher = _inline_text(tag)
            if not metadata.authors and (tag := soup.select_one("p.author")):
                byline = re.sub(r"^by\s+", "", _inline_text(tag), flags=re.I)
                metadata.authors = [a for a in re.split(r",\s*|\s+and\s+", byline) if a]

    # --------------------------------------------------------------- content

    def _get_chapters(self, book_id: str) -> list[Chapter]:
        """Reading-order list of content documents."""
        console.print("[dim]Fetching table of contents...[/]")
        items = self._paginate(
            f"{API_BASE}epub-chapters/",
            params={"epub_identifier": _book_urn(book_id), "limit": 100},
        )

        chapters: list[Chapter] = []
        seen: set[str] = set()
        for item in items:
            path = _item_path(item)
            if not path or path in seen or not item.get("content_url"):
                continue
            seen.add(path)
            title = _collapse(item.get("title") or "") or PurePosixPath(path).stem
            chapters.append(
                Chapter(
                    path=path,
                    title=title,
                    content_url=item["content_url"],
                    order=len(chapters),
                )
            )

        if not chapters:
            raise ValueError(
                f"No chapters found for {book_id}. "
                "Your cookies may have expired or the book is not in your subscription."
            )
        return chapters

    def _get_toc(self, book_id: str, chapters: list[Chapter]) -> list[TocEntry]:
        """Nested table of contents; falls back to one entry per document."""
        try:
            data = self._get_json(f"{API_BASE}epubs/{_book_urn(book_id)}/table-of-contents/")
        except (httpx.HTTPError, ValueError):
            data = []
        nodes = data if isinstance(data, list) else data.get("results", [])

        known = {c.path for c in chapters}

        def build(node: dict) -> list[TocEntry]:
            """The node as an entry, or its children when it has no title or its
            document is not in the book (a part without a page of its own)."""
            children = [e for child in node.get("children") or [] for e in build(child)]
            title, path = _collapse(node.get("title") or ""), _item_path(node)
            if not title or path not in known:
                return children
            fragment = node.get("fragment") or ""
            return [TocEntry(title=title, path=path, fragment=fragment, children=children)]

        entries = [entry for node in nodes for entry in build(node)]
        if not entries:
            entries = [TocEntry(title=c.title, path=c.path) for c in chapters]
        return entries

    def _fetch_assets(
        self, book_id: str, chapters: list[Chapter]
    ) -> tuple[list[Asset], set[str]]:
        """Download every non-HTML file of the book (images, CSS, fonts) at its original path.

        Returns the files and the paths of those that could not be downloaded.
        """
        files = self._paginate(
            f"{API_BASE}epubs/{_book_urn(book_id)}/files/", params={"limit": 500}
        )
        chapter_paths = {c.path for c in chapters}
        wanted: dict[str, dict] = {}
        for file in files:
            path = file.get("full_path")
            if (
                path
                and path not in chapter_paths
                and path not in wanted
                and file.get("media_type") not in HTML_TYPES | PACKAGE_TYPES
            ):
                wanted[path] = file
        wanted = list(wanted.values())

        assets: list[Asset] = []
        failed: set[str] = set()
        with self._progress() as progress:
            task = progress.add_task("Assets", total=len(wanted))
            for file in wanted:
                name = file.get("filename") or file["full_path"]
                progress.update(task, description=f"Assets: {escape(name[:40])}")
                human_delay(100, 300)
                try:
                    response = self._get(file["url"])
                    response.raise_for_status()
                except httpx.HTTPError as e:
                    self._leave_out(name, e)
                    failed.add(file["full_path"])
                    progress.advance(task)
                    continue
                self._failed_in_a_row = 0

                media_type = file.get("media_type") or response.headers.get(
                    "content-type", "application/octet-stream"
                ).split(";")[0]
                data = response.content
                if media_type == "text/css":
                    data = _localize_css(response.text).encode("utf-8")

                assets.append(Asset(path=file["full_path"], media_type=media_type, data=data))
                progress.advance(task)

        fonts = [a for a in assets if _is_font(a)]
        for stylesheet in (a for a in assets if a.media_type == "text/css"):
            if fonts and b"@font-face" not in stylesheet.data:
                stylesheet.data += _font_faces(fonts, stylesheet.path).encode("utf-8")
        return assets, failed

    def _fetch_chapters(
        self,
        book_id: str,
        chapters: list[Chapter],
        assets: list[Asset],
        failed: set[str],
    ) -> set[str]:
        """Fetch and clean the HTML of every document with human-like pacing.

        Returns the in-book file paths referenced by the chapters that are not
        among the downloaded assets (the file listing occasionally omits some).
        `failed` are the listed files that could not be downloaded.
        """
        chapter_paths = {c.path for c in chapters}
        asset_paths = {a.path for a in assets}
        missing: set[str] = set()

        with self._progress() as progress:
            task = progress.add_task("Chapters", total=len(chapters))
            for i, chapter in enumerate(chapters):
                progress.update(task, description=f"Chapters: {escape(chapter.title[:40])}")
                # Vary the delay more for early chapters, then settle into a rhythm.
                human_delay(1000, 2500) if i < 3 else human_delay(500, 1500)

                try:
                    response = self._get(chapter.content_url)
                    response.raise_for_status()
                    if "json" in response.headers.get("content-type", ""):
                        html = response.json().get("content", "")
                    else:
                        html = response.text
                except (httpx.HTTPError, ValueError) as e:  # ValueError: broken JSON
                    self._leave_out(chapter.title, e, page=True)
                    human_delay(2000, 4000)
                    progress.advance(task)
                    continue
                self._failed_in_a_row = 0

                chapter.html = self._clean_html(
                    html, chapter, chapter_paths, asset_paths, book_id, missing, failed
                )
                progress.advance(task)
        return missing

    def _fetch_missing_assets(self, book_id: str, paths: set[str], assets: list[Asset]) -> None:
        """Download files the chapters reference but the listing did not include."""
        recovered = 0
        for path in sorted(paths):
            human_delay(100, 300)
            try:
                response = self._get(f"{API_BASE}epubs/{_book_urn(book_id)}/files/{quote(path)}")
                response.raise_for_status()
            except httpx.HTTPError as e:
                self._leave_out(path, e)
                continue
            self._failed_in_a_row = 0
            media_type = response.headers.get("content-type", "application/octet-stream")
            assets.append(Asset(path=path, media_type=media_type.split(";")[0], data=response.content))
            recovered += 1
        console.print(
            f"[green]Recovered[/] {recovered} of {len(paths)} assets missing from the file listing"
        )

    @staticmethod
    def _drop_dangling_refs(chapters: list[Chapter], assets: list[Asset]) -> None:
        """Remove references to files the EPUB will not contain.

        A file that could not be downloaded (a 404, or a transient error that
        outlasted the retries) would otherwise stay referenced: readers show a
        broken image and epubcheck reports RSC-007. An <img> becomes a visible
        placeholder, `[Image not available: <alt text>]` in a
        `span.missing-image`, so the reader knows something is missing. A
        link keeps its text and id and only loses its href, a <video> loses its
        poster, and an <object> leaves the alternative it carries inside. Any
        other element pointing at a missing file (<source>, <link>, SVG <image>)
        is removed.
        """
        available = {a.path for a in assets} | {c.filename for c in chapters if c.has_content}

        def dangles(ref: str, chapter_dir: str) -> bool:
            parts = _split_ref(ref) if _is_relative_ref(ref) else None
            if parts is None:
                return False
            path = unquote(parts.path)
            return posixpath.normpath(posixpath.join(chapter_dir, path)) not in available

        removed = 0
        for chapter in chapters:
            chapter_dir = posixpath.dirname(chapter.path)
            # Parsing is slow and most chapters miss nothing: search the text first.
            refs = {unescape(a or b) for a, b in REF_IN_TEXT.findall(chapter.html)}
            if not any(dangles(ref, chapter_dir) for ref in refs):
                continue
            # html.parser, unlike lxml, does not move fragment content around.
            soup = BeautifulSoup(chapter.html, "html.parser")
            broken = [
                (tag, attr)
                for tag in soup.find_all(True)
                for attr in REF_ATTRS
                if isinstance(tag.get(attr), str) and dangles(tag[attr], chapter_dir)
            ]
            for tag, attr in broken:
                if tag.decomposed or not tag.parent:
                    continue  # gone already, with its container or for another attribute
                removed += 1
                if tag.name == "object":
                    for param in tag.find_all("param", recursive=False):
                        param.decompose()  # settings of the missing file
                    if tag.find(True) or tag.get_text(strip=True):
                        tag.unwrap()
                        continue
                if tag.name in ("a", "area") or attr == "poster":
                    del tag[attr]
                elif tag.name in ("img", "object"):
                    alt = _collapse(tag.get("alt") or "")
                    label = "Image not available" + (f": {alt}" if alt else "")
                    span = soup.new_tag("span", attrs={"class": "missing-image"})
                    if tag.get("id"):
                        span["id"] = tag["id"]
                    span.string = f"[{label}]"
                    tag.replace_with(span)
                else:
                    tag.decompose()
            if broken:
                chapter.html = str(soup)
        if removed:
            console.print(
                f"[yellow]Warning: removed {removed} references to files "
                "that could not be downloaded[/]"
            )

    def _clean_html(
        self,
        html: str,
        chapter: Chapter,
        chapter_paths: set[str],
        asset_paths: set[str],
        book_id: str,
        missing: set[str],
        failed: set[str],
    ) -> str:
        """Unwrap the reader container and point every reference at the local files."""
        if not html:
            return ""
        soup = BeautifulSoup(html, "lxml")
        root = soup.find(id="sbo-rt-content") or soup.body or soup

        for tag in root.find_all("script"):
            tag.decompose()
        for tag in root.find_all(attrs={"contenteditable": True}):
            del tag["contenteditable"]
        # The reader adds pixel dimensions the publisher's EPUB does not carry;
        # combined with the stylesheet's max-width they distort figures.
        for tag in root.find_all("img"):
            del tag["width"], tag["height"]

        # <m:math> becomes <math>: the <html> that declares the prefix stays
        # behind with the reader's page, and the rest looks for the plain name.
        prefixes = PREFIXES | dict(re.findall(r"""\bxmlns:([\w-]+)=["']([^"']+)""", html))
        chapter_dir = posixpath.dirname(chapter.path)
        for tag in root.find_all(True):
            prefix, _, name = tag.name.partition(":")
            if name and prefixes.get(prefix) in FOREIGN.values():
                tag.name = name
            for attr in REF_ATTRS:
                if tag.has_attr(attr) and isinstance(tag[attr], str):
                    tag[attr] = self._localize_ref(
                        tag[attr],
                        chapter_dir,
                        chapter_paths,
                        asset_paths,
                        book_id,
                        missing,
                        # A relative path is looked for on the server when it
                        # is part of the page (not a link) and was not tried.
                        None if tag.name in ("a", "area") else failed,
                    )

        # Not str() of each child: that drops the escaping of loose text and the
        # delimiters of comments, which would show up in the book.
        return NOT_XML.sub("", root.decode_contents())

    @staticmethod
    def _localize_ref(
        ref: str,
        chapter_dir: str,
        chapter_paths: set[str],
        asset_paths: set[str],
        book_id: str,
        missing: set[str],
        tried: set[str] | None,
    ) -> str:
        """Map an O'Reilly URL or in-book path to a relative path inside the EPUB.

        Returns the reference unchanged when it points outside the book, except
        for a path on O'Reilly's site, which becomes a full URL. In-book files
        that are not among the assets are recorded in `missing`; those given by
        a relative path only if they are not in `tried`, and never if it is None.
        """
        ref = ref.strip()  # as browsers do: " https://..." is not a relative path
        if not ref or ref.startswith(("#", "mailto:", "data:", "javascript:", "tel:")):
            return ref
        parts = _split_ref(ref)
        if parts is None or (parts.scheme and parts.netloc not in OREILLY_HOSTS):
            return ref

        path = unquote(parts.path)
        files_prefix = f"/api/v2/epubs/{_book_urn(book_id)}/files/"
        view_match = re.match(rf"^/library/view/[^/]+/{re.escape(book_id)}/(.+)$", path)
        fetch = True
        if path.startswith(files_prefix):
            target = path[len(files_prefix):]
        elif view_match:
            target = view_match.group(1)
        elif parts.netloc or not path:
            return ref
        elif path.startswith("/"):
            return urljoin(PUBLIC_SITE, ref)
        else:
            target = posixpath.normpath(posixpath.join(chapter_dir, path))
            fetch = tried is not None and target not in tried and not target.startswith("../")

        if target in chapter_paths:
            target = str(PurePosixPath(target).with_suffix(".xhtml"))
        elif target not in asset_paths:
            if not fetch or target.endswith((".html", ".xhtml", ".htm")):
                # A relative one is dropped later, by _drop_dangling_refs.
                return urljoin(PUBLIC_SITE, ref) if ref.startswith("/") else ref
            missing.add(target)

        local = quote_path(posixpath.relpath(target, chapter_dir or "."))
        return f"{local}#{parts.fragment}" if parts.fragment else local

    def _pick_cover(
        self, chapters: list[Chapter], assets: list[Asset], metadata: BookMetadata
    ) -> Asset | None:
        """The cover page's image is the full-resolution cover; the catalogue one is a thumbnail."""
        for chapter in chapters[:COVER_PAGE_WITHIN]:
            if not chapter.is_cover_page or not chapter.html:
                continue
            # <image> inside an <svg> is how many publishers size the cover.
            img = BeautifulSoup(chapter.html, "lxml").find(["img", "image"])
            src = img and (img.get("src") or img.get("xlink:href") or img.get("href"))
            if not src:
                continue
            src = unquote(src.split("#")[0])
            target = posixpath.normpath(posixpath.join(posixpath.dirname(chapter.path), src))
            for asset in assets:
                if asset.path == target and asset.media_type.startswith("image/"):
                    return asset

        if metadata.cover_url:
            try:
                response = self._get(metadata.cover_url)
                response.raise_for_status()
            except httpx.HTTPError as e:
                console.print(
                    f"[yellow]Warning: failed to fetch cover: {escape(describe_error(e))}[/]"
                )
                return None
            media_type = response.headers.get("content-type", "image/jpeg").split(";")[0]
            ext = {"image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(media_type, "jpg")
            path = f"images/cover.{ext}"
            if path in {a.path for a in assets}:
                path = f"images/catalogue-cover.{ext}"  # the book has another image there
            return Asset(path=path, media_type=media_type, data=response.content)

        return None

    def close(self) -> None:
        """Close the HTTP client."""
        self.http.close()

    def __enter__(self) -> "OreillyClient":
        return self

    def __exit__(self, *args) -> None:
        self.close()
