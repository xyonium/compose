"""UniProt-backed protein lookup for the firecrawl research contract.

Implements ``GET /v2/research/proteins`` (mounted by fc-compat as
``GET /v2/search/research/proteins``) with the response shape consumed by
firecrawl-mcp's ``firecrawl_research_lookup_protein`` tool.  Only reviewed
UniProtKB/Swiss-Prot entries are returned; attribution follows UniProt's
CC BY 4.0 licence.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger("research-proxy.proteins")

UNIPROT_BASE = os.environ.get("UNIPROT_BASE_URL", "https://rest.uniprot.org").rstrip("/")
HTTP_TIMEOUT = float(os.environ.get("PROTEIN_HTTP_TIMEOUT_SECONDS", "10"))
NOTICE_TEMPLATE = (
    "Protein data from UniProtKB/Swiss-Prot release {release}. "
    "Copyright UniProt Consortium, https://www.uniprot.org. CC BY 4.0, "
    "https://creativecommons.org/licenses/by/4.0/. No warranty, see "
    "https://www.uniprot.org/help/license. Selected fields, reformatted."
)

# Canonical UniProt accession shapes (including the 10-character form), with
# an optional isoform suffix such as -2 that the lookup drops.
_ACCESSION_RE = re.compile(
    r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})(?:-[0-9]+)?$",
    re.IGNORECASE,
)
_ENTRY_NAME_RE = re.compile(r"^[A-Z0-9]{1,5}_[A-Z0-9]{1,5}$", re.IGNORECASE)
_ISOFORM_SUFFIX_RE = re.compile(r"-[0-9]+$")

_EVIDENCE_KINDS = {
    "ECO:0000269": "experimental",
    "ECO:0007744": "large_scale_experimental",
    "ECO:0000303": "author_statement",
    "ECO:0000305": "curator_inference",
    "ECO:0000250": "by_similarity",
    "ECO:0000255": "sequence_analysis",
    "ECO:0000312": "imported",
}
# GO evidence codes accepted for the cellular-component list (firecrawl docs).
_GO_COMPONENT_CODES = {"IDA", "HDA", "IPI", "IMP", "IEP", "EXP", "HTP", "IGI"}

_client: httpx.AsyncClient | None = None
_ORG_CACHE: dict[str, int] = {}


class InvalidQuery(ValueError):
    """The request contradicts the documented query contract (HTTP 400)."""


class InvalidOrganism(InvalidQuery):
    """The organism is unknown or ambiguous (HTTP 400 like InvalidQuery)."""


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(HTTP_TIMEOUT, connect=5.0))
    return _client


def _notice(release: str) -> str:
    return NOTICE_TEMPLATE.format(release=release)


def _escape_term(value: str) -> str:
    """Escape a value for placement inside UniProt's quoted query syntax."""
    value = re.sub(r"[\x00-\x1f\x7f]", " ", value)
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _header(value: Any, name: str, default: str) -> str:
    try:
        got = value.get(name)
    except Exception:
        got = None
    return str(got) if got is not None else default


def _reviewed(entry: dict[str, Any]) -> bool:
    return "reviewed (Swiss-Prot)" in str(entry.get("entryType") or "")


def _is_accession(value: str) -> bool:
    return bool(_ACCESSION_RE.match(value))


def _is_entry_name(value: str) -> bool:
    return bool(_ENTRY_NAME_RE.match(value))


def _strip_isoform(value: str) -> str:
    return _ISOFORM_SUFFIX_RE.sub("", value)


# --- entry field extraction -------------------------------------------------


def _genes(entry: dict[str, Any]) -> list[dict[str, Any]]:
    genes = entry.get("genes")
    return genes if isinstance(genes, list) else []


def _gene_name(entry: dict[str, Any]) -> str | None:
    for gene in _genes(entry):
        name = (((gene or {}).get("geneName") or {}).get("value") or "").strip()
        if name:
            return name
    return None


def _gene_synonyms(entry: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for gene in _genes(entry):
        for syn in (gene or {}).get("synonyms") or []:
            value = ((syn or {}).get("value") or "").strip()
            if value and value not in out:
                out.append(value)
    return out


def _protein_name(entry: dict[str, Any]) -> str:
    desc = entry.get("proteinDescription") or {}
    recommended = desc.get("recommendedName") or {}
    name = ((recommended.get("fullName") or {}).get("value") or "").strip()
    if name:
        return name
    for alt in desc.get("alternativeNames") or []:
        name = (((alt or {}).get("fullName") or {}).get("value") or "").strip()
        if name:
            return name
    for sub in desc.get("submissionNames") or []:
        name = (((sub or {}).get("fullName") or {}).get("value") or "").strip()
        if name:
            return name
    return str(entry.get("uniProtkbId") or entry.get("primaryAccession") or "")


def _all_protein_names(entry: dict[str, Any]) -> list[str]:
    """Recommended and alternative full names (not submission names)."""
    desc = entry.get("proteinDescription") or {}
    names: list[str] = []
    recommended = desc.get("recommendedName") or {}
    first = ((recommended.get("fullName") or {}).get("value") or "").strip()
    if first:
        names.append(first)
    for alt in desc.get("alternativeNames") or []:
        value = (((alt or {}).get("fullName") or {}).get("value") or "").strip()
        if value:
            names.append(value)
    return names


def _organism(entry: dict[str, Any]) -> dict[str, Any]:
    org = entry.get("organism") or {}
    result: dict[str, Any] = {
        "taxonId": org.get("taxonId"),
        "scientificName": org.get("scientificName") or "",
    }
    if org.get("commonName"):
        result["commonName"] = org["commonName"]
    return result


def _taxon_id(entry: dict[str, Any]) -> int | None:
    try:
        return int((entry.get("organism") or {}).get("taxonId"))
    except (TypeError, ValueError):
        return None


def _url(entry: dict[str, Any]) -> str:
    return f"https://www.uniprot.org/uniprotkb/{entry.get('primaryAccession') or ''}/entry"


def _candidate(entry: dict[str, Any], matched_by: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "accession": str(entry.get("primaryAccession") or ""),
        "entryName": str(entry.get("uniProtkbId") or ""),
    }
    gene = _gene_name(entry)
    if gene:
        out["gene"] = gene
    out["name"] = _protein_name(entry)
    out["organism"] = _organism(entry)
    out["matchedBy"] = matched_by
    return out


# --- evidence / statements --------------------------------------------------


def _evidence_items(evidences: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    raw = evidences if isinstance(evidences, list) else []
    if not raw:
        return [{"kind": "untagged"}]
    out: list[dict[str, Any]] = []
    for ev in raw:
        ev = ev or {}
        eco = str(ev.get("evidenceCode") or "").strip()
        kind = _EVIDENCE_KINDS.get(eco, "untagged")
        item: dict[str, Any] = {"kind": kind}
        if eco:
            item["eco"] = eco
        source = str(ev.get("source") or "")
        paper_id = str(ev.get("id") or "").strip()
        if source == "PubMed" and paper_id:
            item["paperId"] = f"pmid:{paper_id}"
        elif kind == "by_similarity" and source == "UniProtKB" and paper_id:
            item["fromProtein"] = paper_id
        out.append(item)
    return out


def _statement(
    text: str,
    evidence: list[dict[str, Any]] | None,
    *,
    note: bool = False,
    molecule: str | None = None,
    topology: str | None = None,
    orientation: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "text": text,
        "note": note,
        "evidence": _evidence_items(evidence),
    }
    if molecule:
        out["molecule"] = molecule
    if topology:
        out["topology"] = topology
    if orientation:
        out["orientation"] = orientation
    return out


def _subcellular_statements(entry: dict[str, Any]) -> list[dict[str, Any]]:
    statements: list[dict[str, Any]] = []
    for comment in entry.get("comments") or []:
        if (comment or {}).get("commentType") != "SUBCELLULAR LOCATION":
            continue
        molecule = comment.get("molecule") if isinstance(comment.get("molecule"), str) else None
        for loc in comment.get("subcellularLocations") or []:
            loc = loc or {}
            location = loc.get("location") or {}
            text = str(location.get("value") or "").strip()
            if not text:
                continue
            evidences: list[dict[str, Any]] = []
            for part in (location, loc.get("topology") or {}, loc.get("orientation") or {}):
                evidences.extend((part or {}).get("evidences") or [])
            statements.append(
                _statement(
                    text,
                    evidences,
                    note=False,
                    molecule=molecule,
                    topology=(loc.get("topology") or {}).get("value"),
                    orientation=(loc.get("orientation") or {}).get("value"),
                )
            )
        note = comment.get("note") or {}
        for text_obj in note.get("texts") or []:
            text = str((text_obj or {}).get("value") or "").strip()
            if text:
                statements.append(
                    _statement(
                        text,
                        (text_obj or {}).get("evidences") or [],
                        note=True,
                        molecule=molecule,
                    )
                )
    return statements


def _function_statements(entry: dict[str, Any]) -> list[dict[str, Any]]:
    statements: list[dict[str, Any]] = []
    for comment in entry.get("comments") or []:
        if (comment or {}).get("commentType") != "FUNCTION":
            continue
        molecule = comment.get("molecule") if isinstance(comment.get("molecule"), str) else None
        for text_obj in comment.get("texts") or []:
            text = str((text_obj or {}).get("value") or "").strip()
            if text:
                statements.append(
                    _statement(
                        text,
                        (text_obj or {}).get("evidences") or [],
                        note=False,
                        molecule=molecule,
                    )
                )
    return statements


def _go_component_terms(entry: dict[str, Any], taxon_id: int | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ref in entry.get("uniProtKBCrossReferences") or []:
        if (ref or {}).get("database") != "GO":
            continue
        props = {
            str((p or {}).get("key")): str((p or {}).get("value") or "")
            for p in ref.get("properties") or []
        }
        term_value = props.get("GoTerm", "")
        if not term_value.startswith("C:"):
            continue
        evidence_type = props.get("GoEvidenceType", "")
        if ":" in evidence_type:
            code, assigned_by = evidence_type.split(":", 1)
        else:
            code, assigned_by = evidence_type, ""
        if code not in _GO_COMPONENT_CODES:
            continue
        paper_ids: list[str] = []
        if taxon_id == 9606:
            for ev in ref.get("evidences") or []:
                ev = ev or {}
                paper_id = str(ev.get("id") or "").strip()
                if ev.get("source") == "PubMed" and paper_id:
                    value = f"pmid:{paper_id}"
                    if value not in paper_ids:
                        paper_ids.append(value)
        out.append(
            {
                "id": str(ref.get("id") or ""),
                "term": term_value[2:],
                "code": code,
                "assignedBy": assigned_by,
                "paperIds": paper_ids,
            }
        )
    return out


def _paper_ids(statements: list[dict[str, Any]], go_terms: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(paper_id: Any) -> None:
        if isinstance(paper_id, str) and paper_id and paper_id not in seen:
            seen.add(paper_id)
            out.append(paper_id)

    for statement in statements:
        for ev in statement.get("evidence") or []:
            add(ev.get("paperId"))
    for term in go_terms:
        for paper_id in term.get("paperIds") or []:
            add(paper_id)
    return out


def _protein_response(entry: dict[str, Any], matched_by: str, release: str) -> dict[str, Any]:
    location = _subcellular_statements(entry)
    function = _function_statements(entry)
    go_terms = _go_component_terms(entry, _taxon_id(entry))
    protein = _candidate(entry, matched_by)
    protein.update(
        {
            "synonyms": _gene_synonyms(entry),
            "url": _url(entry),
            "subcellularLocation": location,
            "function": function,
            "goCellularComponent": go_terms,
            "paperIds": _paper_ids(location + function, go_terms),
        }
    )
    return {
        "success": True,
        "release": release,
        "match": "found",
        "protein": protein,
        "notice": _notice(release),
    }


def _ambiguous_response(
    entries: list[dict[str, Any]], matched_by: str, release: str
) -> dict[str, Any]:
    candidates = [_candidate(entry, matched_by) for entry in entries]
    return {
        "success": True,
        "release": release,
        "match": "ambiguous",
        "candidates": candidates[:10],
        "candidateCount": len(candidates),
        "notice": _notice(release),
    }


def _not_found_response(release: str) -> dict[str, Any]:
    return {
        "success": True,
        "release": release,
        "match": "not_found",
        "notice": _notice(release),
    }


# --- UniProt HTTP -----------------------------------------------------------


async def _search(query: str, size: int = 50) -> tuple[list[dict[str, Any]], str]:
    resp = await client().get(
        f"{UNIPROT_BASE}/uniprotkb/search",
        params={"query": query, "format": "json", "size": size},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    results = data.get("results") if isinstance(data, dict) else []
    release = _header(resp.headers, "x-uniprot-release", "unknown")
    return (results if isinstance(results, list) else []), release


async def _fetch_entry(accession: str) -> tuple[dict[str, Any] | None, str]:
    resp = await client().get(
        f"{UNIPROT_BASE}/uniprotkb/{quote(accession, safe='')}.json",
        timeout=HTTP_TIMEOUT,
    )
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) == 404:
            return None, _header(resp.headers, "x-uniprot-release", "unknown")
        raise
    data = resp.json()
    release = _header(resp.headers, "x-uniprot-release", "unknown")
    return (data if isinstance(data, dict) else None), release


async def _resolve_organism(organism: str | None) -> int:
    raw = "9606" if organism is None else str(organism).strip()
    if not raw:
        raise InvalidQuery("organism must not be empty")
    if raw == "9606":
        return 9606
    if raw.isdigit():
        if not raw.isascii():
            raise InvalidOrganism(
                f'unknown organism "{raw}"; pass an NCBI taxon id, scientific name, or UniProt common name'
            )
        try:
            taxon_value = int(raw)
        except ValueError as exc:
            raise InvalidOrganism(
                f'unknown organism "{raw}"; pass an NCBI taxon id, scientific name, or UniProt common name'
            ) from exc
        if taxon_value < 1 or taxon_value > 2**31 - 1:
            raise InvalidOrganism(
                f'unknown organism "{raw}"; pass an NCBI taxon id, scientific name, or UniProt common name'
            )
        raw = str(taxon_value)
        if raw in _ORG_CACHE:
            return _ORG_CACHE[raw]
        resp = await client().get(
            f"{UNIPROT_BASE}/taxonomy/{raw}",
            timeout=HTTP_TIMEOUT,
        )
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) in (400, 404):
                raise InvalidOrganism(
                    f'unknown organism "{raw}"; pass an NCBI taxon id, scientific name, or UniProt common name'
                ) from exc
            raise
        data = resp.json()
        taxon = data.get("taxonId") if isinstance(data, dict) else None
        if taxon is None:
            raise InvalidOrganism(f'unknown organism "{raw}"')
        _ORG_CACHE[raw] = int(taxon)
        return int(taxon)

    key = raw.casefold()
    if key in _ORG_CACHE:
        return _ORG_CACHE[key]

    async def search(field: str) -> dict[int, dict[str, Any]]:
        resp = await client().get(
            f"{UNIPROT_BASE}/taxonomy/search",
            params={
                "query": f'{field}:"{_escape_term(raw)}"',
                "format": "json",
                "size": 100,
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        results = data.get("results") if isinstance(data, dict) else []
        found: dict[int, dict[str, Any]] = {}
        for item in results or []:
            item = item or {}
            if field == "scientific":
                matched = str(item.get("scientificName") or "").casefold() == key
            else:
                matched = str(item.get("commonName") or "").casefold() == key
            if not matched:
                continue
            try:
                taxon = int(item.get("taxonId"))
            except (TypeError, ValueError):
                continue
            found.setdefault(taxon, item)
        return found

    matches = await search("scientific")
    if not matches:
        matches = await search("common")

    def choose(candidates: dict[int, dict[str, Any]]) -> int | None:
        if len(candidates) == 1:
            return next(iter(candidates))
        species = [
            taxon
            for taxon, item in candidates.items()
            if str((item or {}).get("rank") or "").casefold() == "species"
        ]
        if len(species) == 1:
            return species[0]
        return None

    chosen = choose(matches)
    if chosen is not None:
        _ORG_CACHE[key] = chosen
        return chosen

    if len(matches) > 1:
        examples = "; ".join(
            f"{taxon_id} {str(item.get('scientificName') or '')}".strip()
            for taxon_id, item in list(matches.items())[:5]
        )
        raise InvalidOrganism(
            f'organism name "{raw}" matches {len(matches)} taxa ({examples}); '
            "pass an NCBI taxon id or scientific name"
        )
    if len(matches) == 1:
        return next(iter(matches))
    raise InvalidOrganism(
        f'unknown organism "{raw}"; pass an NCBI taxon id, scientific name, or UniProt common name'
    )


# --- lookup resolution ------------------------------------------------------


def _org_clause(taxon_id: int | None) -> str:
    return f" AND organism_id:{int(taxon_id)}" if taxon_id is not None else ""


def _search_gene(entry_list: list[dict[str, Any]], term: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    target = term.casefold()
    primary: list[dict[str, Any]] = []
    synonyms: list[dict[str, Any]] = []
    for entry in entry_list:
        if not _reviewed(entry):
            continue
        primary_names = [
            str(((g or {}).get("geneName") or {}).get("value") or "").casefold()
            for g in _genes(entry)
        ]
        synonym_names = [
            str((s or {}).get("value") or "").casefold()
            for g in _genes(entry)
            for s in (g or {}).get("synonyms") or []
        ]
        if target in primary_names:
            primary.append(entry)
        elif target in synonym_names:
            synonyms.append(entry)
    return primary, synonyms


def _search_names(entry_list: list[dict[str, Any]], term: str) -> list[dict[str, Any]]:
    target = term.casefold()
    return [
        entry
        for entry in entry_list
        if _reviewed(entry)
        and any(name.casefold() == target for name in _all_protein_names(entry))
    ]


async def _lookup_gene_or_name(
    term: str, taxon_id: int | None, *, other_organisms: bool
) -> dict[str, Any]:
    gene_entries, release = await _search(
        f'(gene_exact:"{_escape_term(term)}") AND reviewed:true{_org_clause(taxon_id)}',
        100,
    )
    primary, synonyms = _search_gene(gene_entries, term)
    if primary:
        entries, matched_by = primary, "gene"
    elif synonyms:
        entries, matched_by = synonyms, "synonym"
    else:
        name_entries, release = await _search(
            f'(protein_name:"{_escape_term(term)}") AND reviewed:true{_org_clause(taxon_id)}',
            100,
        )
        entries = _search_names(name_entries, term)
        matched_by = "name"

    if entries:
        if not other_organisms and len(entries) == 1:
            return _protein_response(entries[0], matched_by, release)
        return _ambiguous_response(entries, matched_by, release)

    if not other_organisms:
        return await _lookup_gene_or_name(term, None, other_organisms=True)
    return _not_found_response(release)


async def _lookup_accession(base: str) -> dict[str, Any]:
    entries, release = await _search(f'(accession:"{_escape_term(base)}")', 20)

    primary_hits: list[dict[str, Any]] = []
    secondary_hits: list[dict[str, Any]] = []
    target_accessions: list[str] = []
    for entry in entries:
        entry = entry or {}
        primary = str(entry.get("primaryAccession") or "")
        if _reviewed(entry) and primary.casefold() == base.casefold():
            primary_hits.append(entry)
            continue
        if _reviewed(entry) and base.casefold() in {
            str(a).casefold() for a in entry.get("secondaryAccessions") or []
        }:
            secondary_hits.append(entry)
            continue
        inactive = entry.get("inactiveReason") or {}
        for target in inactive.get("mergeDemergeTo") or []:
            target = str(target or "").strip()
            if target and target not in target_accessions:
                target_accessions.append(target)

    if primary_hits:
        if len(primary_hits) == 1:
            return _protein_response(primary_hits[0], "accession", release)
        return _ambiguous_response(primary_hits, "accession", release)
    if secondary_hits:
        if len(secondary_hits) == 1:
            return _protein_response(secondary_hits[0], "secondary_accession", release)
        return _ambiguous_response(secondary_hits, "secondary_accession", release)

    resolved: list[tuple[dict[str, Any], str]] = []
    for target in target_accessions:
        fetched, target_release = await _fetch_entry(target)
        if fetched and _reviewed(fetched):
            resolved.append((fetched, target_release))
            if target_release != "unknown":
                release = target_release

    if resolved:
        if len(resolved) == 1:
            return _protein_response(resolved[0][0], "secondary_accession", release)
        return _ambiguous_response(
            [entry for entry, _ in resolved], "secondary_accession", release
        )
    return _not_found_response(release)


async def _lookup_entry_name(name: str) -> dict[str, Any]:
    entries, release = await _search(
        f'(id:"{_escape_term(name.upper())}") AND reviewed:true', 20
    )
    exact = [
        entry
        for entry in entries
        if _reviewed(entry)
        and str(entry.get("uniProtkbId") or "").casefold() == name.casefold()
    ]
    if len(exact) == 1:
        return _protein_response(exact[0], "entry_name", release)
    if exact:
        return _ambiguous_response(exact, "entry_name", release)
    return _not_found_response(release)


async def lookup_protein(protein: str, organism: str | None = None) -> dict[str, Any]:
    """Look up one reviewed UniProtKB/Swiss-Prot entry."""
    raw = str(protein or "").strip()
    if not raw or len(raw) > 200:
        raise InvalidQuery("protein must be between 1 and 200 characters")
    taxon_id = await _resolve_organism(organism)

    if _is_accession(raw):
        has_isoform_suffix = bool(_ISOFORM_SUFFIX_RE.search(raw))
        result = await _lookup_accession(_strip_isoform(raw))
        # Real gene symbols can look like accessions (for example B3GAT1).
        # Only an explicitly suffixed accession is unambiguously an isoform ID;
        # otherwise a miss falls through to the gene/protein-name lookup.
        if result.get("match") == "not_found" and not has_isoform_suffix:
            return await _lookup_gene_or_name(raw, taxon_id, other_organisms=False)
        return result
    if _is_entry_name(raw):
        result = await _lookup_entry_name(raw)
        if result.get("match") == "not_found":
            return await _lookup_gene_or_name(raw, taxon_id, other_organisms=False)
        return result
    return await _lookup_gene_or_name(raw, taxon_id, other_organisms=False)
