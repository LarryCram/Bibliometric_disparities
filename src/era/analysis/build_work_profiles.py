"""Export one row per canonical ERA 2018 work with everything useful for classifying it.

Built for use outside this project (e.g. mapping works to ANZSRC FoR with the
ResearchClassification resolver), so it gathers every disciplinary signal we
hold for a work in one place:

- ERA:      submitting HEPs (+ ROR ids), title, year, DOI/ISBN/ISSN, outlet,
            publisher, output type, ERA journal id and that journal's FoR 2008
            codes from the ERA 2018 Journal List.
- OpenAlex: matched work id (Oct26 snapshot), title, type, language, venue,
            primary topic -> subfield -> field -> domain (ids and names), all
            scored topics, keywords, SDGs, MeSH, abstract, citations, FWCI.
- Scopus:   matched EID and title.
- Trove:    matched work id, title, category, subject headings, abstract.
- FOR2020:  ANZSRC FOR2020 codes per work (4-digit where possible), added by
            era.analysis.assign_for2020 -- see that module for the sources used.

Output: data/era_work_profiles.parquet (gitignored).

Run:  python -m era.analysis.build_work_profiles
"""

from __future__ import annotations

import json
import time

import diskcache
import duckdb
import openpyxl

from era.config import DATA_DIR, DUCKDB_TMP, M_DRIVE, OPENALEX_SNAPSHOT, PROJECT_ROOT, TROVE_DIR

OUT = DATA_DIR / "era_work_profiles.parquet"
CANONICAL = DATA_DIR / "era_research_outputs_canonical.parquet"
SYNTHESIS = DATA_DIR / "era_multi_index_synthesis.parquet"
TROVE_MATCHES = DATA_DIR / "era_trove_canonical_matches.parquet"
JOURNAL_LIST = PROJECT_ROOT / "data_persisted" / "ERA 2018 Journal List.xlsx"
HEP_ROR = PROJECT_ROOT / "analysis" / "era_institution_ror_lookup.csv"

OAX = M_DRIVE / OPENALEX_SNAPSHOT
RAW_WORKS = OAX / "parquet" / "works" / "*" / "*.parquet"
ABSTRACTS = OAX / "parquet_converted" / "compact" / "work_abstracts" / "*.parquet"


def log(msg: str, t0: float) -> None:
    print(f"[{time.time() - t0:7.1f}s] {msg}", flush=True)


def load_journal_for(con: duckdb.DuckDBPyConnection) -> None:
    wb = openpyxl.load_workbook(JOURNAL_LIST, read_only=True)
    rows = list(wb["ERA 2018 Journal List"].iter_rows(values_only=True))[1:]
    con.execute("CREATE TEMP TABLE journal_for (era_journal_id VARCHAR, ord INT, code VARCHAR, name VARCHAR)")
    con.executemany(
        "INSERT INTO journal_for VALUES (?, ?, ?, ?)",
        [
            (str(r[0]), i, str(code), name)
            for r in rows if r[0]
            for i, (code, name) in enumerate(((r[3], r[4]), (r[5], r[6]), (r[7], r[8])), 1)
            if code
        ],
    )


def load_trove_records(con: duckdb.DuckDBPyConnection, work_ids: set[str]) -> int:
    """Collect subject headings, abstract and types for matched Trove works from the API cache."""
    found: dict[str, dict] = {}

    def walk(o):
        if isinstance(o, dict):
            wid = str(o.get("id", ""))
            if wid in work_ids and "/work/" in str(o.get("troveUrl", "")):
                rec = found.setdefault(wid, {"subjects": [], "abstract": None, "types": []})
                for s in o.get("subject") or []:
                    if isinstance(s, str) and s not in rec["subjects"]:
                        rec["subjects"].append(s)
                for t in o.get("type") or []:
                    if isinstance(t, str) and t not in rec["types"]:
                        rec["types"].append(t)
                ab = o.get("abstract")
                if isinstance(ab, list):
                    ab = " ".join(a for a in ab if isinstance(a, str))
                if isinstance(ab, str) and ab and not rec["abstract"]:
                    rec["abstract"] = ab
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    cache = diskcache.Cache(str(TROVE_DIR))
    for key in cache.iterkeys():
        v = cache.get(key)
        if isinstance(v, (bytes, str)):
            try:
                v = json.loads(v)
            except (ValueError, TypeError):
                continue
        walk(v)

    con.execute(
        "CREATE TEMP TABLE trove_rec (trove_work_id VARCHAR, trove_subjects VARCHAR[], "
        "trove_abstract VARCHAR, trove_types VARCHAR[])"
    )
    con.executemany(
        "INSERT INTO trove_rec VALUES (?, ?, ?, ?)",
        [(k, r["subjects"] or None, r["abstract"], r["types"] or None) for k, r in found.items()],
    )
    return len(found)


def main() -> None:
    t0 = time.time()
    con = duckdb.connect()
    con.execute("PRAGMA memory_limit='40GB'")
    DUCKDB_TMP.mkdir(parents=True, exist_ok=True)
    con.execute(f"PRAGMA temp_directory='{DUCKDB_TMP}'")

    load_journal_for(con)
    con.execute(f"CREATE TEMP TABLE hep_ror AS SELECT era_institution_name hep, ror_id FROM read_csv('{HEP_ROR}')")
    log("Loaded journal FoR codes and HEP RORs", t0)

    con.execute(f"""
        CREATE TEMP TABLE oax_ids AS
        SELECT DISTINCT openalex_id, 'https://openalex.org/W' || openalex_id AS oax_url
        FROM '{SYNTHESIS}' WHERE openalex_id IS NOT NULL
    """)
    log(f"Scanning raw OpenAlex works for {con.sql('SELECT count(*) FROM oax_ids').fetchone()[0]:,} ids ...", t0)
    con.execute(f"""
        CREATE TEMP TABLE oax AS
        SELECT DISTINCT ON (i.openalex_id)
            i.openalex_id,
            w.display_name AS oax_title,
            w.type AS oax_type,
            w.language AS oax_language,
            w.publication_year AS oax_year,
            w.primary_location.source.id AS oax_source_id,
            w.primary_location.source.display_name AS oax_source_name,
            w.primary_location.source.type AS oax_source_type,
            w.primary_location.source.issn_l AS oax_source_issn_l,
            replace(w.primary_topic.id, 'https://openalex.org/T', '') AS oax_topic_id,
            w.primary_topic.display_name AS oax_topic,
            w.primary_topic.score AS oax_topic_score,
            replace(w.primary_topic.subfield.id, 'https://openalex.org/subfields/', '') AS oax_subfield_id,
            w.primary_topic.subfield.display_name AS oax_subfield,
            replace(w.primary_topic.field.id, 'https://openalex.org/fields/', '') AS oax_field_id,
            w.primary_topic.field.display_name AS oax_field,
            replace(w.primary_topic.domain.id, 'https://openalex.org/domains/', '') AS oax_domain_id,
            w.primary_topic.domain.display_name AS oax_domain,
            list_transform(w.topics, t -> {{
                'topic_id': replace(t.id, 'https://openalex.org/T', ''), 'topic': t.display_name, 'score': t.score,
                'subfield_id': replace(t.subfield.id, 'https://openalex.org/subfields/', ''), 'subfield': t.subfield.display_name,
                'field_id': replace(t.field.id, 'https://openalex.org/fields/', ''), 'field': t.field.display_name,
                'domain_id': replace(t.domain.id, 'https://openalex.org/domains/', ''), 'domain': t.domain.display_name
            }}) AS oax_topics,
            list_transform(w.keywords, k -> {{'keyword': k.display_name, 'score': k.score}}) AS oax_keywords,
            list_transform(w.sustainable_development_goals, s -> {{
                'sdg_id': replace(s.id, 'https://metadata.un.org/sdg/', ''), 'sdg': s.display_name, 'score': s.score
            }}) AS oax_sdgs,
            list_distinct(list_transform(w.mesh, m -> m.descriptor_name)) AS oax_mesh,
            w.cited_by_count AS oax_cited_by_count,
            w.fwci AS oax_fwci
        FROM read_parquet('{RAW_WORKS}') w
        JOIN oax_ids i ON w.id = i.oax_url
        ORDER BY i.openalex_id, w.updated_date DESC
    """)
    log(f"OpenAlex metadata for {con.sql('SELECT count(*) FROM oax').fetchone()[0]:,} works", t0)

    con.execute(f"""
        CREATE TEMP TABLE oax_abs AS
        SELECT a.work_idx AS openalex_id, any_value(a.abstract) AS oax_abstract
        FROM read_parquet('{ABSTRACTS}') a SEMI JOIN oax_ids i ON a.work_idx = i.openalex_id
        WHERE a.abstract IS NOT NULL AND a.abstract <> ''
        GROUP BY 1
    """)
    log(f"OpenAlex abstracts for {con.sql('SELECT count(*) FROM oax_abs').fetchone()[0]:,} works", t0)

    trove_ids = {r[0] for r in con.sql(
        f"SELECT DISTINCT trove_work_id FROM '{TROVE_MATCHES}' WHERE trove_matched AND trove_work_id IS NOT NULL"
    ).fetchall()}
    n = load_trove_records(con, trove_ids)
    log(f"Trove records recovered from cache for {n:,} of {len(trove_ids):,} matched works", t0)

    con.execute(f"""
        COPY (
        WITH c AS (SELECT * FROM '{CANONICAL}'),
        heps AS (
            SELECT c.canonical_id, list_sort(list_distinct(c.institutions)) AS heps
            FROM c
        ),
        rors AS (
            SELECT u.canonical_id, list(r.ror_id ORDER BY u.hep) AS hep_rors
            FROM (SELECT canonical_id, unnest(heps) AS hep FROM heps) u
            LEFT JOIN hep_ror r ON r.hep = u.hep
            GROUP BY 1
        ),
        jfor AS (
            SELECT c.canonical_id,
                   list(j.code ORDER BY j.ord) AS era_journal_for2008,
                   list(j.name ORDER BY j.ord) AS era_journal_for2008_names,
                   list_sort(list_distinct(list(left(j.code, 2)) FILTER (WHERE j.code <> 'MD'))) AS era_journal_for2008_divisions
            FROM c JOIN journal_for j ON j.era_journal_id = c.era_journal_id
            WHERE c.research_output_type = 'Journal Article'
            GROUP BY 1
        ),
        trove AS (
            SELECT DISTINCT ON (canonical_id) canonical_id, match_tier AS trove_match_tier,
                   trove_work_id, trove_url, trove_title, trove_category
            FROM '{TROVE_MATCHES}' WHERE trove_matched
            ORDER BY canonical_id, trove_rank NULLS LAST
        )
        SELECT
            c.canonical_id,
            c.research_output_type,
            c.title AS era_title,
            c.reference_year AS era_year,
            c.doi AS era_doi,
            c.isbn AS era_isbn,
            c.issn AS era_issn,
            c.outlet AS era_outlet,
            c.publisher AS era_publisher,
            c.place_of_publication AS era_place_of_publication,
            c.journal_title AS era_journal_title,
            c.conference_name AS era_conference_name,
            c.category_type AS era_category_type,
            c.era_journal_id,
            c.era_conference_id,
            jfor.era_journal_for2008,
            jfor.era_journal_for2008_names,
            coalesce(jfor.era_journal_for2008_divisions, []) AS era_journal_for2008_divisions,
            coalesce(list_contains(jfor.era_journal_for2008, 'MD'), false) AS era_journal_is_md,
            heps.heps,
            rors.hep_rors,
            len(heps.heps) AS n_heps,
            c.n_submissions,
            c.source_ids AS era_submission_ids,
            s.in_openalex,
            s.oa_match_tier AS oax_match_tier,
            CASE WHEN s.openalex_id IS NOT NULL THEN 'W' || s.openalex_id END AS openalex_id,
            s.oax_doi,
            o.* EXCLUDE (openalex_id),
            ab.oax_abstract,
            s.in_scopus,
            s.scopus_match_tier,
            s.scopus_eid,
            s.scopus_title,
            s.scopus_citedby_count,
            s.in_trove,
            t.trove_match_tier,
            t.trove_work_id,
            t.trove_url,
            t.trove_title,
            t.trove_category,
            tr.trove_types,
            tr.trove_subjects,
            tr.trove_abstract
        FROM c
        JOIN heps USING (canonical_id)
        JOIN rors USING (canonical_id)
        LEFT JOIN jfor USING (canonical_id)
        LEFT JOIN '{SYNTHESIS}' s USING (canonical_id)
        LEFT JOIN oax o ON o.openalex_id = s.openalex_id
        LEFT JOIN oax_abs ab ON ab.openalex_id = s.openalex_id
        LEFT JOIN trove t USING (canonical_id)
        LEFT JOIN trove_rec tr ON tr.trove_work_id = t.trove_work_id
        ORDER BY c.canonical_id
        ) TO '{OUT}' (FORMAT parquet, COMPRESSION zstd)
    """)
    log(f"Wrote {OUT}", t0)

    from era.analysis.assign_for2020 import add_for2020
    add_for2020(OUT)
    log("Added FOR2020 columns", t0)

    print(con.sql(f"""
        SELECT count(*) works,
               count(*) FILTER (WHERE len(era_journal_for2008_divisions) > 0) era_for_disc,
               count(openalex_id) oax_matched,
               count(oax_field_id) oax_field,
               count(oax_abstract) oax_abstract,
               count(trove_work_id) trove_matched,
               count(trove_subjects) trove_subjects,
               count(*) FILTER (WHERE len(era_journal_for2008_divisions) > 0 OR oax_field_id IS NOT NULL
                                OR trove_subjects IS NOT NULL) any_discipline_signal
        FROM '{OUT}'
    """))


if __name__ == "__main__":
    main()
