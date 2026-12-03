"""Find OpenAlex records for ERA works that have no FOR2020 evidence, by exact title.

The original ERA -> OpenAlex matching ran on exports that mostly hold journal
articles, so book chapters and other outputs that OpenAlex types as "other",
"book-chapter" and so on were often missed (e.g. Wiley companion chapters).
This pass matches the still-uncoded works (no FOR2020 code, or coded only by
era.analysis.title_classifier) against every OpenAlex Oct26 work:

1. Exact normalised title (lower case, accents stripped, punctuation removed),
   publication year within +-2 of the ERA year. Titles under 25 characters
   ("Introduction") are skipped as not identifying. With several candidates,
   prefer an OpenAlex type that suits the ERA type, then the nearest year,
   then the strongest primary topic.
2. A matched record with no topics (common for book chapters) takes the
   primary topic of its parent book, found by stripping the chapter suffix
   from its DOI (Wiley ".ch3", Springer "_5", Routledge "-5").

Output: data/era_oax_title_rematch.parquet, one row per matched work with the
OpenAlex work id, its primary-topic subfield and how it was found. Used by
era.analysis.assign_for2020 as the source `oax_title_rematch`.

    python -m era.analysis.oax_title_rematch
"""

from __future__ import annotations

import time

import duckdb

from era.config import DATA_DIR, DUCKDB_TMP, M_DRIVE, OPENALEX_SNAPSHOT

PROFILES = DATA_DIR / "era_work_profiles.parquet"
OUT = DATA_DIR / "era_oax_title_rematch.parquet"
OAX = M_DRIVE / OPENALEX_SNAPSHOT / "parquet_converted"
WORKS = OAX / "works" / "*.parquet"
TOPICS = OAX / "compact" / "work_topics" / "*.parquet"
MIN_TITLE_CHARS = 25

NORM = "trim(regexp_replace(lower(strip_accents({x})), '[^a-z0-9]+', ' ', 'g'))"
DOI = "regexp_replace(lower({x}), '^https?://(dx\\.)?doi\\.org/', '')"
# OpenAlex types that suit each ERA output type (lower rank = better).
TYPE_RANK = """CASE
    WHEN u.research_output_type = 'Book Chapter' AND w.type IN ('book-chapter', 'other') THEN 0
    WHEN u.research_output_type = 'Book' AND w.type = 'book' THEN 0
    WHEN u.research_output_type = 'Conference Publication' AND w.type IN ('conference-paper', 'article') THEN 0
    WHEN u.research_output_type = 'Research Report for External Body' AND w.type IN ('report', 'other') THEN 0
    WHEN u.research_output_type = 'Journal Article' AND w.type = 'article' THEN 0
    WHEN w.type IN ('paratext', 'book-review', 'erratum', 'retraction') THEN 2
    ELSE 1 END"""


def main() -> None:
    t0 = time.time()
    con = duckdb.connect()
    con.execute(f"SET threads=16; SET memory_limit='40GB'; SET temp_directory='{DUCKDB_TMP}'")
    con.execute(f"""CREATE TABLE u AS
        SELECT canonical_id, research_output_type, era_year, {NORM.format(x='era_title')} nt
        FROM '{PROFILES}'
        WHERE (for2020_codes IS NULL OR for2020_source IN ('title_classifier', 'oax_title_rematch'))
          AND length({NORM.format(x='era_title')}) >= {MIN_TITLE_CHARS}""")
    con.execute(f"""CREATE TABLE cand AS
        SELECT u.canonical_id, u.research_output_type, u.era_year, w.work_idx, w.type, w.publication_year,
               {DOI.format(x='w.doi')} doi
        FROM u JOIN (SELECT work_idx, type, publication_year, doi, {NORM.format(x='title')} nt
                     FROM '{WORKS}' WHERE publication_year BETWEEN 2005 AND 2020 AND title IS NOT NULL) w
          ON w.nt = u.nt AND abs(w.publication_year - u.era_year) <= 2""")
    print(f"Title candidates for {con.sql('SELECT count(DISTINCT canonical_id) FROM cand').fetchone()[0]:,} "
          f"of {con.sql('SELECT count(*) FROM u').fetchone()[0]:,} works  [{time.time() - t0:.0f}s]")

    # Parent books of candidates, via the DOI with its chapter suffix removed.
    con.execute("""CREATE TABLE cand2 AS SELECT *,
        CASE WHEN regexp_matches(doi, '\\.ch\\d+$') THEN regexp_replace(doi, '\\.ch\\d+$', '')
             WHEN regexp_matches(doi, '^10\\.1007/978[0-9-]+_\\d+$') THEN regexp_replace(doi, '_\\d+$', '')
             WHEN regexp_matches(doi, '^10\\.4324/[0-9]+-\\d+$') THEN regexp_replace(doi, '-\\d+$', '')
        END parent_doi FROM cand""")
    con.execute(f"""CREATE TABLE parent AS SELECT work_idx parent_idx, {DOI.format(x='doi')} parent_doi
        FROM '{WORKS}' WHERE doi IS NOT NULL
          AND {DOI.format(x='doi')} IN (SELECT parent_doi FROM cand2 WHERE parent_doi IS NOT NULL)""")
    con.execute(f"""CREATE TABLE prim AS
        SELECT work_idx, arg_max(topic_idx, score) topic_idx, arg_max(subfield_idx, score) subfield_idx,
               arg_max(subfield_name, score) subfield_name, max(score) score
        FROM '{TOPICS}'
        WHERE work_idx IN (SELECT work_idx FROM cand UNION SELECT parent_idx FROM parent)
        GROUP BY 1""")
    con.execute(f"""COPY (
        SELECT canonical_id, 'W' || c.work_idx AS openalex_id, c.type AS oax_type, c.doi,
               coalesce(t.subfield_idx, pt.subfield_idx)::VARCHAR AS subfield_id,
               coalesce(t.subfield_name, pt.subfield_name) AS subfield,
               coalesce(t.topic_idx, pt.topic_idx) AS topic_id,
               coalesce(t.score, pt.score) AS topic_score,
               CASE WHEN t.work_idx IS NOT NULL THEN 'title_match' ELSE 'title_match_parent_book' END AS how,
               CASE WHEN t.work_idx IS NULL THEN 'W' || p.parent_idx END AS parent_openalex_id,
               count(*) OVER (PARTITION BY canonical_id) AS n_candidates
        FROM cand2 c
        LEFT JOIN prim t ON t.work_idx = c.work_idx
        LEFT JOIN parent p ON p.parent_doi = c.parent_doi
        LEFT JOIN prim pt ON pt.work_idx = p.parent_idx
        JOIN u USING (canonical_id)
        WHERE coalesce(t.subfield_idx, pt.subfield_idx) IS NOT NULL
        QUALIFY row_number() OVER (PARTITION BY canonical_id ORDER BY
            {TYPE_RANK.replace('w.type', 'c.type').replace('u.research_output_type', 'c.research_output_type')},
            abs(c.publication_year - c.era_year), t.work_idx IS NULL, coalesce(t.score, pt.score) DESC, c.work_idx) = 1
        ORDER BY canonical_id
    ) TO '{OUT}' (FORMAT parquet, COMPRESSION zstd)""")
    print(con.sql(f"""SELECT how, count(*) works, count(*) FILTER (WHERE n_candidates > 1) had_several
        FROM '{OUT}' GROUP BY ROLLUP (how) ORDER BY works DESC"""))
    print(f"Wrote {OUT}  [{time.time() - t0:.0f}s]")


if __name__ == "__main__":
    main()
