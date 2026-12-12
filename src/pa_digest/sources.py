from __future__ import annotations

import html
import json
import os
import re
import textwrap
import sys
import time
from datetime import date
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import quote
from xml.etree import ElementTree

import httpx

from .config import JOURNAL_BY_NAME, JOURNALS, Journal
from .models import Article, normalize_doi


CROSSREF_API = "https://api.crossref.org"
SEMANTIC_SCHOLAR_API = "https://api.semanticscholar.org/graph/v1"
OPENALEX_API = "https://api.openalex.org"
EUROPE_PMC_API = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
NCBI_EUTILS_API = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
PUBLISHER_READER_API ="https://r.jina.ai/http://"

PUBLISHER_ABSTRACT_META_NAMES = {
    "citation_abstract",
    "dc.description",
    "dcterms.abstract",
    "eprints.abstract",
    "prism.abstract",
}


class PublisherMetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.abstract_candidates: list[str] = []
        self._in_json_ld = False
        self._json_ld_parts: list[str] = []
        self.json_ld_blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key.casefold(): value for key, value in attrs if value is not None}
        if tag.casefold() == "meta":
            name = (attributes.get("name") or attributes.get("property") or "").casefold()
            content = attributes.get("content")
            if name in PUBLISHER_ABSTRACT_META_NAMES and content:
                self.abstract_candidates.append(content)
        elif tag.casefold() == "script" and "ld+json" in attributes.get("type", "").casefold():
            self._in_json_ld = True
            self._json_ld_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "script" and self._in_json_ld:
            self.json_ld_blocks.append("".join(self._json_ld_parts))
            self._in_json_ld = False
            self._json_ld_parts = []

EXCLUDED_TITLE_PATTERNS = (
    r"^book review(?::|$)",
    r"^review of\s+.+\bby\b",
    r"^(correction|corrigendum|erratum|retraction)(?::|\s|$)",
    r"^(editorial|editor['’]s introduction|introduction to the (special )?issue)(?::|\s|$)",
    r"\b(guest |invited )?editorial\b",
    r"^(a )?(note|letter|message|word)s? from the (new )?editors?\b",
    r"^from the (new )?editors?\b",
    r"^editors?['’]? (note|notes|introduction|foreword|preface|remarks)\b",
    r"^introduc(tion|ing) (to )?(the |this |our )?(special|virtual|themed) (issue|section|symposium)\b",
    r"^introduction to the (symposium|forum|special section)\b",
    r"^in memoriam\b",
    r"^(contents|table of contents|front matter|back matter|issue information|cover image|masthead)$",
    r"\bcover and (front|back) matter\b",
    r"[-–—:]\s*(erratum|corrigendum|addendum)$",
    r"^obituary(?::|\s|$)",
    # APA registers each article's supplement as its own journal-article record.
    r"^supplemental material for\b",
    r"\bisbn\b",
    r"\b\d+\s*pp\.\s*(?:[$£€]|\()",
    r"\((?:hardcover|paperback|cloth|ebook)\)",
)


def clean_markup(value: str | None) -> str | None:
    if not value:
        return None
    text = re.sub(r"<[^>]+>", " ", value)
    text = html.unescape(text)
    text = " ".join(text.split())
    return text or None


# Broad journals (Science, Nature, PNAS, NHB) also publish news, comments and replies as journal-article.
BROAD_JOURNAL_EXCLUDED_TITLE_PATTERNS = (
    r"^(reply to|response to|correspondence|comment on|commentary|perspective|opinion|viewpoint)\b",
    r"^(news|in brief|in this issue|this week|research highlights?|editors?['’] (choice|summary)|q&a)\b",
)
# Nature's news, comment, editorial and career pieces carry this DOI prefix.
BROAD_JOURNAL_EXCLUDED_DOI_PREFIXES = ("10.1038/d41586-",)

MIN_ABSTRACT_WORDS = 50
APA_RECORD_NOTICE = re.compile(r"\s*\(?PsycInfo Database Record \(c\) \d{4} APA, all rights reserved\)?\.?\s*$")


def complete_abstract(value: str | None) -> str | None:
    """Return the abstract only if it looks whole; otherwise None so another source is tried.

    Rejects publisher snippets cut at a fixed length ("..."), image URLs scraped in place of
    text, fragments that start mid-sentence, and one-line teasers.
    """
    text = clean_markup(value)
    if not text:
        return None
    text = APA_RECORD_NOTICE.sub("", text).strip()
    if text.endswith(("...", "…")):
        return None
    if text.startswith(("//", "http")) or "static.cambridge.org" in text:
        return None
    if re.match(r"[,;:.\-–—)]", text):
        return None
    if len(text.split()) < MIN_ABSTRACT_WORDS:
        return None
    return text


def is_research_item(article: Article, journal: Journal) -> bool:
    """Drop commentary-type items from broad science journals."""
    if not journal.ai_social_only:
        return True
    if article.doi and article.doi.casefold().startswith(BROAD_JOURNAL_EXCLUDED_DOI_PREFIXES):
        return False
    title = " ".join(article.title.split())
    return not any(
        re.search(pattern, title, flags=re.IGNORECASE) for pattern in BROAD_JOURNAL_EXCLUDED_TITLE_PATTERNS
    )


def is_deliverable(article: Article) -> bool:
    """Final check on every candidate, including ones carried over from the waiting list."""
    if article.doi and article.doi.casefold().endswith(".supp"):
        return False
    if not is_scholarly_article(article.title):
        return False
    journal = JOURNAL_BY_NAME.get(article.journal)
    return journal is None or is_research_item(article, journal)


def is_scholarly_article(title: str) -> bool:
    normalized = " ".join(title.split()).strip()
    return not any(re.search(pattern, normalized, flags=re.IGNORECASE) for pattern in EXCLUDED_TITLE_PATTERNS)


def _date_parts(message: dict[str, Any], field: str) -> date | None:
    parts = message.get(field, {}).get("date-parts", [])
    if not parts or not parts[0]:
        return None
    values = list(parts[0]) + [1, 1]
    try:
        return date(int(values[0]), int(values[1]), int(values[2]))
    except (TypeError, ValueError):
        return None


def publication_date(message: dict[str, Any]) -> date | None:
    for field in ("published-online", "published", "issued", "published-print"):
        parsed = _date_parts(message, field)
        if parsed:
            return parsed
    return None


def author_details(message: dict[str, Any]) -> tuple[list[str], dict[str, list[str]]]:
    names: list[str] = []
    affiliations: dict[str, list[str]] = {}
    for author in message.get("author", []):
        name = " ".join(filter(None, [author.get("given"), author.get("family")])).strip()
        if name:
            names.append(name)
            institutions = [
                " ".join(str(item.get("name", "")).split())
                for item in author.get("affiliation", [])
                if item.get("name")
            ]
            if institutions:
                affiliations[name] = list(dict.fromkeys(institutions))
    return names, affiliations


class MetadataClient:
    def __init__(self, mailto: str, timeout: float = 25.0):
        self.mailto = mailto
        self.client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": f"pa-journal-digest/0.1 (mailto:{mailto})"},
        )

    def close(self) -> None:
        self.client.close()

    def _get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        for attempt in range(4):
            try:
                response = self.client.get(url, params=params, headers=headers)
            except httpx.TransportError:
                # Timeouts and dropped connections are usually brief; retry like a 503.
                if attempt == 3:
                    raise
                time.sleep(2**attempt)
                continue
            if response.status_code not in {429, 500, 502, 503, 504}:
                response.raise_for_status()
                return response
            if attempt == 3:
                response.raise_for_status()
            retry_after = response.headers.get("Retry-After")
            delay = float(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
            time.sleep(min(delay, 8))
        raise RuntimeError("unreachable")

    def discover(
        self,
        start: date,
        end: date,
        relevance_filter: Callable[[list[Article]], list[Article]] | None = None,
    ) -> list[Article]:
        found: dict[str, Article] = {}
        for journal in JOURNALS:
            try:
                articles = self._crossref_journal(journal, start, end)
            except httpx.HTTPError as exc:
                # One journal's outage must not stop the digest; the 7-day lookback picks it up later.
                print(f"Skipping {journal.short_name} for this run: {exc!r}", file=sys.stderr)
                continue
            if journal.ai_social_only or journal.ai_or_pa_only:
                # Screen before metadata enrichment so off-topic PNAS papers cost no extra calls.
                # Without a filter, broad journals are skipped rather than flooding the digest.
                articles = relevance_filter(articles) if relevance_filter and articles else []
            for article in articles:
                found.setdefault(article.stable_id, article)
        articles = sorted(found.values(), key=lambda item: (item.journal, item.publication_date, item.title))
        for article in articles:
            if article.doi and (
                not article.abstract
                or any(author not in article.author_affiliations for author in article.authors)
            ):
                self.enrich_metadata(article)
        return articles

    def _crossref_journal(self, journal: Journal, start: date, end: date) -> list[Article]:
        response = self._get(
            f"{CROSSREF_API}/journals/{journal.primary_issn}/works",
            params={
                "filter": (
                    f"from-pub-date:{start.isoformat()},until-pub-date:{end.isoformat()},"
                    "type:journal-article"
                ),
                # PNAS and Nature publish about 80-100 items a week, so screened journals need a larger page.
                "rows": "1000" if journal.ai_social_only else "100",
                "mailto": self.mailto,
                "select": (
                    "DOI,title,author,published-online,published,published-print,issued,URL,abstract,"
                    "container-title,type"
                ),
            },
        )
        items = response.json()["message"].get("items", [])
        parsed: list[Article] = []
        for item in items:
            article = self._article_from_crossref(item, expected_journal=journal)
            if (
                article
                and start <= article.publication_date <= end
                and is_scholarly_article(article.title)
                and is_research_item(article, journal)
            ):
                parsed.append(article)
        return parsed

    def by_public_record(self, record: dict[str, Any]) -> Article:
        doi = normalize_doi(record.get("doi"))
        if doi:
            try:
                response = self._get(
                    f"{CROSSREF_API}/works/{quote(doi, safe='')}",
                    params={"mailto": self.mailto},
                )
                journal = JOURNAL_BY_NAME.get(str(record["journal"]))
                article = self._article_from_crossref(response.json()["message"], expected_journal=journal)
                if article:
                    if not article.abstract or any(
                        author not in article.author_affiliations for author in article.authors
                    ):
                        self.enrich_metadata(article)
                    return article
            except (httpx.HTTPError, KeyError, ValueError):
                pass
        article = Article.model_validate(record)
        article.abstract = complete_abstract(article.abstract)
        if article.doi and (
            not article.abstract
            or any(author not in article.author_affiliations for author in article.authors)
        ):
            self.enrich_metadata(article)
        return article

    def _article_from_crossref(
        self, item: dict[str, Any], expected_journal: Journal | None
    ) -> Article | None:
        titles = item.get("title") or []
        pub_date = publication_date(item)
        if not titles or not pub_date:
            return None
        journal = expected_journal
        if journal is None:
            container = (item.get("container-title") or [""])[0]
            journal = JOURNAL_BY_NAME.get(container)
        if journal is None:
            return None
        doi = normalize_doi(item.get("DOI"))
        url = item.get("URL") or (f"https://doi.org/{doi}" if doi else "")
        authors, author_affiliations = author_details(item)
        abstract = complete_abstract(item.get("abstract"))
        return Article(
            doi=doi,
            title=clean_markup(str(titles[0])) or str(titles[0]),
            journal=journal.name,
            journal_short=journal.short_name,
            authors=authors,
            author_affiliations=author_affiliations,
            publication_date=pub_date,
            url=url,
            abstract=abstract,
            abstract_source="Crossref" if abstract else None,
        )

    def enrich_metadata(self, article: Article) -> None:
        if not article.doi:
            return
        abstract = complete_abstract(self._semantic_scholar_abstract(article.doi)) if not article.abstract else None
        if abstract:
            article.abstract = abstract
            article.abstract_source = "Semantic Scholar"
        if not article.abstract or any(
            author not in article.author_affiliations for author in article.authors
        ):
            self._apply_openalex_metadata(article)
        if not article.abstract:
            abstract = complete_abstract(self._europe_pmc_abstract(article.doi))
            if abstract:
                article.abstract = abstract
                article.abstract_source = "Europe PMC"
        if not article.abstract:
            abstract = complete_abstract(self._pubmed_abstract(article.doi))
            if abstract:
                article.abstract = abstract
                article.abstract_source = "PubMed"
        # Four lookups only (Semantic Scholar, OpenAlex, Europe PMC, PubMed). Publisher-page scraping
        # was dropped: it rarely found an abstract and each miss cost up to a minute of timeouts.

    def _pubmed_abstract(self, doi: str) -> str | None:
        """NCBI PubMed, for records Europe PMC has not picked up yet. NCBI_API_KEY raises the rate limit."""
        params = {"db": "pubmed", "term": f"{doi}[doi]", "retmode": "json", "retmax": "5"}
        api_key = os.getenv("NCBI_API_KEY")
        if api_key:
            params["api_key"] = api_key
        try:
            response = self._get(f"{NCBI_EUTILS_API}/esearch.fcgi", params=params)
            ids = response.json().get("esearchresult", {}).get("idlist") or []
            if not ids:
                return None
            fetch_params = {"db": "pubmed", "id": ",".join(ids), "retmode": "xml"}
            if api_key:
                fetch_params["api_key"] = api_key
            response = self._get(f"{NCBI_EUTILS_API}/efetch.fcgi", params=fetch_params)
            return pubmed_abstract_from_xml(response.text, doi)
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return None

    def _europe_pmc_abstract(self, doi: str) -> str | None:
        """PubMed and other Europe PMC records carry abstracts for many psychology and policy papers."""
        try:
            response = self._get(
                EUROPE_PMC_API,
                params={"query": f'DOI:"{doi}"', "resultType": "core", "format": "json", "pageSize": "1"},
            )
            results = response.json().get("resultList", {}).get("result") or []
            for result in results:
                if normalize_doi(result.get("doi")) == normalize_doi(doi) and result.get("abstractText"):
                    return str(result["abstractText"])
            return None
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return None

    def _semantic_scholar_abstract(self, doi: str) -> str | None:
        try:
            response = self._get(
                f"{SEMANTIC_SCHOLAR_API}/paper/DOI:{quote(doi, safe='')}",
                params={"fields": "abstract"},
            )
            return response.json().get("abstract")
        except (httpx.HTTPError, KeyError, ValueError):
            return None

    def _apply_openalex_metadata(self, article: Article) -> None:
        if not article.doi:
            return
        params = {"select": "abstract_inverted_index,authorships"}
        api_key = os.getenv("OPENALEX_API_KEY")
        if api_key:
            params["api_key"] = api_key
        try:
            response = self._get(
                f"{OPENALEX_API}/works/doi:{quote(article.doi, safe='')}", params=params
            )
            payload = response.json()
            if not article.abstract:
                abstract = complete_abstract(abstract_from_inverted_index(payload.get("abstract_inverted_index")))
                if abstract:
                    article.abstract = abstract
                    article.abstract_source = "OpenAlex"
            apply_openalex_affiliations(article, payload.get("authorships") or [])
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return


def _json_ld_articles(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [article for item in value for article in _json_ld_articles(item)]
    if not isinstance(value, dict):
        return []
    articles: list[dict[str, Any]] = []
    graph = value.get("@graph")
    if graph is not None:
        articles.extend(_json_ld_articles(graph))
    raw_types = value.get("@type", [])
    types = [raw_types] if isinstance(raw_types, str) else raw_types
    normalized_types = {str(item).casefold() for item in types}
    if normalized_types & {"article", "scholarlyarticle"}:
        articles.append(value)
    return articles


def _valid_abstract_candidate(value: Any, title: str) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = clean_markup(value)
    if not candidate or len(candidate) < 80:
        return None
    normalized_candidate = re.sub(r"\W+", "", candidate).casefold()
    normalized_title = re.sub(r"\W+", "", title).casefold()
    if normalized_candidate == normalized_title:
        return None
    return candidate


def publisher_abstract_from_html(document: str, title: str) -> str | None:
    parser = PublisherMetadataParser()
    try:
        parser.feed(document)
    except (UnicodeError, ValueError):
        return None
    for candidate in parser.abstract_candidates:
        abstract = _valid_abstract_candidate(candidate, title)
        if abstract:
            return abstract
    for block in parser.json_ld_blocks:
        try:
            payload = json.loads(block)
        except (json.JSONDecodeError, TypeError):
            continue
        for article in _json_ld_articles(payload):
            for field in ("abstract", "description"):
                abstract = _valid_abstract_candidate(article.get(field), title)
                if abstract:
                    return abstract
    return None


def publisher_abstract_from_markdown(document: str, title: str) -> str | None:
    lines = textwrap.dedent(document).replace("\r\n", "\n").splitlines()
    heading_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"[ \t]*#{1,6}[ \t]+abstract[ \t]*", line, re.IGNORECASE)
        ),
        None,
    )
    if heading_index is None:
        return None
    paragraph: list[str] = []
    for line in lines[heading_index + 1 :]:
        if not line.strip():
            if paragraph:
                break
            continue
        paragraph.append(line.strip())
    candidate = " ".join(paragraph)
    candidate = re.sub(r"!\[[^]]*]\([^)]*\)", " ", candidate)
    candidate = re.sub(r"\[([^]]+)]\([^)]*\)", r"\1", candidate)
    candidate = re.sub(r"(?m)^[-*]\s+", "", candidate)
    return _valid_abstract_candidate(candidate, title)


def pubmed_abstract_from_xml(document: str, doi: str) -> str | None:
    """Return the abstract of the PubMed record whose DOI matches; the [doi] search is fuzzy."""
    try:
        root = ElementTree.fromstring(document)
    except ElementTree.ParseError:
        return None
    wanted = normalize_doi(doi)
    for record in root.iter("PubmedArticle"):
        dois = {
            normalize_doi(node.text)
            for node in record.iter()
            if node.tag in {"ArticleId", "ELocationID"} and node.get("IdType", node.get("EIdType")) == "doi"
        }
        if wanted not in dois:
            continue
        parts = []
        for node in record.iter("AbstractText"):
            text = " ".join("".join(node.itertext()).split())
            if text:
                label = node.get("Label")
                parts.append(f"{label}: {text}" if label else text)
        return " ".join(parts) or None
    return None


def abstract_from_inverted_index(inverted: dict[str, list[int]] | None) -> str | None:
    if not inverted:
        return None
    positioned = sorted(
        ((position, word) for word, positions in inverted.items() for position in positions),
        key=lambda item: item[0],
    )
    return " ".join(word for _, word in positioned)


def _normalized_person_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def apply_openalex_affiliations(article: Article, authorships: list[dict[str, Any]]) -> None:
    exact = {_normalized_person_name(author): author for author in article.authors}
    by_family: dict[str, list[str]] = {}
    for author in article.authors:
        family = _normalized_person_name(author.split()[-1])
        by_family.setdefault(family, []).append(author)
    for authorship in authorships:
        openalex_name = str(authorship.get("author", {}).get("display_name", "")).strip()
        if not openalex_name:
            continue
        matched = exact.get(_normalized_person_name(openalex_name))
        if not matched:
            candidates = by_family.get(_normalized_person_name(openalex_name.split()[-1]), [])
            matched = candidates[0] if len(candidates) == 1 else None
        if not matched or article.author_affiliations.get(matched):
            continue
        institutions = [
            " ".join(str(institution.get("display_name", "")).split())
            for institution in authorship.get("institutions", [])
            if institution.get("display_name")
        ]
        if institutions:
            article.author_affiliations[matched] = list(dict.fromkeys(institutions))
