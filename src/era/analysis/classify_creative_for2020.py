"""Assign a 4-digit ANZSRC FOR2020 group to every ERA 2018 creative (NTRO) work.

Covers the five non-traditional output types: Original Creative Work, Live
Performance, Recorded Rendered Work, Curated Exhibition Event and Portfolio.

Candidate groups:
    3601 Art history, theory and criticism   3602 Creative and professional writing
    3603 Music                               3604 Performing arts
    3605 Screen and digital media            3606 Visual arts
    3699 Other creative arts and writing     3301 Architecture
    3303 Design

Method (transparent rules, no model):
1. ERA's own sub-category for the output (category_type, e.g. "Visual art work",
   "Music", "Film/Video") gives a prior group.
2. Keyword patterns are scored over the work's text: ERA title, media and notes
   (weight 2), and Trove subject headings and OpenAlex topic/subfield (weight 1).
3. The group with the highest score wins; the prior adds 2.5 points, so a prior
   is overridden only by clear textual evidence. With neither, the work falls
   back to 3699.

Each work gets a `for2020_basis` (prior+text, prior, text, fallback) and the
matched keywords as evidence, so assignments can be audited and filtered.

Inputs:  data/era_work_profiles.parquet, data/era_research_outputs_canonical.parquet
Output:  data/era_creative_for2020.parquet

Run:  python -m era.analysis.classify_creative_for2020
"""

from __future__ import annotations

import re
from collections import Counter

import duckdb

from era.config import DATA_DIR

PROFILES = DATA_DIR / "era_work_profiles.parquet"
CANONICAL = DATA_DIR / "era_research_outputs_canonical.parquet"
OUT = DATA_DIR / "era_creative_for2020.parquet"

CREATIVE_TYPES = (
    "Original Creative Work",
    "Live Performance",
    "Recorded Rendered Work",
    "Curated Exhibition Event",
    "Portfolio",
)

LABELS = {
    "3601": "Art history, theory and criticism",
    "3602": "Creative and professional writing",
    "3603": "Music",
    "3604": "Performing arts",
    "3605": "Screen and digital media",
    "3606": "Visual arts",
    "3699": "Other creative arts and writing",
    "3301": "Architecture",
    "3303": "Design",
}

# Prior group from ERA's own sub-category, keyed by (output type, category_type).
PRIORS = {
    ("Original Creative Work", "Visual art work"): "3606",
    ("Original Creative Work", "Textual work"): "3602",
    ("Original Creative Work", "Design/Architectural work"): "3303",
    ("Live Performance", "Music"): "3603",
    ("Live Performance", "Play"): "3604",
    ("Live Performance", "Dance"): "3604",
    ("Live Performance", "Other"): "3604",
    ("Recorded Rendered Work", "Film/Video"): "3605",
    ("Recorded Rendered Work", "Digital creative work"): "3605",
    ("Recorded Rendered Work", "Websites/web exhibition"): "3605",
    ("Recorded Rendered Work", "Performance"): "3603",
    ("Curated Exhibition Event", "Exhibition/Event"): "3606",
    ("Curated Exhibition Event", "Web-based exhibition"): "3606",
    ("Curated Exhibition Event", "Other"): "3606",
}
PRIOR_WEIGHT = 2.5

# Keyword patterns per group (matched on lower-cased text, word-bounded).
KEYWORDS = {
    "3603": r"music\w*|songs?|song ?cycle|album|compact disc|cd|concerts?|recitals?|orchestra\w*|ensemble|"
            r"quartet|quintet|trio|symphon\w*|opera|operatic|jazz|choirs?|choral|piano\w*|violin\w*|viola|cello\w*|"
            r"guitar\w*|percussion\w*|saxophone\w*|flute\w*|clarinet\w*|trumpet\w*|organ recital|sonatas?|concert[oi]s?|"
            r"composer|composition for|compositions?|chamber|improvis\w*|soundtrack|hymns?|requiem|cantata|"
            r"lieder|string|band|songwrit\w*|record label|vocal\w*|soprano|tenor|baritone|mezzo|"
            r"ep|lp|vinyl|electroacoustic|acousmatic|motet|madrigal|oratorio|overture|prelude|nocturne|"
            r"etudes?|suite for|for solo|for (piano|violin|cello|flute|guitar|orchestra|choir)",
    "3604": r"theatre|theater|theatrical|plays?|playwright\w*|dance[sd]?|dancers?|danc\w*|choreograph\w*|cabaret|"
            r"circus|puppet\w*|drama|dramaturg\w*|staged|stage production|actors?|acting|musical theatre|"
            r"devised|monologue|physical theatre|festival performance|opera direction|directed by|season at",
    "3605": r"films?|video\w*|documentar\w*|cinema\w*|cinematic|screen\w*|animat\w*|television|tv|"
            r"web ?series|games?|gaming|virtual reality|vr|augmented reality|interactive|app|apps|"
            r"website|podcasts?|radio|digital media|new media|sound ?art|audiovisual|audio-visual|"
            r"multimedia|projection|motion graphics|machinima|transmedia|online exhibition",
    "3606": r"paintings?|painted|painter|drawings?|prints?|printmaking|sculptur\w*|photograph\w*|photo|"
            r"ceramic\w*|installation\w*|artworks?|art work|mixed media|oil on|acrylic|canvas|etching\w*|"
            r"lithograph\w*|woodcuts?|screenprint\w*|collage\w*|jewell?e?ry|glass|gallery|galleries|"
            r"solo exhibition|solo show|group exhibition|biennale|biennial|triennial|visual art\w*|"
            r"contemporary art|textile art|tapestr\w*|weaving|embroider\w*|watercolou?r\w*|gouache|"
            r"charcoal|bronze|stoneware|porcelain|craft\w*|performance art|public art|street art|"
            r"artist book|artists' books?|art prize|portrait\w*",
    "3602": r"novels?|novella|poems?|poetry|poets?|verse|short stor(y|ies)|stories|fiction\w*|memoir\w*|"
            r"essays?|creative non-?fiction|anthology|libretto|script|screenplay|playscript|chapbook|"
            r"writing|writer|literary|narrative non-?fiction|biography|picture book|children's book|"
            r"young adult|book of|haiku|sonnets?|elegy|lyric essay|prose|text work|textual",
    "3601": r"catalogue essay|catalog essay|art criticism|art critic|art history|exhibition review|"
            r"critical essay|curatorial essay|art writing",
    "3301": r"architect\w*|buildings?|house|houses|residence|residential|pavilion|apartments?|"
            r"landscape architecture|interiors?|renovation|extension|alterations|masterplan|master plan|"
            r"urban design|built work|dwelling\w*|housing|façade|facade|campus|library building|"
            r"school building|heritage building|adaptive reuse",
    "3303": r"design|designs|designed|fashion|garments?|clothing|textile design|furniture|product design|"
            r"industrial design|graphic design|typefaces?|fonts?|typograph\w*|lighting design|"
            r"exhibition design|wearable|objects?|homewares?|lamps?|chairs?|prototype|visual communication",
}
PATTERNS = {g: re.compile(rf"\b(?:{p})\b") for g, p in KEYWORDS.items()}

# OpenAlex subfields that point to a creative group (subfield id -> group).
OAX_SUBFIELD = {
    "1210": "3603",  # Music
    "1208": "3602",  # Literature and Literary Theory
    "2216": "3301",  # Architecture
    "1213": None,    # Visual Arts and Performing Arts: ambiguous, handled by keywords
}


def score(text_strong: str, text_weak: str) -> tuple[Counter, dict[str, set[str]]]:
    scores: Counter = Counter()
    evidence: dict[str, set[str]] = {}
    for weight, text in ((2.0, text_strong), (1.0, text_weak)):
        if not text:
            continue
        for g, pat in PATTERNS.items():
            hits = {m.group(0) for m in pat.finditer(text)}
            if hits:
                scores[g] += weight * len(hits)
                evidence.setdefault(g, set()).update(hits)
    # "musical theatre" is performing arts, not music; "video installation" is visual art.
    if "musical theatre" in text_strong:
        scores["3603"] -= 2
    if re.search(r"\b(video|sound|light) installation", text_strong):
        scores["3606"] += 1
    return scores, evidence


def classify(row: dict) -> dict:
    prior = PRIORS.get((row["research_output_type"], row["era_category_type"]))
    if row["research_output_type"] == "Original Creative Work" and row["era_category_type"] == "Design/Architectural work":
        prior = "3303"  # becomes 3301 below if there is architecture evidence

    strong = " ".join(x for x in (row["era_title"], row["media"], row["notes"], row["era_outlet"]) if x).lower()
    weak = " ".join(
        [*(row["trove_subjects"] or []), row["oax_topic"] or "", row["oax_subfield"] or ""]
    ).lower()
    scores, evidence = score(strong, weak)
    oax_group = OAX_SUBFIELD.get(row["oax_subfield_id"] or "")
    if oax_group:
        scores[oax_group] += 1
        evidence.setdefault(oax_group, set()).add(f"oax:{row['oax_subfield']}")

    text_best = max(scores, key=lambda g: scores[g]) if scores and max(scores.values()) > 0 else None
    total = Counter(scores)
    if row["era_category_type"] == "Design/Architectural work":
        # ERA already says design or architecture: keywords only choose between the two.
        total = Counter({g: s for g, s in total.items() if g in ("3301", "3303")})
        if total.get("3301", 0) >= 2:  # needs ERA-text evidence or two weak signals
            prior = "3301"
    if prior:
        total[prior] += PRIOR_WEIGHT
    best = max(total, key=lambda g: (total[g], g == prior)) if total and max(total.values()) > 0 else None

    if best is None:
        group, basis = "3699", "fallback"
    elif prior and best == prior:
        group = best
        basis = "prior+text" if scores.get(best, 0) > 0 else "prior"
    else:
        group, basis = best, "text"

    return {
        "canonical_id": row["canonical_id"],
        "for2020_group": group,
        "for2020_label": LABELS[group],
        "for2020_division": group[:2],
        "for2020_basis": basis,
        "prior_group": prior,
        "text_best_group": text_best,
        "evidence": sorted(evidence.get(group, set())),
    }


def main() -> None:
    con = duckdb.connect()
    types = ", ".join(f"'{t}'" for t in CREATIVE_TYPES)
    rel = con.sql(f"""
        SELECT p.canonical_id, p.research_output_type, p.era_category_type, p.era_title, p.era_outlet,
               c.media, c.notes, p.trove_subjects, p.oax_topic, p.oax_subfield, p.oax_subfield_id,
               p.heps, p.era_year
        FROM '{PROFILES}' p JOIN '{CANONICAL}' c USING (canonical_id)
        WHERE p.research_output_type IN ({types})
    """)
    cols = rel.columns
    rows = [dict(zip(cols, r)) for r in rel.fetchall()]
    results = [classify(r) for r in rows]

    con.execute("""CREATE TABLE res (canonical_id BIGINT, for2020_group VARCHAR, for2020_label VARCHAR,
        for2020_division VARCHAR, for2020_basis VARCHAR, prior_group VARCHAR, text_best_group VARCHAR,
        evidence VARCHAR[])""")
    con.executemany("INSERT INTO res VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [tuple(r.values()) for r in results])
    con.execute(f"""
        COPY (
            SELECT p.canonical_id, p.research_output_type, p.era_category_type, p.era_title, p.era_year,
                   p.heps, r.* EXCLUDE (canonical_id)
            FROM res r JOIN '{PROFILES}' p USING (canonical_id)
            ORDER BY p.canonical_id
        ) TO '{OUT}' (FORMAT parquet, COMPRESSION zstd)
    """)
    print(f"Wrote {OUT} ({len(results):,} works)")
    print(con.sql(f"""
        SELECT for2020_group, any_value(for2020_label) AS group_label, count(*) works,
               count(*) FILTER (WHERE for2020_basis = 'prior+text') prior_text,
               count(*) FILTER (WHERE for2020_basis = 'prior') prior_only,
               count(*) FILTER (WHERE for2020_basis = 'text') text_only,
               count(*) FILTER (WHERE for2020_basis = 'fallback') fallback
        FROM '{OUT}' GROUP BY 1 ORDER BY works DESC
    """))


if __name__ == "__main__":
    main()
