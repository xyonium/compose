"""Pure-stdlib unit tests for PaperHit authors normalization in app/papers.py.

Runs without httpx/fastapi installed by injecting a minimal httpx stub into
sys.modules before loading research-proxy/app/papers.py.
"""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

PROXY_ROOT = Path(__file__).resolve().parent.parent
if str(PROXY_ROOT) not in sys.path:
    sys.path.insert(0, str(PROXY_ROOT))

if "httpx" not in sys.modules:
    httpx_stub = types.ModuleType("httpx")
    httpx_stub.HTTPError = Exception
    httpx_stub.AsyncClient = object
    httpx_stub.Timeout = lambda *args, **kwargs: None
    sys.modules["httpx"] = httpx_stub

from app import papers  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text


class _FakeClient:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def get(self, url: str, timeout: float = 4.0) -> _FakeResponse:
        return self._response


class AuthorsContractTests(unittest.TestCase):
    def test_normalize_authors_variants(self) -> None:
        self.assertEqual(papers._normalize_authors(None), None)
        self.assertEqual(papers._normalize_authors(""), None)
        self.assertEqual(papers._normalize_authors("   "), None)
        self.assertEqual(papers._normalize_authors([]), None)
        self.assertEqual(papers._normalize_authors([{"name": "  "}]), None)
        self.assertEqual(papers._normalize_authors("Alice Smith, Bob Jones"), ["Alice Smith", "Bob Jones"])
        self.assertEqual(papers._normalize_authors("Smith, Alice; Jones, Bob"), ["Smith, Alice", "Jones, Bob"])
        self.assertEqual(papers._normalize_authors(["  Alice  ", "", "Bob"]), ["Alice", "Bob"])
        self.assertEqual(
            papers._normalize_authors(["Smith, Alice"]),
            ["Smith, Alice"],
        )
        self.assertEqual(
            papers._normalize_authors([
                {"name": " Alice "},
                {"name": ""},
                {"given": "Carol", "family": "Lee"},
                "Bob",
                None,
                123,
            ]),
            ["Alice", "Carol Lee", "Bob"],
        )
        self.assertEqual(papers._normalize_authors({"name": "Solo Author"}), ["Solo Author"])

    def test_paperhit_from_s2_outputs_string_list(self) -> None:
        hit = papers._paperhit_from_s2({
            "paperId": "s2-1",
            "title": "Sample S2 Paper",
            "abstract": "Abs",
            "externalIds": {"ArXiv": "2501.00001"},
            "authors": [{"name": " Alice Smith "}, {"name": ""}, {"name": "Bob Jones"}],
        })
        self.assertEqual(hit["authors"], ["Alice Smith", "Bob Jones"])
        self.assertTrue(all(isinstance(a, str) and a.strip() == a for a in hit["authors"]))

        empty = papers._paperhit_from_s2({
            "paperId": "s2-2",
            "title": "No Authors",
            "externalIds": {},
            "authors": [{"name": "  "}],
        })
        self.assertIsNone(empty["authors"])

    def test_paperhit_from_mcp_normalizes_all_shapes(self) -> None:
        h_str = papers._paperhit_from_mcp({"source": "arxiv", "paper_id": "1", "authors": "Alice, Bob"})
        self.assertEqual(h_str["authors"], ["Alice", "Bob"])

        h_list_str = papers._paperhit_from_mcp({"source": "openalex", "paper_id": "2", "authors": [" Carol ", ""]})
        self.assertEqual(h_list_str["authors"], ["Carol"])

        h_list_dict = papers._paperhit_from_mcp({
            "source": "crossref",
            "paper_id": "3",
            "authors": [{"name": "Dana"}, {"given": "Eli", "family": "Ng"}],
        })
        self.assertEqual(h_list_dict["authors"], ["Dana", "Eli Ng"])

        h_empty = papers._paperhit_from_mcp({"source": "pubmed", "paper_id": "4", "authors": ""})
        self.assertIsNone(h_empty["authors"])

    def test_arxiv_meta_outputs_string_list(self) -> None:
        atom = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Test  Paper</title>
            <summary>Some  summary</summary>
            <author><name> Alice Smith </name></author>
            <author><name>   </name></author>
            <author><name>Bob Jones</name></author>
            <category term="cs.AI" />
            <published>2026-01-02T00:00:00Z</published>
            <updated>2026-01-03T00:00:00Z</updated>
          </entry>
        </feed>
        """
        with mock.patch.object(papers, "client", return_value=_FakeClient(_FakeResponse(200, atom))):
            hit = asyncio.run(papers._arxiv_meta("2601.00001v2"))
        self.assertIsNotNone(hit)
        self.assertEqual(hit["authors"], ["Alice Smith", "Bob Jones"])

    def test_authors_text_and_search_keep_filter(self) -> None:
        self.assertEqual(papers._authors_text("Smith, Alice"), "Smith, Alice")
        self.assertEqual(papers._authors_text(["Alice", "Bob"]), "Alice Bob")
        self.assertEqual(papers._authors_text([{"name": "Carol"}]), "Carol")
        self.assertEqual(papers._authors_text(None), "")

        sample_items = [
            ("s1", [{"source": "arxiv", "paper_id": "1", "title": "Str Authors", "authors": "Alice Smith, Bob Jones"}], None),
            ("s2", [{"source": "openalex", "paper_id": "2", "title": "List Str", "authors": ["Carol Lee"]}], None),
            ("s3", [{"source": "crossref", "paper_id": "3", "title": "List Dict", "authors": [{"name": "Dana Wu"}]}], None),
            ("s4", [{"source": "pubmed", "paper_id": "4", "title": "Empty", "authors": None}], None),
        ]

        async def fake_search_one(source: str, query: str, per_source: int):
            for s, items, err in sample_items:
                if s == source:
                    return s, items, err
            return source, [], None

        with (
            mock.patch.object(papers, "PAPER_SOURCES", ["s1", "s2", "s3", "s4"]),
            mock.patch.object(papers, "_search_one", side_effect=fake_search_one),
        ):
            res_alice = asyncio.run(papers.search_papers("q", 10, ["alice"], None, None, None))
            self.assertEqual([r["title"] for r in res_alice["results"]], ["Str Authors"])

            res_carol = asyncio.run(papers.search_papers("q", 10, ["carol"], None, None, None))
            self.assertEqual([r["title"] for r in res_carol["results"]], ["List Str"])

            res_dana = asyncio.run(papers.search_papers("q", 10, ["dana"], None, None, None))
            self.assertEqual([r["title"] for r in res_dana["results"]], ["List Dict"])

            res_all = asyncio.run(papers.search_papers("q", 10, None, None, None, None))
            self.assertEqual(len(res_all["results"]), 4)
            for r in res_all["results"]:
                self.assertTrue(r["authors"] is None or all(isinstance(a, str) for a in r["authors"]))

    def test_keep_backward_compatible_with_legacy_dict_authors(self) -> None:
        # Simulate _paperhit_from_mcp returning legacy list[dict] or str with comma.
        legacy_hits = [
            {"paperId": "1", "ids": None, "title": "Legacy Dict", "authors": [{"name": "Eva Green"}], "categories": None, "createdDate": None},
            {"paperId": "2", "ids": None, "title": "Comma Str", "authors": "Smith, Alice", "categories": None, "createdDate": None},
            {"paperId": "3", "ids": None, "title": "List Str", "authors": ["Frank Li"], "categories": None, "createdDate": None},
        ]
        with (
            mock.patch.object(papers, "PAPER_SOURCES", ["s1"]),
            mock.patch.object(papers, "_search_one", return_value=("s1", legacy_hits, None)),
            mock.patch.object(papers, "_paperhit_from_mcp", side_effect=lambda x: dict(x)),
        ):
            r_dict = asyncio.run(papers.search_papers("q", 10, ["eva"], None, None, None))
            self.assertEqual([r["title"] for r in r_dict["results"]], ["Legacy Dict"])

            r_comma = asyncio.run(papers.search_papers("q", 10, ["smith, alice"], None, None, None))
            self.assertEqual([r["title"] for r in r_comma["results"]], ["Comma Str"])

            r_list = asyncio.run(papers.search_papers("q", 10, ["frank"], None, None, None))
            self.assertEqual([r["title"] for r in r_list["results"]], ["List Str"])


if __name__ == "__main__":
    unittest.main()
