"""Pure-stdlib tests for the UniProt-backed protein lookup contract."""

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

    class _HTTPStatusError(Exception):
        def __init__(self, message: str = "http status error") -> None:
            super().__init__(message)
            self.response = types.SimpleNamespace(status_code=404)

    httpx_stub.HTTPStatusError = _HTTPStatusError
    httpx_stub.TimeoutException = type("TimeoutException", (httpx_stub.HTTPError,), {})
    httpx_stub.AsyncClient = object
    httpx_stub.Timeout = lambda *args, **kwargs: None
    httpx_stub.Headers = dict
    sys.modules["httpx"] = httpx_stub

import httpx  # noqa: E402

if not hasattr(httpx, "HTTPStatusError"):
    class _HTTPStatusError(Exception):
        def __init__(self, message: str = "http status error") -> None:
            super().__init__(message)
            self.response = types.SimpleNamespace(status_code=404)

    httpx.HTTPStatusError = _HTTPStatusError
if not hasattr(httpx, "TimeoutException"):
    httpx.TimeoutException = type("TimeoutException", (getattr(httpx, "HTTPError", Exception),), {})

from app import proteins  # noqa: E402


ENTRY = {
    "entryType": "UniProtKB reviewed (Swiss-Prot)",
    "primaryAccession": "P05771",
    "uniProtkbId": "KPCB_HUMAN",
    "secondaryAccessions": ["C5IFJ8"],
    "organism": {"taxonId": 9606, "scientificName": "Homo sapiens", "commonName": "Human"},
    "genes": [
        {
            "geneName": {"value": "PRKCB"},
            "synonyms": [{"value": "PKCB"}, {"value": "PRKCB1"}],
        }
    ],
    "proteinDescription": {
        "recommendedName": {"fullName": {"value": "Protein kinase C beta type"}},
        "alternativeNames": [{"fullName": {"value": "PKC-beta"}}],
    },
    "comments": [
        {
            "commentType": "FUNCTION",
            "texts": [
                {
                    "value": "Kinase function",
                    "evidences": [
                        {"evidenceCode": "ECO:0000269", "source": "PubMed", "id": "123"},
                        {"evidenceCode": "ECO:0000250", "source": "UniProtKB", "id": "P68404"},
                    ],
                }
            ],
        },
        {
            "commentType": "FUNCTION",
            "molecule": "Isoform Beta-II",
            "texts": [
                {
                    "value": "Isoform function",
                    "evidences": [{"evidenceCode": "ECO:0000305"}],
                }
            ],
        },
        {
            "commentType": "SUBCELLULAR LOCATION",
            "subcellularLocations": [
                {
                    "location": {
                        "value": "Cytoplasm",
                        "evidences": [{"evidenceCode": "ECO:0000250", "source": "UniProtKB", "id": "P68404"}],
                    }
                },
                {
                    "location": {
                        "value": "Membrane",
                        "evidences": [{"evidenceCode": "ECO:0000269", "source": "PubMed", "id": "456"}],
                    },
                    "topology": {"value": "Peripheral membrane protein", "evidences": []},
                    "orientation": {
                        "value": "Cytoplasmic",
                        "evidences": [{"evidenceCode": "ECO:0000269", "source": "PubMed", "id": "789"}],
                    },
                },
            ],
            "note": {
                "texts": [
                    {
                        "value": "Localizes to granules",
                        "evidences": [{"evidenceCode": "ECO:0000303", "source": "PubMed", "id": "999"}],
                    }
                ]
            },
        },
    ],
    "uniProtKBCrossReferences": [
        {
            "database": "GO",
            "id": "GO:0005737",
            "properties": [
                {"key": "GoTerm", "value": "C:cytoplasm"},
                {"key": "GoEvidenceType", "value": "IDA:FlyBase"},
            ],
            "evidences": [{"evidenceCode": "ECO:0000314", "source": "PubMed", "id": "456"}],
        },
        {
            "database": "GO",
            "id": "GO:0005829",
            "properties": [
                {"key": "GoTerm", "value": "C:cytosol"},
                {"key": "GoEvidenceType", "value": "TAS:Reactome"},
            ],
        },
        {
            "database": "GO",
            "id": "GO:0005634",
            "properties": [
                {"key": "GoTerm", "value": "C:nucleus"},
                {"key": "GoEvidenceType", "value": "HDA:UniProtKB"},
            ],
            "evidences": [{"source": "PubMed", "id": "111"}],
        },
        {
            "database": "GO",
            "id": "GO:0000001",
            "properties": [
                {"key": "GoTerm", "value": "F:something"},
                {"key": "GoEvidenceType", "value": "IDA:FlyBase"},
            ],
        },
    ],
}


class _FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self._payload = payload
        self.status_code = status
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            err = httpx.HTTPStatusError(f"status {self.status_code}")
            err.response = types.SimpleNamespace(status_code=self.status_code)
            raise err

    def json(self):
        return self._payload


class _FakeClient:
    """Map full URL + query params to responses; record calls."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def get(self, url, params=None, timeout=None, **kwargs):
        self.calls.append((url, dict(params or {})))
        return self.handler(url, dict(params or {}))


def _entry(acc="P05771", entry="KPCB_HUMAN", gene="PRKCB", name="Protein kinase C beta type"):
    return {
        "entryType": "UniProtKB reviewed (Swiss-Prot)",
        "primaryAccession": acc,
        "uniProtkbId": entry,
        "organism": {"taxonId": 9606, "scientificName": "Homo sapiens", "commonName": "Human"},
        "genes": [{"geneName": {"value": gene}, "synonyms": []}],
        "proteinDescription": {"recommendedName": {"fullName": {"value": name}}},
        "comments": [],
        "uniProtKBCrossReferences": [],
    }


class MappingTests(unittest.TestCase):
    def test_map_entry_core_fields(self):
        out = proteins._protein_response(ENTRY, "gene", "2026_04")
        self.assertTrue(out["success"])
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["release"], "2026_04")
        self.assertIn("UniProtKB/Swiss-Prot release 2026_04", out["notice"])
        p = out["protein"]
        self.assertEqual(p["accession"], "P05771")
        self.assertEqual(p["entryName"], "KPCB_HUMAN")
        self.assertEqual(p["gene"], "PRKCB")
        self.assertEqual(p["synonyms"], ["PKCB", "PRKCB1"])
        self.assertEqual(p["name"], "Protein kinase C beta type")
        self.assertEqual(p["matchedBy"], "gene")
        self.assertEqual(p["organism"], {"taxonId": 9606, "scientificName": "Homo sapiens", "commonName": "Human"})
        self.assertEqual(p["url"], "https://www.uniprot.org/uniprotkb/P05771/entry")

        fn = p["function"]
        self.assertEqual([s["text"] for s in fn], ["Kinase function", "Isoform function"])
        self.assertEqual(fn[0]["note"], False)
        self.assertEqual(fn[0]["evidence"][0]["kind"], "experimental")
        self.assertEqual(fn[0]["evidence"][0]["paperId"], "pmid:123")
        self.assertEqual(fn[0]["evidence"][1]["kind"], "by_similarity")
        self.assertEqual(fn[0]["evidence"][1]["fromProtein"], "P68404")
        self.assertEqual(fn[1]["molecule"], "Isoform Beta-II")
        self.assertEqual(fn[1]["evidence"][0]["kind"], "curator_inference")

        loc = p["subcellularLocation"]
        self.assertEqual([s["text"] for s in loc], ["Cytoplasm", "Membrane", "Localizes to granules"])
        self.assertEqual(loc[0]["evidence"][0]["kind"], "by_similarity")
        self.assertEqual(loc[1]["topology"], "Peripheral membrane protein")
        self.assertEqual(loc[1]["orientation"], "Cytoplasmic")
        self.assertEqual({e["paperId"] for e in loc[1]["evidence"]}, {"pmid:456", "pmid:789"})
        self.assertEqual(loc[2]["note"], True)
        self.assertEqual(loc[2]["evidence"][0]["kind"], "author_statement")
        self.assertEqual(loc[2]["evidence"][0]["paperId"], "pmid:999")

        go = p["goCellularComponent"]
        self.assertEqual([g["id"] for g in go], ["GO:0005737", "GO:0005634"])
        self.assertEqual(go[0], {
            "id": "GO:0005737",
            "term": "cytoplasm",
            "code": "IDA",
            "assignedBy": "FlyBase",
            "paperIds": ["pmid:456"],
        })
        self.assertEqual(go[1]["code"], "HDA")
        self.assertEqual(go[1]["paperIds"], ["pmid:111"])
        self.assertEqual(
            p["paperIds"],
            ["pmid:456", "pmid:789", "pmid:999", "pmid:123", "pmid:111"],
        )

    def test_evidence_kinds_and_untagged(self):
        codes = {
            "ECO:0000269": "experimental",
            "ECO:0007744": "large_scale_experimental",
            "ECO:0000303": "author_statement",
            "ECO:0000305": "curator_inference",
            "ECO:0000250": "by_similarity",
            "ECO:0000255": "sequence_analysis",
            "ECO:0000312": "imported",
        }
        for code, kind in codes.items():
            out = proteins._evidence_items([{"evidenceCode": code}])
            self.assertEqual(out, [{"kind": kind, "eco": code}])
        self.assertEqual(proteins._evidence_items([]), [{"kind": "untagged"}])

    def test_go_terms_ignore_non_component_and_non_experimental_codes(self):
        terms = proteins._go_component_terms(ENTRY, 9606)
        self.assertEqual([t["code"] for t in terms], ["IDA", "HDA"])
        nonhuman = proteins._go_component_terms(ENTRY, 10090)
        self.assertEqual([t["paperIds"] for t in nonhuman], [[], []])

    def test_protein_candidate_has_no_annotations(self):
        cand = proteins._candidate(ENTRY, "synonym")
        self.assertEqual(cand["accession"], "P05771")
        self.assertEqual(cand["gene"], "PRKCB")
        self.assertEqual(cand["matchedBy"], "synonym")
        self.assertEqual(cand["organism"]["taxonId"], 9606)
        self.assertNotIn("function", cand)
        self.assertNotIn("subcellularLocation", cand)


class LookupTests(unittest.TestCase):
    def _url_is(self, url, suffix):
        return url.endswith(suffix)

    def test_gene_lookup_found_without_taxonomy_roundtrip(self):
        def handler(url, params):
            if url.endswith("/uniprotkb/search") and 'gene_exact:"RPUSD3"' in params.get("query", ""):
                return _FakeResponse(
                    {"results": [_entry("Q6P087", "RUSD3_HUMAN", "RPUSD3", "Mitochondrial mRNA pseudouridine synthase RPUSD3")]},
                    headers={"x-total-results": "1", "x-uniprot-release": "2026_04"},
                )
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("RPUSD3"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["matchedBy"], "gene")
        self.assertEqual(out["protein"]["accession"], "Q6P087")
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("organism_id:9606", fake.calls[0][1]["query"])

    def test_primary_gene_wins_over_synonym_match(self):
        primary = _entry("P1", "P1_HUMAN", "PRKCB", "Primary match")
        synonym = _entry("P2", "P2_HUMAN", "OTHER", "Synonym match")
        synonym["genes"][0]["synonyms"] = [{"value": "PRKCB"}]

        def handler(url, params):
            q = params.get("query", "")
            if url.endswith("/uniprotkb/search") and 'gene_exact:"PRKCB"' in q:
                return _FakeResponse(
                    {"results": [synonym, primary]},
                    headers={"x-total-results": "2", "x-uniprot-release": "2026_04"},
                )
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("PRKCB"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["accession"], "P1")
        self.assertEqual(out["protein"]["matchedBy"], "gene")

    def test_other_organism_only_match_is_ambiguous(self):
        other = _entry("M1", "M1_MOUSE", "Foo1", "Mouse protein")
        other["organism"] = {"taxonId": 10090, "scientificName": "Mus musculus", "commonName": "Mouse"}
        target_terms = "organism_id:9606"

        def handler(url, params):
            q = params.get("query", "")
            if url.endswith("/uniprotkb/search"):
                if "gene_exact:" in q and target_terms in q:
                    return _FakeResponse({"results": []}, headers={"x-total-results": "0", "x-uniprot-release": "2026_04"})
                if "protein_name:" in q and target_terms in q:
                    return _FakeResponse({"results": []}, headers={"x-total-results": "0", "x-uniprot-release": "2026_04"})
                if "gene_exact:" in q and target_terms not in q:
                    return _FakeResponse({"results": [other]}, headers={"x-total-results": "1", "x-uniprot-release": "2026_04"})
                raise AssertionError(f"unexpected query {q}")
            raise AssertionError(f"unexpected url {url}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("Foo1"))
        self.assertEqual(out["match"], "ambiguous")
        self.assertEqual(out["candidateCount"], 1)
        self.assertEqual(out["candidates"][0]["accession"], "M1")
        self.assertEqual(out["candidates"][0]["matchedBy"], "gene")

    def test_unknown_organism_is_rejected_before_lookup(self):
        def handler(url, params):
            if url.endswith("/taxonomy/search"):
                return _FakeResponse(
                    {"results": []},
                    headers={"x-total-results": "0"},
                )
            raise AssertionError(f"protein lookup must not start before organism check: {url}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            with self.assertRaises(proteins.InvalidOrganism):
                asyncio.run(proteins.lookup_protein("P05771", "NotARealOrganism"))

    def test_secondary_accession_follows_inactive_merge_target(self):
        inactive = {
            "entryType": "Inactive",
            "primaryAccession": "C5IFJ8",
            "inactiveReason": {"inactiveReasonType": "MERGED", "mergeDemergeTo": ["P05771"]},
        }

        def handler(url, params):
            if url.endswith("/uniprotkb/search") and 'accession:"C5IFJ8"' in params.get("query", ""):
                return _FakeResponse(
                    {"results": [inactive]},
                    headers={"x-total-results": "1", "x-uniprot-release": "2026_04"},
                )
            if url.endswith("/uniprotkb/P05771.json"):
                return _FakeResponse(ENTRY, headers={"x-uniprot-release": "2026_04"})
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("C5IFJ8"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["accession"], "P05771")
        self.assertEqual(out["protein"]["matchedBy"], "secondary_accession")

    def test_secondary_accession_in_active_search_result(self):
        target = _entry("P05771", "KPCB_HUMAN", "PRKCB", "Protein kinase C beta type")
        target["secondaryAccessions"] = ["C5IFJ8"]

        def handler(url, params):
            if url.endswith("/uniprotkb/search") and 'accession:"C5IFJ8"' in params.get("query", ""):
                return _FakeResponse(
                    {"results": [target]},
                    headers={"x-total-results": "1", "x-uniprot-release": "2026_04"},
                )
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("C5IFJ8"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["matchedBy"], "secondary_accession")

    def test_isoform_suffix_is_dropped(self):
        target = _entry("P05771", "KPCB_HUMAN", "PRKCB", "Protein kinase C beta type")

        def handler(url, params):
            if url.endswith("/uniprotkb/search") and 'accession:"P05771"' in params.get("query", ""):
                return _FakeResponse(
                    {"results": [target]},
                    headers={"x-total-results": "1", "x-uniprot-release": "2026_04"},
                )
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("P05771-2"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["matchedBy"], "accession")

    def test_entry_name_lookup(self):
        target = _entry("P05771", "KPCB_HUMAN", "PRKCB", "Protein kinase C beta type")

        def handler(url, params):
            if url.endswith("/uniprotkb/search") and 'id:"KPCB_HUMAN"' in params.get("query", ""):
                return _FakeResponse(
                    {"results": [target]},
                    headers={"x-total-results": "1", "x-uniprot-release": "2026_04"},
                )
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("KPCB_HUMAN"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["matchedBy"], "entry_name")

    def test_escape_term_strips_control_characters(self):
        self.assertEqual(proteins._escape_term("a\nb\x00c"), "a b c")


class OrganismResolutionTests(unittest.TestCase):
    def test_scientific_name_uses_fielded_query(self):
        def handler(url, params):
            if url.endswith("/taxonomy/search") and params.get("query") == 'scientific:"Escherichia coli"':
                return _FakeResponse(
                    {
                        "results": [
                            {"taxonId": 562, "scientificName": "Escherichia coli", "commonName": None, "rank": "species"},
                            {"taxonId": 37762, "scientificName": "Escherichia coli B", "rank": "strain"},
                        ]
                    }
                )
            raise AssertionError(f"unexpected taxonomy call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            taxon = asyncio.run(proteins._resolve_organism("Escherichia coli"))
        self.assertEqual(taxon, 562)

    def test_common_name_picks_unique_species_among_strains(self):
        def handler(url, params):
            q = params.get("query", "")
            if url.endswith("/taxonomy/search") and q == 'scientific:"Baker\x27s yeast"':
                return _FakeResponse({"results": []})
            if url.endswith("/taxonomy/search") and q == 'common:"Baker\x27s yeast"':
                return _FakeResponse(
                    {
                        "results": [
                            {"taxonId": 4932, "scientificName": "Saccharomyces cerevisiae", "commonName": "Baker's yeast", "rank": "species"},
                            {"taxonId": 285006, "scientificName": "Saccharomyces cerevisiae (strain RM11-1a)", "commonName": "Baker's yeast", "rank": "strain"},
                        ]
                    }
                )
            raise AssertionError(f"unexpected taxonomy call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            taxon = asyncio.run(proteins._resolve_organism("Baker's yeast"))
        self.assertEqual(taxon, 4932)
        self.assertEqual(len(fake.calls), 2)

    def test_common_name_shared_by_several_species_is_rejected(self):
        def handler(url, params):
            q = params.get("query", "")
            if url.endswith("/taxonomy/search") and q.startswith("scientific:"):
                return _FakeResponse({"results": []})
            if url.endswith("/taxonomy/search") and q == 'common:"Fruit fly"':
                return _FakeResponse(
                    {
                        "results": [
                            {"taxonId": 7216, "scientificName": "Drosophila ambigua", "commonName": "Fruit fly", "rank": "species"},
                            {"taxonId": 7217, "scientificName": "Drosophila ananassae", "commonName": "Fruit fly", "rank": "species"},
                        ]
                    }
                )
            raise AssertionError(f"unexpected taxonomy call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            with self.assertRaises(proteins.InvalidOrganism):
                asyncio.run(proteins._resolve_organism("Fruit fly"))

    def test_overflow_numeric_organism_is_rejected_without_http(self):
        fake = _FakeClient(lambda url, params: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))
        with mock.patch.object(proteins, "client", return_value=fake):
            with self.assertRaises(proteins.InvalidOrganism):
                asyncio.run(proteins.lookup_protein("P05771", "99999999999999999999"))
        self.assertEqual(fake.calls, [])

    def test_unicode_digit_organism_is_rejected_without_http(self):
        fake = _FakeClient(lambda url, params: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))
        with mock.patch.object(proteins, "client", return_value=fake):
            with self.assertRaises(proteins.InvalidOrganism):
                asyncio.run(proteins.lookup_protein("P05771", "\u00b2"))

    def test_numeric_organism_http_400_maps_to_invalid_organism(self):
        def handler(url, params):
            if url.endswith("/taxonomy/42"):
                return _FakeResponse({}, status=400)
            raise AssertionError(f"unexpected taxonomy call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            with self.assertRaises(proteins.InvalidOrganism):
                asyncio.run(proteins._resolve_organism("42"))


class IdentifierFallbackTests(unittest.TestCase):
    def test_accession_shaped_gene_symbol_falls_back_to_gene(self):
        target = _entry("Q9P2W7", "B3GA1_HUMAN", "B3GAT1", "Beta-1,3-glucuronyltransferase 1")

        def handler(url, params):
            q = params.get("query", "")
            if url.endswith("/uniprotkb/search") and q == '(accession:"B3GAT1")':
                return _FakeResponse({"results": []}, headers={"x-total-results": "0", "x-uniprot-release": "2026_04"})
            if url.endswith("/uniprotkb/search") and 'gene_exact:"B3GAT1"' in q:
                return _FakeResponse({"results": [target]}, headers={"x-total-results": "1", "x-uniprot-release": "2026_04"})
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("B3GAT1"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["matchedBy"], "gene")
        self.assertEqual(out["protein"]["accession"], "Q9P2W7")

    def test_entry_name_shaped_input_falls_back_to_gene(self):
        target = _entry("P00001", "P00001_HUMAN", "AB_CD", "Some protein")

        def handler(url, params):
            q = params.get("query", "")
            if url.endswith("/uniprotkb/search") and 'id:"AB_CD"' in q:
                return _FakeResponse({"results": []}, headers={"x-total-results": "0", "x-uniprot-release": "2026_04"})
            if url.endswith("/uniprotkb/search") and 'gene_exact:"AB_CD"' in q:
                return _FakeResponse({"results": [target]}, headers={"x-total-results": "1", "x-uniprot-release": "2026_04"})
            raise AssertionError(f"unexpected call {url} {params}")

        fake = _FakeClient(handler)
        with mock.patch.object(proteins, "client", return_value=fake):
            out = asyncio.run(proteins.lookup_protein("AB_CD"))
        self.assertEqual(out["match"], "found")
        self.assertEqual(out["protein"]["matchedBy"], "gene")


if __name__ == "__main__":
    unittest.main()
