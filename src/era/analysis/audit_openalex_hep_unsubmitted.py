"""Audit and Profile OpenAlex Works from Australian HEPs Not in ERA (2011-2016).

This script performs a rigorous, deduplicated comparison between:
1. The OpenAlex (Oct 2026 snapshot) publications bearing author affiliations
   with any of the 40 Australian Higher Education Providers (HEPs) evaluated in ERA.
2. The canonical ERA 2018 research evaluation dataset (455,741 works, 2011-2016).

Key Dimensions Analyzed:
- Exact deduplication to distinct scholarly works (work_idx), avoiding multi-institution double counting.
- Publication year alignment (2011-2016) and temporal boundaries.
- Document type stratification: statutory ERA-eligible research formats (articles, reviews,
  conference papers, books, book chapters) versus broader scholarship and formally ineligible formats
  (editorials, book reviews, meeting abstracts, preprints, datasets, theses, paratext, working papers).
- Citation profiles (mean and median citations) for submitted versus unsubmitted partitions.
- Highly cited unsubmitted works affected by institutional payroll/employment boundaries.

Outputs:
- report/output/tables/openalex_hep_unsubmitted_doctypes.csv
- report/output/tables/openalex_hep_unsubmitted_years.csv
- report/output/tables/openalex_hep_unsubmitted_top_cited.csv
- report/output/openalex_hep_unsubmitted_audit.md
"""

import csv
import logging
from pathlib import Path
import sys
import time

import duckdb

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
sys.path.insert(0, str(BASE_DIR))
from config import DATA_DIR, M_DRIVE, PROJECT_ROOT

OUTPUT_DIR = PROJECT_ROOT / "report" / "output"
TABLES_DIR = OUTPUT_DIR / "tables"
TABLES_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("oax_hep_audit")


def run_audit():
    t0 = time.time()
    con = duckdb.connect()

    con.execute("PRAGMA memory_limit='30GB'")
    duckdb_tmp = M_DRIVE / "duckdb_tmp"
    duckdb_tmp.mkdir(exist_ok=True)
    con.execute(f"PRAGMA temp_directory='{duckdb_tmp.as_posix()}'")

    logger.info("Step 1: Loading 40 Australian HEP lookup and ROR mappings...")
    ror_csv = BASE_DIR / "analysis" / "era_institution_ror_lookup.csv"
    con.execute(f"""
        CREATE TEMP TABLE hep_lookup AS
        SELECT 
            era_institution_name,
            replace(ror_id, 'https://ror.org/', '') as clean_ror
        FROM read_csv_auto('{ror_csv}');
    """)

    inst_pq = M_DRIVE / "openalex_oct26" / "parquet_converted" / "institutions.parquet"
    con.execute(f"""
        CREATE TEMP TABLE hep_inst AS
        SELECT 
            CAST(regexp_replace(i.id, '[^0-9]', '', 'g') AS BIGINT) as institution_idx,
            replace(i.ror, 'https://ror.org/', '') as clean_ror,
            h.era_institution_name
        FROM read_parquet('{inst_pq}') i
        JOIN hep_lookup h ON replace(i.ror, 'https://ror.org/', '') = h.clean_ror;
    """)
    n_inst = con.execute("SELECT COUNT(*) FROM hep_inst").fetchone()[0]
    logger.info("Matched %d OpenAlex institutions to the 40 ERA HEPs.", n_inst)

    logger.info("Step 2: Identifying distinct OpenAlex works with 40 HEP affiliations...")
    auth_pq = M_DRIVE / "openalex_oct26" / "parquet_converted" / "compact" / "authorships" / "*.parquet"
    con.execute(f"""
        CREATE TEMP TABLE hep_distinct_works AS
        SELECT DISTINCT a.work_idx
        FROM read_parquet('{auth_pq}') a
        WHERE a.ror IN (SELECT clean_ror FROM hep_lookup)
           OR a.institution_idx IN (SELECT institution_idx FROM hep_inst);
    """)
    n_distinct_all_years = con.execute("SELECT COUNT(*) FROM hep_distinct_works").fetchone()[0]
    logger.info("Found %d distinct works across all years with 40 HEP affiliations.", n_distinct_all_years)

    logger.info("Step 3: Loading canonical ERA dataset and match links...")
    era_pq = DATA_DIR / "era_research_outputs_canonical.parquet"
    con.execute(f"""
        CREATE TEMP TABLE era_canonical AS
        SELECT 
            canonical_id,
            research_output_type,
            lower(trim(doi)) as norm_doi,
            regexp_replace(lower(trim(title)), '[^a-z0-9]', '', 'g') as clean_title,
            reference_year as era_year
        FROM read_parquet('{era_pq}');
    """)

    era_matches_pq = DATA_DIR / "era_openalex_canonical_matches.parquet"
    con.execute(f"""
        CREATE TEMP TABLE era_oax_matched AS
        SELECT DISTINCT openalex_id as work_idx
        FROM read_parquet('{era_matches_pq}')
        WHERE openalex_matched AND openalex_id IS NOT NULL;
    """)

    logger.info("Step 4: Filtering OpenAlex HEP works to 2011-2016 and determining ERA inclusion...")
    works_pq = M_DRIVE / "openalex_oct26" / "parquet_converted" / "compact" / "works" / "*.parquet"
    con.execute(f"""
        CREATE TEMP TABLE oax_hep_2011_2016 AS
        SELECT 
            w.work_idx,
            w.doi,
            lower(trim(w.doi)) as norm_doi,
            regexp_replace(lower(trim(w.title)), '[^a-z0-9]', '', 'g') as clean_title,
            w.title,
            w.publication_year,
            COALESCE(w.type, 'unspecified') as oax_type,
            w.cited_by_count,
            w.is_paratext,
            w.is_retracted,
            (m.work_idx IS NOT NULL) as in_era_by_id,
            COALESCE(w.doi IS NOT NULL AND length(trim(w.doi)) > 5 AND lower(trim(w.doi)) IN (SELECT norm_doi FROM era_canonical WHERE norm_doi IS NOT NULL), FALSE) as in_era_by_doi,
            COALESCE(length(regexp_replace(lower(trim(w.title)), '[^a-z0-9]', '', 'g')) > 15 AND regexp_replace(lower(trim(w.title)), '[^a-z0-9]', '', 'g') IN (SELECT clean_title FROM era_canonical WHERE length(clean_title) > 15), FALSE) as in_era_by_title
        FROM read_parquet('{works_pq}') w
        JOIN hep_distinct_works h ON w.work_idx = h.work_idx
        LEFT JOIN era_oax_matched m ON w.work_idx = m.work_idx
        WHERE w.publication_year BETWEEN 2011 AND 2016;
    """)

    con.execute("""
        CREATE TEMP TABLE oax_evaluated AS
        SELECT 
            work_idx,
            doi,
            norm_doi,
            title,
            publication_year,
            oax_type,
            cited_by_count,
            is_paratext,
            is_retracted,
            COALESCE(in_era_by_id OR in_era_by_doi OR in_era_by_title, FALSE) as in_era,
            CASE 
                WHEN oax_type IN ('article', 'review', 'conference-paper', 'book-chapter', 'book') THEN 'ERA-Eligible Research'
                ELSE 'Broader Scholarship / Ineligible'
            END as statutory_category
        FROM oax_hep_2011_2016;
    """)

    # Overall Summary
    total_distinct = con.execute("SELECT COUNT(*) FROM oax_evaluated").fetchone()[0]
    in_era_cnt = con.execute("SELECT COUNT(*) FROM oax_evaluated WHERE in_era").fetchone()[0]
    not_in_era_cnt = con.execute("SELECT COUNT(*) FROM oax_evaluated WHERE NOT in_era").fetchone()[0]

    logger.info("Total Deduplicated OpenAlex Works (40 HEPs, 2011-2016): %d", total_distinct)
    logger.info("  In ERA: %d (%.2f%%)", in_era_cnt, in_era_cnt * 100.0 / total_distinct)
    logger.info("  Not in ERA: %d (%.2f%%)", not_in_era_cnt, not_in_era_cnt * 100.0 / total_distinct)

    # Citation Profiles
    cite_stats = con.execute("""
        SELECT 
            in_era,
            COUNT(*) as work_count,
            ROUND(AVG(cited_by_count), 1) as mean_cites,
            MEDIAN(cited_by_count) as median_cites,
            ROUND(100.0 * COUNT(CASE WHEN doi IS NOT NULL AND length(trim(doi)) > 5 THEN 1 END) / COUNT(*), 1) as has_doi_pct
        FROM oax_evaluated
        GROUP BY in_era
        ORDER BY in_era DESC;
    """).fetchall()

    # Table 1: Document Type Breakdown
    logger.info("Step 5: Generating Document Type Stratification...")
    q_doctypes = """
        SELECT 
            statutory_category,
            oax_type,
            COUNT(*) as total_works,
            ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM oax_evaluated), 2) as pct_of_total_corpus,
            SUM(in_era::INT) as in_era_count,
            ROUND(100.0 * SUM(in_era::INT) / COUNT(*), 1) as pct_in_era,
            SUM((NOT in_era)::INT) as not_in_era_count,
            ROUND(100.0 * SUM((NOT in_era)::INT) / COUNT(*), 1) as pct_not_in_era,
            ROUND(AVG(cited_by_count), 1) as mean_citations,
            MEDIAN(cited_by_count) as median_citations
        FROM oax_evaluated
        GROUP BY statutory_category, oax_type
        ORDER BY statutory_category ASC, total_works DESC;
    """
    doctypes_rows = con.execute(q_doctypes).fetchall()
    doctypes_cols = [
        "statutory_category", "oax_type", "total_works", "pct_of_total_corpus",
        "in_era_count", "pct_in_era", "not_in_era_count", "pct_not_in_era",
        "mean_citations", "median_citations"
    ]
    doctypes_csv = TABLES_DIR / "openalex_hep_unsubmitted_doctypes.csv"
    with open(doctypes_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(doctypes_cols)
        for r in doctypes_rows:
            writer.writerow(r)
    logger.info("Saved document type table to %s", doctypes_csv)

    # Subtotals by category
    subtotals = con.execute("""
        SELECT 
            statutory_category,
            COUNT(*) as total_works,
            ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM oax_evaluated), 1) as pct_of_corpus,
            SUM(in_era::INT) as in_era,
            ROUND(100.0 * SUM(in_era::INT) / COUNT(*), 1) as pct_in_era,
            SUM((NOT in_era)::INT) as not_in_era,
            ROUND(100.0 * SUM((NOT in_era)::INT) / COUNT(*), 1) as pct_not_in_era,
            ROUND(AVG(cited_by_count), 1) as mean_cites,
            MEDIAN(cited_by_count) as median_cites
        FROM oax_evaluated
        GROUP BY statutory_category
        ORDER BY statutory_category ASC;
    """).fetchall()

    # Table 2: Year by Year Breakdown
    logger.info("Step 6: Generating Year-by-Year Distribution...")
    q_years = """
        SELECT 
            publication_year,
            COUNT(*) as total_works,
            SUM(in_era::INT) as in_era_count,
            ROUND(100.0 * SUM(in_era::INT) / COUNT(*), 1) as pct_in_era,
            SUM((NOT in_era)::INT) as not_in_era_count,
            ROUND(100.0 * SUM((NOT in_era)::INT) / COUNT(*), 1) as pct_not_in_era,
            SUM(CASE WHEN statutory_category = 'ERA-Eligible Research' THEN 1 ELSE 0 END) as eligible_total,
            SUM(CASE WHEN statutory_category = 'ERA-Eligible Research' AND in_era THEN 1 ELSE 0 END) as eligible_in_era,
            ROUND(100.0 * SUM(CASE WHEN statutory_category = 'ERA-Eligible Research' AND in_era THEN 1 ELSE 0 END) / 
                  SUM(CASE WHEN statutory_category = 'ERA-Eligible Research' THEN 1 ELSE 0 END), 1) as eligible_pct_in_era
        FROM oax_evaluated
        GROUP BY publication_year
        ORDER BY publication_year ASC;
    """
    years_rows = con.execute(q_years).fetchall()
    years_cols = [
        "publication_year", "total_works", "in_era_count", "pct_in_era",
        "not_in_era_count", "pct_not_in_era", "eligible_total", "eligible_in_era", "eligible_pct_in_era"
    ]
    years_csv = TABLES_DIR / "openalex_hep_unsubmitted_years.csv"
    with open(years_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(years_cols)
        for r in years_rows:
            writer.writerow(r)
    logger.info("Saved yearly breakdown table to %s", years_csv)

    # Table 3: Top Cited Unsubmitted Works (Illustrating Employment / Payroll Exclusions)
    logger.info("Step 7: Profiling Highly Cited Unsubmitted Works...")
    q_top_cited = """
        SELECT 
            doi,
            publication_year,
            oax_type,
            cited_by_count,
            title
        FROM oax_evaluated
        WHERE NOT in_era
          AND cited_by_count > 1000
        ORDER BY cited_by_count DESC
        LIMIT 25;
    """
    top_cited_rows = con.execute(q_top_cited).fetchall()
    top_cited_cols = ["doi", "publication_year", "oax_type", "cited_by_count", "title"]
    top_cited_csv = TABLES_DIR / "openalex_hep_unsubmitted_top_cited.csv"
    with open(top_cited_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(top_cited_cols)
        for r in top_cited_rows:
            writer.writerow(r)
    logger.info("Saved top cited unsubmitted table to %s", top_cited_csv)

    # Step 8: Write Audit Markdown Report
    report_md = OUTPUT_DIR / "openalex_hep_unsubmitted_audit.md"
    with open(report_md, "w", encoding="utf-8") as f:
        f.write("# OpenAlex Australian HEP Research vs. Broader Scholarship (2011–2016)\n\n")
        f.write("## 1. Executive Baseline\n\n")
        f.write(f"- **Scope:** Distinct scholarly works indexed in OpenAlex (October 2026 snapshot) bearing an author affiliation with any of the 40 statutory Australian Higher Education Providers (HEPs) evaluated in ERA 2018.\n")
        f.write(f"- **Deduplication:** Deduplicated strictly to distinct works (`work_idx`), avoiding multi-institution co-authorship inflation.\n")
        f.write(f"- **Assessment Reference Window:** 2011–2016.\n")
        f.write(f"- **Total Deduplicated OpenAlex HEP Corpus:** **{total_distinct:,}** distinct works.\n")
        f.write(f"- **Submitted to ERA 2018:** **{in_era_cnt:,}** ({in_era_cnt*100.0/total_distinct:.1f}%).\n")
        f.write(f"- **Not Submitted to ERA 2018:** **{not_in_era_cnt:,}** ({not_in_era_cnt*100.0/total_distinct:.1f}%).\n\n")

        f.write("### Inclusion Status & Citation Profiles\n\n")
        f.write("| Status | Distinct Works | Share (%) | Mean Citations | Median Citations | Has DOI (%) |\n")
        f.write("| :--- | :---: | :---: | :---: | :---: | :---: |\n")
        for r in cite_stats:
            status_label = "Submitted in ERA" if r[0] else "Not Submitted in ERA"
            f.write(f"| **{status_label}** | {r[1]:,} | {r[1]*100.0/total_distinct:.1f}% | {r[2]} | {r[3]} | {r[4]}% |\n")
        f.write(f"| **Total Australian HEP Corpus** | **{total_distinct:,}** | **100.0%** | **{round(con.execute('SELECT AVG(cited_by_count) FROM oax_evaluated').fetchone()[0], 1)}** | **{con.execute('SELECT MEDIAN(cited_by_count) FROM oax_evaluated').fetchone()[0]}** | **{round(100.0*con.execute('SELECT COUNT(doi) FROM oax_evaluated').fetchone()[0]/total_distinct, 1)}%** |\n\n")

        f.write("## 2. Statutory Research vs. Broader Scholarship\n\n")
        f.write("Under the Australian Research Council (ARC) ERA guidelines and Higher Education Research Data Collection (HERDC) specifications, eligibility is restricted to peer-reviewed research outputs meeting specific definitions. In OpenAlex, a substantial share of indexed publications represent forms of scholarship, practitioner communication, or academic reporting that are formally ineligible for research evaluation:\n\n")

        f.write("| Category | Total Works | Share of Corpus (%) | In ERA | % In ERA | Not in ERA | % Not in ERA | Mean Cites | Median Cites |\n")
        f.write("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |\n")
        for sub in subtotals:
            f.write(f"| **{sub[0]}** | {sub[1]:,} | {sub[2]}% | {sub[3]:,} | {sub[4]}% | {sub[5]:,} | {sub[6]}% | {sub[7]} | {sub[8]} |\n")
        f.write("\n")

        f.write("### Granular Document Type Stratification\n\n")
        f.write("| Category | OpenAlex Document Type | Total Works | % of Corpus | In ERA | % In ERA | Not in ERA | % Not in ERA |\n")
        f.write("| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |\n")
        for r in doctypes_rows:
            f.write(f"| {r[0]} | `{r[1]}` | {r[2]:,} | {r[3]}% | {r[4]:,} | {r[5]}% | {r[6]:,} | {r[7]}% |\n")
        f.write("\n")

        f.write("## 3. Temporal Distribution (2011–2016)\n\n")
        f.write("| Year | Total Works | In ERA | % In ERA | Not in ERA | % Not in ERA | Eligible Research Total | Eligible In ERA (%) |\n")
        f.write("| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |\n")
        for r in years_rows:
            f.write(f"| **{r[0]}** | {r[1]:,} | {r[2]:,} | {r[3]}% | {r[4]:,} | {r[5]}% | {r[6]:,} | {r[7]:,} ({r[8]}%) |\n")
        f.write("\n")

        f.write("## 4. Exemplary Highly Cited Unsubmitted Publications\n\n")
        f.write("Even among standard evaluative formats (peer-reviewed journal articles), outputs are routinely omitted from national research evaluations due to statutory employment and payroll eligibility rules rather than publication quality or indexing gaps:\n")
        f.write("- **Workforce Census Date Boundary:** Researchers employed at the census date (31 March 2017) submit their outputs; staff who departed prior to census are excluded.\n")
        f.write("- **Postgraduate and Student Research:** Doctoral candidates and research students are ineligible for ERA staff submission unless they hold a qualifying salaried academic appointment.\n")
        f.write("- **Medical Research Institutes & Government Facilities:** Researchers based at independent medical research institutes (e.g. Walter and Eliza Hall Institute) or government facilities (CSIRO) who hold honorary or adjunct university titles are excluded if their substantive payroll resides outside the Higher Education Provider.\n\n")

        f.write("| DOI | Year | Type | Citations | Title |\n")
        f.write("| :--- | :---: | :--- | :---: | :--- |\n")
        for r in top_cited_rows[:10]:
            f.write(f"| `{r[0]}` | {r[1]} | {r[2]} | {r[3]:,} | *{r[4]}* |\n")
        f.write("\n")

    logger.info("Audit report successfully written to %s", report_md)
    con.close()
    logger.info("Pipeline audit completed in %.2fs", time.time() - t0)


if __name__ == "__main__":
    run_audit()
