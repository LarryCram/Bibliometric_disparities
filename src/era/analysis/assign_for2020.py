"""Add ANZSRC FOR2020 codes to data/era_work_profiles.parquet.

Every work gets the best FOR2020 assignment available, at 4-digit group level
wherever the evidence supports it (2-digit division otherwise). Sources, in
order of precedence -- a work takes its codes from the first that applies:

1. era_journal       ERA 2018 Journal List FOR2008 codes of the article's journal
                     (MD skipped), translated to FOR2020 with the
                     ResearchClassification resolver, then checked against the
                     paper's own OpenAlex topics, which describe the paper better
                     than its journal does. Only journal codes a topic confirms
                     are kept (as the topic's 4-digit group); if none is
                     confirmed, the top topic's group replaces them. Journal
                     codes are kept unconfirmed only when the paper has no
                     OpenAlex topics.
2. creative_rules    For NTRO types, the rule-based group from
                     era.analysis.classify_creative_for2020 (fallback 3699 excluded
                     here; see 5).
3. oax_subfield      The OpenAlex (Oct26) primary-topic subfield, resolved to a
                     FOR2020 group.
4. trove_for_label   Only for works with no OpenAlex subfield: Trove subject
                     headings that are verbatim FOR2020 or FOR2008 labels
                     (university repositories tag works with their FoR), used
                     only when the Trove title closely matches the ERA title.
5. creative_fallback 3699 for creative works with no other evidence.
6. book_inheritance  Book chapters still uncoded take the most common group among
                     the coded chapters of the same book (and the book's own ERA
                     record), matched on the ERA outlet (book title).
7. oax_title_rematch Works still uncoded that era.analysis.oax_title_rematch found in
                     OpenAlex by exact title (the original matching missed many
                     non-article records): that record's primary-topic subfield,
                     or its parent book's when the record has no topics.
8. title_classifier  Works still uncoded: the OpenAlex subfield predicted from
                     title, outlet, publisher and output type by
                     era.analysis.title_classifier (trained on ERA works that do
                     have an OpenAlex subfield), resolved to a FOR2020 group.
                     Confidence is the classifier's probability for that
                     subfield; the detail also lists its top three subfields.
                     Uncoded chapters of the same book are pooled (summed
                     top-3 probabilities) so they share one subfield.

Columns added:
    for2020_codes      list of FOR2020 codes (4-digit where possible)
    for2020_labels     their labels
    for2020_source     which of the sources above supplied them
    for2020_detail     per code: input value and scheme, resolver match method
                       and confidence, and how it was chosen

Run standalone (rewrites the parquet in place):
    python -m era.analysis.assign_for2020
"""

from __future__ import annotations

import difflib
import importlib.resources
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import pyarrow as pa
from research_classification import Resolver

from era.analysis.classify_creative_for2020 import CREATIVE_TYPES, classify as classify_creative
from era.config import DATA_DIR

PROFILES = DATA_DIR / "era_work_profiles.parquet"
CANONICAL = DATA_DIR / "era_research_outputs_canonical.parquet"
PREDICTIONS = DATA_DIR / "era_title_classifier_predictions.parquet"
REMATCH = DATA_DIR / "era_oax_title_rematch.parquet"
TROVE_TITLE_MIN_RATIO = 0.85
MIN_TOPIC_SCORE = 0.1  # 2nd/3rd OpenAlex topics below this cannot confirm a journal code

DETAIL_TYPE = pa.list_(pa.struct([
    ("code", pa.string()),
    ("label", pa.string()),
    ("from_value", pa.string()),
    ("from_scheme", pa.string()),
    ("match_method", pa.string()),
    ("confidence", pa.float64()),
    ("chosen_by", pa.string()),
]))


def _norm_label(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().strip(".").lower())


def _clean_trove_title(s: str | None) -> str:
    s = (s or "").split(" / ")[0]
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", s.lower())).strip()


class For2020Assigner:
    def __init__(self) -> None:
        self.r = Resolver()
        self._cache: dict[tuple[str, str], object] = {}
        self.labels = self._load_labels()

    def resolve(self, value: str, scheme: str):
        key = (value, scheme)
        if key not in self._cache:
            try:
                self._cache[key] = self.r.resolve(value, scheme, "FOR2020")
            except (LookupError, ValueError):
                self._cache[key] = None
        return self._cache[key]

    @staticmethod
    def _load_labels() -> dict[str, tuple[str, str]]:
        """Exact FOR label -> (code, scheme), for group/field levels only (no divisions)."""
        base = importlib.resources.files("research_classification") / "data" / "intermediate"
        con = duckdb.connect()
        out: dict[str, tuple[str, str]] = {}
        for code, label in con.sql(
            f"SELECT DISTINCT source_code, source_label FROM read_csv('{base / 'bridges' / 'bridge_for2008_for2020.csv'}', "
            "all_varchar=true) WHERE length(source_code) IN (4, 6)"
        ).fetchall():
            out.setdefault(_norm_label(label), (code, "FOR2008"))
        for code, label in con.sql(
            f"SELECT code, label FROM read_csv('{base / 'canonical' / 'for_2020.csv'}', all_varchar=true) "
            "WHERE level IN ('group', 'field')"
        ).fetchall():
            out[_norm_label(label)] = (code, "FOR2020")  # FOR2020 wins on a shared label
        return out

    def oax_group(self, subfield_id: str | None):
        return self.resolve(subfield_id, "OAX") if subfield_id else None

    @staticmethod
    def _detail(res, value, scheme, chosen_by, code=None, label=None):
        return {
            "code": code or res.code,
            "label": label or res.label,
            "from_value": value,
            "from_scheme": scheme,
            "match_method": res.match_method,
            "confidence": float(res.confidence),
            "chosen_by": chosen_by,
        }

    def from_era_journal(self, codes: list[str], topics: list[tuple[object, float]]) -> list[dict]:
        """Keep only the journal's FOR codes that the paper's own OpenAlex topics confirm.

        topics: (FOR2020 group result, topic score) for the work's OpenAlex topics, best first.
        A journal code is confirmed when a topic's group is one of its FOR2020 candidates, or
        lies in the same division (the topic's group is then used). The top topic always
        counts; the 2nd/3rd only with score >= MIN_TOPIC_SCORE. With no confirmed code the
        top topic's group replaces the journal codes; with no OpenAlex topics at all the
        journal codes are kept unconfirmed.
        """
        era = [c for c in codes if c != "MD"]
        if not era:
            return []
        voters = [g for i, (g, sc) in enumerate(topics) if i == 0 or (sc or 0) >= MIN_TOPIC_SCORE]
        out, unconfirmed = [], []
        for c in era:
            res = self.resolve(c, "FOR2008")
            if res is None:
                continue
            cands = {res.code: res, **{x.code: x for x in res.alternates}}
            hit = next((g for g in voters if g.code in cands), None)
            if hit is not None:
                how = "era_code_confirmed_by_oax" if hit.code == res.code else "era_candidate_chosen_by_oax"
                out.append(self._detail(cands[hit.code], c, "FOR2008", how))
                continue
            hit = next((g for g in voters if g.code[:2] == res.code[:2]), None)
            if hit is not None:
                how = "era_division_refined_by_oax"
                out.append(self._detail(res, c, "FOR2008", how, code=hit.code, label=hit.label))
                continue
            unconfirmed.append(self._detail(res, c, "FOR2008", "era_code_unconfirmed_no_oax"))
        if out:
            return out
        if topics:
            top = topics[0][0]
            return [self._detail(top, ",".join(era), "FOR2008", "oax_group_replaces_era_codes")]
        return unconfirmed

    def from_trove(self, subjects, era_title, trove_title) -> list[dict]:
        if not subjects:
            return []
        a, b = _clean_trove_title(era_title), _clean_trove_title(trove_title)
        if not a or not b or difflib.SequenceMatcher(None, a, b).ratio() < TROVE_TITLE_MIN_RATIO:
            return []
        out = []
        for s in subjects:
            hit = self.labels.get(_norm_label(s))
            if not hit:
                continue
            code, scheme = hit
            res = self.resolve(code, scheme)
            if res is None:
                continue
            group = res.code[:4]
            gres = self.resolve(group, "FOR2020") if len(res.code) > 4 else res
            out.append(self._detail(res, s, scheme, "trove_label_exact", code=group,
                                    label=gres.label if gres else res.label))
        return out

    def assign(self, row: dict) -> tuple[list[dict], str | None]:
        oax = self.oax_group(row["oax_subfield_id"])

        if row["era_journal_for2008"]:
            topics = [(g, t["score"]) for t in (row["oax_topics"] or [])
                      if (g := self.oax_group(t["subfield_id"])) is not None]
            d = self.from_era_journal(row["era_journal_for2008"], topics)
            if d:
                return d, "era_journal"

        creative = None
        if row["research_output_type"] in CREATIVE_TYPES:
            creative = classify_creative(row)
            if creative["for2020_basis"] != "fallback":
                g = creative["for2020_group"]
                return [{"code": g, "label": creative["for2020_label"], "from_value": creative["for2020_basis"],
                         "from_scheme": "ERA_NTRO_RULES", "match_method": "rule_based", "confidence": None,
                         "chosen_by": ",".join(creative["evidence"]) or "era_category_prior"}], "creative_rules"

        # An OpenAlex subfield always beats a Trove label.
        if oax is not None:
            return [self._detail(oax, row["oax_subfield_id"], "OAX", "oax_primary_topic_subfield")], "oax_subfield"

        d = self.from_trove(row["trove_subjects"], row["era_title"], row["trove_title"])
        if d:
            return d, "trove_for_label"

        if creative is not None:
            return [{"code": "3699", "label": "Other creative arts and writing", "from_value": "fallback",
                     "from_scheme": "ERA_NTRO_RULES", "match_method": "rule_based", "confidence": None,
                     "chosen_by": "no_evidence"}], "creative_fallback"
        return [], None


def _book_key(s: str | None) -> str:
    """Normalised book title; empty for titles under 3 words (e.g. "australia"), which are
    too generic to identify one book."""
    key = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())).strip()
    return key if len(key.split()) >= 3 else ""


def inherit_from_book(types, outlets, titles, codes, labels, sources, details, a: For2020Assigner) -> None:
    """Give uncoded book chapters the FOR2020 group most common among the coded chapters
    of the same book (matched on the ERA outlet, i.e. the book title), counting the ERA
    record of the book itself too when there is one. Ties keep every tied group."""
    votes: dict[str, Counter] = defaultdict(Counter)
    for t, o, ti, cs in zip(types, outlets, titles, codes):
        if not cs:
            continue
        key = _book_key(o) if t == "Book Chapter" else _book_key(ti) if t == "Book" else ""
        if key:
            for code in cs:
                votes[key][code] += 1
    for i, (t, o) in enumerate(zip(types, outlets)):
        if t != "Book Chapter" or codes[i] or not _book_key(o) or not votes.get(_book_key(o)):
            continue
        v = votes[_book_key(o)]
        top = max(v.values())
        winners = sorted(c for c, n in v.items() if n == top)
        total = sum(v.values())
        dd = []
        for c in winners:
            res = a.resolve(c, "FOR2020")
            dd.append({"code": c, "label": res.label if res else None, "from_value": o, "from_scheme": "ERA_BOOK",
                       "match_method": "sibling_chapter_vote", "confidence": round(top / total, 3),
                       "chosen_by": f"{top} of {total} code votes from the same book"})
        codes[i] = [x["code"] for x in dd]
        labels[i] = [x["label"] for x in dd]
        sources[i] = "book_inheritance"
        details[i] = dd


def apply_title_rematch(ids, codes, labels, sources, details, a: For2020Assigner, rematch: Path = REMATCH) -> None:
    """Uncoded works found in OpenAlex by exact title: that record's (or its parent book's) subfield."""
    if not rematch.exists():
        print(f"No {rematch.name}; run `python -m era.analysis.oax_title_rematch` to add it")
        return
    found = {r[0]: r[1:] for r in duckdb.sql(
        f"SELECT canonical_id, subfield_id, openalex_id, oax_type, how, parent_openalex_id FROM '{rematch}'"
    ).fetchall()}
    for i, cid in enumerate(ids):
        if codes[i] or cid not in found:
            continue
        sf, wid, typ, how, parent = found[cid]
        res = a.oax_group(sf)
        if res is None:
            continue
        via = f"title match to {wid} ({typ})" + (f", topic of parent book {parent}" if parent else "")
        d = a._detail(res, sf, "OAX", via)
        codes[i], labels[i], sources[i], details[i] = [d["code"]], [d["label"]], "oax_title_rematch", [d]


def apply_title_classifier(ids, types, outlets, codes, labels, sources, details, a: For2020Assigner,
                           predictions: Path = PREDICTIONS) -> None:
    """Last resort: the OpenAlex subfield predicted from the work's ERA metadata.

    Uncoded chapters of the same book (same normalised ERA outlet) are pooled: their top-3
    subfield probabilities are summed and every chapter takes the best pooled subfield, so
    the chapters of one book agree. Confidence is then the pooled mean probability.
    """
    if not predictions.exists():
        print(f"No {predictions.name}; run `python -m era.analysis.title_classifier apply` to fill the rest")
        return
    pred = {r[0]: r[1:] for r in duckdb.sql(
        f"SELECT canonical_id, pred_subfield_id, pred_prob, top3_subfield_ids, top3_probs FROM '{predictions}'"
    ).fetchall()}
    todo = [i for i, cid in enumerate(ids) if not codes[i] and cid in pred]
    books: dict[str, list[int]] = defaultdict(list)
    for i in todo:
        if types[i] == "Book Chapter" and _book_key(outlets[i]):
            books[_book_key(outlets[i])].append(i)
    pooled: dict[int, tuple[str, float, int]] = {}
    for members in books.values():
        if len(members) < 2:
            continue
        votes: Counter = Counter()
        for i in members:
            _, _, top3, p3 = pred[ids[i]]
            for sf, p in zip(top3, p3):
                votes[sf] += p
        sf, total = max(votes.items(), key=lambda x: (x[1], x[0]))
        for i in members:
            pooled[i] = (sf, total / len(members), len(members))
    for i in todo:
        sf, prob, top3, p3 = pred[ids[i]]
        alt = ", ".join(f"{s} {p:.2f}" for s, p in zip(top3, p3))
        if i in pooled:
            sf, prob, n = pooled[i]
            how = f"pooled over {n} uncoded chapters of the same book: subfield {sf} mean p={prob:.2f}; own top 3: {alt}"
        else:
            how = f"predicted subfield p={prob:.2f} (top 3: {alt})"
        res = a.oax_group(sf)
        if res is None:
            continue
        d = {"code": res.code, "label": res.label, "from_value": sf, "from_scheme": "OAX_PREDICTED",
             "match_method": f"title_classifier+{res.match_method}", "confidence": round(prob, 3),
             "chosen_by": f"{how}; resolver conf {res.confidence:.2f}"}
        codes[i], labels[i], sources[i], details[i] = [d["code"]], [d["label"]], "title_classifier", [d]


def add_for2020(profiles: Path = PROFILES) -> None:
    con = duckdb.connect()
    base_cols = [c for c in con.sql(f"SELECT * FROM '{profiles}' LIMIT 0").columns if not c.startswith("for2020_")]
    rel = con.sql(f"""
        SELECT p.canonical_id, p.research_output_type, p.era_category_type, p.era_title, p.era_outlet,
               p.era_journal_for2008, p.oax_subfield_id, p.oax_topic, p.oax_subfield, p.oax_topics,
               p.trove_subjects, p.trove_title, c.media, c.notes
        FROM '{profiles}' p JOIN '{CANONICAL}' c USING (canonical_id)
    """)
    cols = rel.columns
    a = For2020Assigner()
    ids, codes, labels, sources, details = [], [], [], [], []
    types, outlets, titles = [], [], []
    for r in rel.fetchall():
        row = dict(zip(cols, r))
        d, src = a.assign(row)
        seen, dd = set(), []
        for x in d:
            if x["code"] not in seen:
                seen.add(x["code"])
                dd.append(x)
        ids.append(row["canonical_id"])
        codes.append([x["code"] for x in dd] or None)
        labels.append([x["label"] for x in dd] or None)
        sources.append(src)
        details.append(dd or None)
        types.append(row["research_output_type"])
        outlets.append(row["era_outlet"])
        titles.append(row["era_title"])

    inherit_from_book(types, outlets, titles, codes, labels, sources, details, a)
    apply_title_rematch(ids, codes, labels, sources, details, a)
    apply_title_classifier(ids, types, outlets, codes, labels, sources, details, a)

    tbl = pa.table({
        "canonical_id": pa.array(ids, pa.int64()),
        "for2020_codes": pa.array(codes, pa.list_(pa.string())),
        "for2020_labels": pa.array(labels, pa.list_(pa.string())),
        "for2020_source": pa.array(sources, pa.string()),
        "for2020_detail": pa.array(details, DETAIL_TYPE),
    })
    con.register("f", tbl)
    keep = ", ".join(f'p."{c}"' for c in base_cols)
    with tempfile.NamedTemporaryFile(dir=profiles.parent, suffix=".parquet", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    con.execute(f"""
        COPY (SELECT {keep}, f.* EXCLUDE (canonical_id)
              FROM '{profiles}' p LEFT JOIN f USING (canonical_id) ORDER BY p.canonical_id)
        TO '{tmp_path}' (FORMAT parquet, COMPRESSION zstd)
    """)
    tmp_path.replace(profiles)

    print(con.sql(f"""
        SELECT CASE WHEN grouping(for2020_source) = 1 THEN 'TOTAL' ELSE coalesce(for2020_source, '(none)') END AS source,
               count(*) AS works,
               count(*) FILTER (WHERE list_bool_and(list_transform(for2020_codes, x -> length(x) = 4))) AS all_4digit,
               round(avg(len(for2020_codes)), 2) AS codes_per_work
        FROM '{profiles}' GROUP BY ROLLUP (for2020_source) ORDER BY works DESC
    """))


if __name__ == "__main__":
    add_for2020()
