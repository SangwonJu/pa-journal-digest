from datetime import date

from pa_digest.models import Article
from pa_digest.sources import (
    apply_openalex_affiliations,
    author_details,
    clean_markup,
    complete_abstract,
    is_research_item,
    is_scholarly_article,
    publisher_abstract_from_html,
    publisher_abstract_from_markdown,
    publication_date,
)


def test_clean_crossref_jats_abstract() -> None:
    value = "<jats:p>This &amp; that <jats:bold>result</jats:bold>.</jats:p>"
    assert clean_markup(value) == "This & that result ."


def test_content_filter() -> None:
    assert is_scholarly_article("Administrative Burden and Trust")
    assert is_scholarly_article("A Systematic Review of Public Value")
    assert not is_scholarly_article("Book Review: Public Management Today")
    assert not is_scholarly_article("Correction: Administrative Burden and Trust")
    assert not is_scholarly_article("Editor's Introduction: A Special Issue")
    assert not is_scholarly_article("Issue Information")
    assert not is_scholarly_article("Guest Editorial: Public Values in Crisis")
    assert not is_scholarly_article("A Note from the Editors")
    assert not is_scholarly_article("Introduction to the Special Issue on Digital Government")
    assert not is_scholarly_article("Introducing the Special Section: Street-Level Bureaucracy")
    assert is_scholarly_article("Editor’s Choice: Measuring Candidate Quality Using Local Newspaper Endorsements")
    assert is_scholarly_article("Introducing Distributed Professional Development Leadership")
    assert not is_scholarly_article("PSR volume 120 issue 4 Cover and Back matter")
    assert not is_scholarly_article("Presidential Investment in the Administrative State – ERRATUM")
    assert not is_scholarly_article(
        "American Administrative Capacity By M. Joaquin, Springer, 2021. 213 pp. $97 (hardcover). ISBN: 123"
    )


def test_publisher_abstract_from_citation_meta() -> None:
    document = """
    <html><head>
      <meta name="citation_abstract" content="This study examines public service motivation using a preregistered survey experiment. The results show that institutional context moderates the treatment effect.">
    </head></html>
    """
    assert publisher_abstract_from_html(document, "Public Service Motivation") == (
        "This study examines public service motivation using a preregistered survey experiment. "
        "The results show that institutional context moderates the treatment effect."
    )


def test_publisher_abstract_from_scholarly_article_json_ld() -> None:
    document = """
    <script type="application/ld+json">
    {"@type":"ScholarlyArticle","description":"We analyze administrative burden with longitudinal data from three agencies. Results indicate that learning costs reduce program take-up among eligible residents."}
    </script>
    """
    assert publisher_abstract_from_html(document, "Administrative Burden") == (
        "We analyze administrative burden with longitudinal data from three agencies. "
        "Results indicate that learning costs reduce program take-up among eligible residents."
    )


def test_publisher_abstract_ignores_generic_or_short_descriptions() -> None:
    document = """
    <meta name="description" content="Publisher home page">
    <script type="application/ld+json">
    {"@type":"WebPage","description":"Browse journals and research from our publisher."}
    </script>
    """
    assert publisher_abstract_from_html(document, "A Research Article") is None


def test_publisher_abstract_from_reader_markdown() -> None:
    document = """
    ## ABSTRACT

    This study examines collaborative governance networks across several cities. Using a
    longitudinal network model, it finds that institutional similarity predicts durable ties.

    KEYWORDS:
    * governance
    * networks

    ## Disclosure statement
    None.
    """
    assert publisher_abstract_from_markdown(document, "Collaborative Governance") == (
        "This study examines collaborative governance networks across several cities. Using a "
        "longitudinal network model, it finds that institutional similarity predicts durable ties."
    )


def test_publisher_markdown_requires_abstract_heading() -> None:
    document = "A long publisher description that discusses subscriptions, journals, and access. " * 3
    assert publisher_abstract_from_markdown(document, "A Research Article") is None


def test_publication_date_prefers_online() -> None:
    message = {
        "published-online": {"date-parts": [[2026, 8, 2]]},
        "published-print": {"date-parts": [[2027, 1]]},
    }
    assert publication_date(message) == date(2026, 8, 2)


def test_author_details_include_deduplicated_affiliations() -> None:
    message = {
        "author": [
            {
                "given": "Jane",
                "family": "Doe",
                "affiliation": [
                    {"name": "School of Public Affairs, Example University"},
                    {"name": "School of Public Affairs, Example University"},
                ],
            },
            {"given": "John", "family": "Roe", "affiliation": []},
        ]
    }
    names, affiliations = author_details(message)
    assert names == ["Jane Doe", "John Roe"]
    assert affiliations == {"Jane Doe": ["School of Public Affairs, Example University"]}


def test_openalex_backfills_missing_affiliation() -> None:
    article = Article(
        title="A Study",
        journal="Governance",
        journal_short="Governance",
        authors=["Jane Doe", "John Roe"],
        publication_date=date(2026, 8, 7),
        url="https://example.test",
    )
    apply_openalex_affiliations(
        article,
        [
            {
                "author": {"display_name": "Jane Doe"},
                "institutions": [{"display_name": "Example University"}],
            }
        ],
    )
    assert article.author_affiliations == {"Jane Doe": ["Example University"]}


def test_discover_screens_broad_journals_and_skips_them_without_a_filter(monkeypatch) -> None:
    from pa_digest import sources
    from pa_digest.config import JOURNAL_BY_NAME

    pnas = JOURNAL_BY_NAME["Proceedings of the National Academy of Sciences"]
    governance = JOURNAL_BY_NAME["Governance"]

    def fake_journal(self, journal, start, end):
        if journal not in (pnas, governance):
            return []
        return [
            Article(
                doi=f"10.1/{journal.short_name}-{n}",
                title=f"{journal.short_name} paper {n}",
                journal=journal.name,
                journal_short=journal.short_name,
                publication_date=date(2026, 11, 5),
                url="https://example.test",
                abstract="An abstract.",
                authors=[],
            )
            for n in range(2)
        ]

    monkeypatch.setattr(sources.MetadataClient, "_crossref_journal", fake_journal)
    client = sources.MetadataClient("test@example.test")
    try:
        screened = client.discover(
            date(2026, 11, 1), date(2026, 11, 7), relevance_filter=lambda items: items[:1]
        )
        unscreened = client.discover(date(2026, 11, 1), date(2026, 11, 7))
    finally:
        client.close()

    assert sorted(a.journal_short for a in screened) == ["Governance", "Governance", "PNAS"]
    assert sorted(a.journal_short for a in unscreened) == ["Governance", "Governance"]


FULL_ABSTRACT = " ".join(["Survey evidence from municipal employees shows that red tape lowers trust."] * 6)


def test_complete_abstract_rejects_snippets_and_fragments() -> None:
    assert complete_abstract(FULL_ABSTRACT) == FULL_ABSTRACT
    assert complete_abstract(FULL_ABSTRACT[:200] + "...") is None
    assert complete_abstract(FULL_ABSTRACT + " collecting accurate informatio…") is None
    assert complete_abstract("//static.cambridge.org/content/id/urn%3Acambridge.org/firstPage-pdf.jpg") is None
    assert complete_abstract(", who defer more of that control to their employer. " + FULL_ABSTRACT) is None
    assert complete_abstract("Companies are using wearable neurotechnologies to train AI models.") is None
    assert complete_abstract(None) is None
    assert (
        complete_abstract(FULL_ABSTRACT + " (PsycInfo Database Record (c) 2026 APA, all rights reserved).")
        == FULL_ABSTRACT
    )


def test_broad_journals_drop_commentary() -> None:
    from pa_digest.config import JOURNAL_BY_NAME

    nature = JOURNAL_BY_NAME["Nature"]
    governance = JOURNAL_BY_NAME["Governance"]

    def make(title: str, doi: str, journal) -> Article:
        return Article(
            doi=doi,
            title=title,
            journal=journal.name,
            journal_short=journal.short_name,
            publication_date=date(2026, 11, 5),
            url="https://example.test",
        )

    assert is_research_item(make("LLMs shift voter attitudes", "10.1038/s41586-026-1", nature), nature)
    assert not is_research_item(make("AI needs rules", "10.1038/d41586-026-1", nature), nature)
    assert not is_research_item(make("Reply to: Sycophancy", "10.1038/s41586-026-2", nature), nature)
    assert not is_research_item(make("Perspective: AI and science", "10.1038/s41586-026-3", nature), nature)
    assert is_research_item(make("Reply to Kettl", "10.1/gov", governance), governance)


def test_enrich_metadata_falls_back_to_europe_pmc() -> None:
    import httpx

    from pa_digest import sources

    abstract = " ".join(["Street-level bureaucrats weighed citizen claims in a survey experiment."] * 8)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.ebi.ac.uk":
            assert request.url.params["query"] == 'DOI:"10.1234/epmc"'
            return httpx.Response(
                200, json={"resultList": {"result": [{"doi": "10.1234/EPMC", "abstractText": abstract}]}}
            )
        return httpx.Response(404)

    client = sources.MetadataClient("digest-check@example.com")
    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    article = Article(
        doi="10.1234/epmc",
        title="A Study",
        journal="Governance",
        journal_short="Governance",
        publication_date=date(2026, 8, 7),
        url="https://doi.org/10.1234/epmc",
    )
    client.enrich_metadata(article)
    assert article.abstract_source == "Europe PMC"
    assert article.abstract == abstract


def test_supplements_and_nature_news_are_not_deliverable() -> None:
    from pa_digest.sources import is_deliverable

    def make(doi: str, title: str, journal: str, short: str) -> Article:
        return Article(
            doi=doi, title=title, journal=journal, journal_short=short,
            publication_date=date(2026, 11, 20), url=f"https://doi.org/{doi}",
        )

    from pa_digest.config import JOURNALS

    jap = next(j for j in JOURNALS if j.short_name == "JAP")
    nature = next(j for j in JOURNALS if j.short_name == "Nature")
    assert not is_deliverable(make("10.1037/apl0001446.supp", "Supplemental Material for A Study", jap.name, "JAP"))
    assert not is_deliverable(make("10.1037/apl0001446.SUPP", "A Study", jap.name, "JAP"))
    assert is_deliverable(make("10.1037/apl0001446", "A Study", jap.name, "JAP"))
    assert not is_deliverable(make("10.1038/d41586-026-03578-y", "The public trusts scientists", nature.name, "Nature"))


def test_supplement_titles_are_not_scholarly_articles() -> None:
    assert not is_scholarly_article("Supplemental Material for Revisiting the Assumption of a Loop")
    assert is_scholarly_article("Revisiting the Assumption of a Loop")


def test_get_retries_a_timeout(monkeypatch) -> None:
    import httpx

    from pa_digest import sources

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    client = sources.MetadataClient("digest-check@example.com")
    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert client._get("https://api.crossref.org/works").json() == {"ok": True}
    assert calls["n"] == 2


def test_discover_skips_a_journal_that_keeps_failing(monkeypatch) -> None:
    import httpx

    from pa_digest import sources

    def boom(self, journal, start, end):
        raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(sources.MetadataClient, "_crossref_journal", boom)
    client = sources.MetadataClient("digest-check@example.com")
    assert client.discover(date(2026, 12, 1), date(2026, 12, 4)) == []


def test_enrich_metadata_falls_back_to_pubmed_and_checks_the_doi(monkeypatch) -> None:
    import httpx

    from pa_digest import sources

    monkeypatch.setenv("NCBI_API_KEY", "test-key")
    abstract = " ".join(["Caseworkers used an algorithmic risk score in benefit decisions."] * 8)
    xml = f"""<PubmedArticleSet>
      <PubmedArticle><MedlineCitation><Article><Abstract>
        <AbstractText>Wrong paper text.</AbstractText></Abstract></Article></MedlineCitation>
        <PubmedData><ArticleIdList><ArticleId IdType="doi">10.9999/other</ArticleId></ArticleIdList></PubmedData>
      </PubmedArticle>
      <PubmedArticle><MedlineCitation><Article><Abstract>
        <AbstractText Label="BACKGROUND">{abstract}</AbstractText></Abstract></Article></MedlineCitation>
        <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1234/PUBMED</ArticleId></ArticleIdList></PubmedData>
      </PubmedArticle>
    </PubmedArticleSet>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "eutils.ncbi.nlm.nih.gov":
            assert request.url.params["api_key"] == "test-key"
            if request.url.path.endswith("esearch.fcgi"):
                assert request.url.params["term"] == "10.1234/pubmed[doi]"
                return httpx.Response(200, json={"esearchresult": {"idlist": ["1", "2"]}})
            assert request.url.params["id"] == "1,2"
            return httpx.Response(200, text=xml)
        if request.url.host == "www.ebi.ac.uk":
            return httpx.Response(200, json={"resultList": {"result": []}})
        return httpx.Response(404)

    client = sources.MetadataClient("digest-check@example.com")
    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    article = Article(
        doi="10.1234/pubmed",
        title="A Study",
        journal="Governance",
        journal_short="Governance",
        publication_date=date(2026, 8, 7),
        url="https://doi.org/10.1234/pubmed",
    )
    client.enrich_metadata(article)
    assert article.abstract_source == "PubMed"
    assert article.abstract == f"BACKGROUND: {abstract}"
