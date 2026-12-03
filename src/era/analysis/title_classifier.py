"""Local text classifier: predict a work's OpenAlex subfield from its ERA metadata.

Trained on the ~427k ERA works that have an OpenAlex primary-topic subfield
(the native OpenAlex/ASJC label, no crosswalk involved), and applied to works
with no FOR2020 evidence. The predicted subfield is then converted to FOR2020
with the ResearchClassification resolver, exactly as for any OpenAlex work.

Inputs per work: title (word 1-2 grams + character 3-5 grams), outlet (book /
conference / journal title; word 1-2 grams + character 3-5 grams), publisher
(words) and ERA output type. Titles and outlets are repaired with ftfy first,
and numbering prefixes such as "Chapter 5 -" or "Part II:" are stripped from
titles (they mostly occur in biomedical handbooks and mislead the model).
Model: linear classifier with logistic loss (SGD), giving a probability per
group.

Validation holds out whole outlets (books, conferences, journals), so no
chapter of a test book is seen in training, and reports accuracy separately
for the output types that the classifier will actually be applied to.

    python -m era.analysis.title_classifier validate   # held-out accuracy
    python -m era.analysis.title_classifier apply      # predict uncoded works
    python -m era.analysis.title_classifier apply --refit   # refit the model first

`apply` fits on all labelled works the first time (about 11 minutes) and saves
the fitted model to M_DRIVE/era_models/ (about 1 GB; outside the repo), so
later runs only predict. Use --refit after changing features or training data.
It writes data/era_title_classifier_predictions.parquet, which
era.analysis.assign_for2020 uses as its last-resort source.
"""

from __future__ import annotations

import re
import sys
import time

import duckdb
import ftfy
import joblib
import numpy as np
import scipy.sparse as sp
from research_classification import Resolver
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import SGDClassifier
from sklearn.model_selection import GroupShuffleSplit
from sklearn.preprocessing import LabelEncoder

from era.config import DATA_DIR, M_DRIVE

PROFILES = DATA_DIR / "era_work_profiles.parquet"
PREDICTIONS = DATA_DIR / "era_title_classifier_predictions.parquet"
APPLY_TYPES = ("Book Chapter", "Conference Publication", "Research Report for External Body", "Book")
SEED = 20261203
MODEL = M_DRIVE / "era_models" / "title_classifier.joblib"
# Leading numbering: "chapter 5 - ", "ch. 3: ", "part ii - ", "section 4. ", "chapter twelve: "
PREFIX = re.compile(r"^(?:chapter|ch\.?|part|section)\s+(?:[0-9]+|[ivxlc]+|one|two|three|four|five|six|seven|"
                    r"eight|nine|ten|eleven|twelve)\s*[-:.\u2013\u2014]\s*")


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", ftfy.fix_text(s or "")).strip().lower()


def _title(s: str | None) -> str:
    return PREFIX.sub("", _clean(s))


def _outlet_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _clean(s)).strip()


def load(con: duckdb.DuckDBPyConnection, where: str) -> list[tuple]:
    return con.sql(f"""
        SELECT canonical_id, research_output_type, era_title,
               coalesce(era_outlet, era_conference_name, era_journal_title) AS outlet,
               era_publisher, oax_subfield_id, for2020_codes, for2020_source
        FROM '{PROFILES}' WHERE {where}
    """).fetchall()


class Features:
    def __init__(self) -> None:
        self.vecs = {
            "title_w": TfidfVectorizer(ngram_range=(1, 2), min_df=3, max_features=400_000, sublinear_tf=True),
            "title_c": TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=5, max_features=400_000,
                                       sublinear_tf=True),
            "outlet_w": TfidfVectorizer(ngram_range=(1, 2), min_df=3, max_features=200_000, sublinear_tf=True),
            "outlet_c": TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=5, max_features=200_000,
                                        sublinear_tf=True),
            "publisher": TfidfVectorizer(min_df=3, sublinear_tf=True),
            "type": TfidfVectorizer(token_pattern=r".+", lowercase=False),
        }
        self.weights = {"title_w": 1.0, "title_c": 1.0, "outlet_w": 0.7, "outlet_c": 0.5, "publisher": 0.3,
                        "type": 0.5}

    @staticmethod
    def _cols(rows):
        return {
            "title_w": [_title(r[2]) for r in rows],
            "title_c": [_title(r[2]) for r in rows],
            "outlet_w": [_clean(r[3]) for r in rows],
            "outlet_c": [_clean(r[3]) for r in rows],
            "publisher": [_clean(r[4]) for r in rows],
            "type": [r[1] or "" for r in rows],
        }

    def fit_transform(self, rows):
        cols = self._cols(rows)
        return sp.hstack([self.vecs[k].fit_transform(cols[k]) * self.weights[k] for k in self.vecs]).tocsr()

    def transform(self, rows):
        cols = self._cols(rows)
        return sp.hstack([self.vecs[k].transform(cols[k]) * self.weights[k] for k in self.vecs]).tocsr()


def make_model() -> SGDClassifier:
    return SGDClassifier(loss="log_loss", alpha=2e-7, max_iter=15, tol=None, n_jobs=-1, random_state=SEED)


def labelled_rows(con) -> tuple[list[tuple], list[str]]:
    rows = load(con, "oax_subfield_id IS NOT NULL")
    return rows, [row[5] for row in rows]


def for2020_of(subfields) -> dict[str, tuple[str, str, float]]:
    r = Resolver()
    out = {}
    for sf in set(subfields):
        try:
            x = r.resolve(sf, "OAX", "FOR2020")
            out[sf] = (x.code, x.label, float(x.confidence))
        except (LookupError, ValueError):
            out[sf] = (None, None, None)
    return out


def validate() -> None:
    t0 = time.time()
    con = duckdb.connect()
    rows, y_codes = labelled_rows(con)
    groups = [_outlet_key(r[3]) or f"_id{r[0]}" for r in rows]
    print(f"Labelled works: {len(rows):,}; classes: {len(set(y_codes))}  [{time.time() - t0:.0f}s]")

    tr, te = next(GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=SEED).split(rows, groups=groups))
    rows_tr, rows_te = [rows[i] for i in tr], [rows[i] for i in te]
    enc = LabelEncoder().fit(y_codes)
    y = enc.transform(y_codes)

    feats = Features()
    X_tr = feats.fit_transform(rows_tr)
    X_te = feats.transform(rows_te)
    print(f"Features: {X_tr.shape[1]:,}; train {len(tr):,} / test {len(te):,} (no outlet in both)  "
          f"[{time.time() - t0:.0f}s]")

    model = make_model().fit(X_tr, y[tr])
    print(f"Trained  [{time.time() - t0:.0f}s]")
    P = model.predict_proba(X_te)
    top = np.argsort(-P, axis=1)[:, :3]
    yt = y[te]
    pred = enc.inverse_transform(top[:, 0])
    truth = enc.inverse_transform(yt)
    fmap = for2020_of(enc.classes_)
    top1 = top[:, 0] == yt
    top3 = (top == yt[:, None]).any(axis=1)
    field = np.array([p[:2] == t[:2] for p, t in zip(pred, truth)])
    fg = np.array([fmap[p][0] is not None and fmap[p][0] == fmap[t][0] for p, t in zip(pred, truth)])
    fd = np.array([fmap[p][0] is not None and fmap[t][0] is not None and fmap[p][0][:2] == fmap[t][0][:2]
                   for p, t in zip(pred, truth)])
    conf = P[np.arange(len(yt)), top[:, 0]]
    types = np.array([r[1] for r in rows_te])

    print("\nHeld-out accuracy (outlets unseen in training)")
    print(f"{'Output type':36s}{'n':>8s}{'subfield':>10s}{'top-3':>8s}{'field':>8s}{'FOR grp':>9s}{'FOR div':>9s}")
    for t in ("Journal Article", *APPLY_TYPES, "ALL non-journal (target types)"):
        m = np.isin(types, APPLY_TYPES) if t.startswith("ALL") else types == t
        if m.sum():
            print(f"{t:36s}{m.sum():8,d}{top1[m].mean():10.1%}{top3[m].mean():8.1%}{field[m].mean():8.1%}"
                  f"{fg[m].mean():9.1%}{fd[m].mean():9.1%}")

    m = np.isin(types, APPLY_TYPES)
    print("\nTarget types by classifier confidence (probability of its top subfield)")
    print(f"{'confidence':>12s}{'share':>8s}{'subfield':>10s}{'field':>8s}{'FOR grp':>9s}{'FOR div':>9s}")
    for lo, hi in ((0.8, 1.01), (0.6, 0.8), (0.4, 0.6), (0.2, 0.4), (0.0, 0.2)):
        bb = m & (conf >= lo) & (conf < hi)
        if bb.sum():
            print(f"{lo:5.1f}-{min(hi, 1):4.1f}{bb.sum() / m.sum():8.1%}{top1[bb].mean():10.1%}{field[bb].mean():8.1%}"
                  f"{fg[bb].mean():9.1%}{fd[bb].mean():9.1%}")

    # Sanity check on hand-estimated uncoded works.
    hand = {5042648: "3903", 5744769: "4408", 5528406: "3801", 4839750: "4705", 5737284: "4301",
            4840539: "4008", 5042619: "3003", 5668059: "4705", 5370038: "4705", 5740515: "4303"}
    rows_h = load(con, f"canonical_id IN ({','.join(map(str, hand))})")
    Ph = model.predict_proba(feats.transform(rows_h))
    r = Resolver()
    print("\nUncoded works I estimated by hand (model trained on 80% split)")
    names = dict(con.sql(f"SELECT DISTINCT oax_subfield_id, oax_subfield FROM '{PROFILES}' "
                         "WHERE oax_subfield_id IS NOT NULL").fetchall())
    for row, p in zip(rows_h, Ph):
        best = np.argsort(-p)[0]
        sf = enc.inverse_transform([best])[0]
        g = fmap[sf]
        mark = "=" if g[0] == hand[row[0]] else ("~" if g[0] and g[0][:2] == hand[row[0]][:2] else "x")
        print(f"  {mark} hand {hand[row[0]]}  -> {sf} {names.get(sf, '')} ({p[best]:.2f}) -> {g[0]} {g[1]}"
              f"  | {_clean(row[2])[:55]}")
    print(f"\nDone in {time.time() - t0:.0f}s")


def fitted(refit: bool = False):
    """The model fitted on every labelled work: loaded from MODEL, or fitted and saved."""
    if MODEL.exists() and not refit:
        return joblib.load(MODEL)
    t0 = time.time()
    rows, y_codes = labelled_rows(duckdb.connect())
    enc = LabelEncoder().fit(y_codes)
    feats = Features()
    model = make_model().fit(feats.fit_transform(rows), enc.transform(y_codes))
    model.coef_ = model.coef_.astype(np.float32)  # halves the file; probabilities change < 1e-6
    print(f"Trained on {len(rows):,} works  [{time.time() - t0:.0f}s]")
    MODEL.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump((feats, enc, model), MODEL)
    print(f"Saved model to {MODEL}  [{time.time() - t0:.0f}s]")
    return feats, enc, model


def apply(refit: bool = False) -> None:
    """Predict a subfield for works with no FOR2020 code from any other source."""
    t0 = time.time()
    feats, enc, model = fitted(refit)
    con = duckdb.connect()
    target = load(con, "for2020_codes IS NULL OR for2020_source = 'title_classifier'")
    P = model.predict_proba(feats.transform(target))
    top = np.argsort(-P, axis=1)[:, :3]
    fmap = for2020_of(enc.classes_)
    out = []
    for row, t, p in zip(target, top, P):
        sfs = enc.inverse_transform(t)
        out.append((row[0], sfs[0], float(p[t[0]]), list(sfs), [float(p[i]) for i in t],
                    fmap[sfs[0]][0], fmap[sfs[0]][1], fmap[sfs[0]][2]))
    con.execute("""CREATE TABLE pred (canonical_id BIGINT, pred_subfield_id VARCHAR, pred_prob DOUBLE,
        top3_subfield_ids VARCHAR[], top3_probs DOUBLE[], for2020_code VARCHAR, for2020_label VARCHAR,
        for2020_confidence DOUBLE)""")
    con.executemany("INSERT INTO pred VALUES (?, ?, ?, ?, ?, ?, ?, ?)", out)
    con.execute(f"COPY pred TO '{PREDICTIONS}' (FORMAT parquet)")
    print(f"Wrote {len(out):,} predictions to {PREDICTIONS}  [{time.time() - t0:.0f}s]")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "validate"
    if cmd == "apply":
        apply(refit="--refit" in sys.argv)
    else:
        validate()
