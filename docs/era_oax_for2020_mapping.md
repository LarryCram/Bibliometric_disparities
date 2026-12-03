# ERA 2018 works → OpenAlex → FOR2020

**Scope.** 455,741 canonical ERA 2018 works (deduplicated from 567,647 submissions, 40 HEPs). Output: `data/era_work_profiles.parquet`, one row per work.

**OpenAlex link.** DOI match, then normalised title (Jul26 exports); 427,647 works have an Oct26 primary-topic subfield. A later exact-title pass over all Oct26 works (`oax_title_rematch`) recovers 573 more, mostly chapters typed `other`. A chapter with no topics takes its parent book's topic via the DOI stem.

**FOR2020 assignment** (`assign_for2020`). The first source that applies wins:

| Source | Works | Rule |
|---|---|---|
| era_journal | 314,364 | Journal's FOR2008 codes, kept only where the paper's OpenAlex topics confirm them; else the top topic's group |
| creative_rules | 6,108 | NTRO category prior + keywords |
| oax_subfield | 118,582 | Primary-topic subfield → FOR2020 (ResearchClassification resolver) |
| trove_for_label | 475 | Trove FoR subject; used only if the work has no OpenAlex subfield |
| creative_fallback | 577 | 3699 |
| book_inheritance | 3,539 | Majority code of coded chapters in the same book |
| oax_title_rematch | 573 | As above |
| title_classifier | 11,523 | TF-IDF + logistic model predicts the subfield from title, outlet, publisher and type |

Every work is coded; 99.7% have only 4-digit groups. `for2020_detail` records the provenance and confidence of each code.

**Caveats.**
- **Classifier accuracy.** Held-out, it gets 44% of 4-digit groups and 64% of divisions right; above 0.8 confidence, 65% and 82%. Hand checks show most misses fall in an adjacent field. Same-book chapters pool their predictions.
- **OpenAlex taxonomy.** About 14 topics sit in the wrong subfield (e.g. ore deposits → Economics), affecting about 1,200 works; this matters only for small groups such as 5109.
- **Snapshot instability.** OpenAlex subfields changed for 34% of works between Jul26 and Oct26.
- **No authors.** ERA records no author names.
