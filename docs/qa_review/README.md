# Plan: QA review guidelines + flag/RFI corpus for a future CanfarTrackManager review agent

## Context

CanfarTrackManager currently hands every calibrated iteration to a human reviewer (AWAITING_REVIEW →
COMPLETE / RESTART / MANUAL REVIEW / HELP REQUESTED, flags entered in the per-track flag sheet,
rebuilt by `trackmanager/flagcmds.py`). We want an agent that reviews the **existing VLA pipeline
outputs** for a track (not one that runs CASA), and proposes flag rows plus a verdict.

This plan is **phase 1 only**: build the evidence base and written guidelines that agent will use.
- Decisions made with the user: (1) the products so far are post-flag, so no blind benchmark yet;
  (2) the work lives in CanfarTrackManager; (3) the flag corpus covers all projects, compared in sky
  frequency.
- The agent stage itself is phase 2, outlined at the end.

### What exists (from exploration)

**Manual flags.** `~/VVINGS/vla_review_products/manual_flags/*.xlsx` has 10 workbooks.
- 1,159 track tabs and 22,269 rows across 15 VLA projects. 20A-346 accounts for about 774 tabs.
- Every tab uses the same template:
  - Header block: SB in E1, data type in J1, target in E3, config in E4, refant-avoid in O1.
  - Row 5 holds the column headers: Apply, Issue Description, Field, Scan, SPW, Antenna, Start, End,
    UVrange, Correlation, QA person.
  - Templates live in `SB_Issue_Tracking.xlsx` (`TEMPLATE-SPECLINES`, `TEMPLATE-CONTINUUM`).
- `SB_Issue_Tracking.xlsx` repeats tabs from the per-target books (146 duplicate SB+type keys).
- There are no independent reviews of one track. The `15A-175_0/1/2` tabs that looked like it are
  different archival tracks whose E1 header was copied from a 20A-346 sheet.
- After dropping duplicates, there are 14.6k applied, non-template rows.
  - The top descriptions are rfi (8.4k), "rfi template", band-edge "BB noise", OH1612 template,
    not on source, bad baseline, beginning/scan start, bad antenna, poor gain scan, phase jump,
    amp gain time N, and failed BP.
  - Speclines rows are spread across selection types, with spw+scan+field, spw+baseline,
    channel-only, scan and antenna the most common.

**Products.** `VLAXL_products/*.tar` holds 17 M31 20A-346 speclines tracks so far (A, B and C
configs; 4–20 GB each, mostly quicklook FITS). Each tarball contains:
- `manual_flagging.txt` (the flags already applied, so these are post-flag products) and
  `casa_pipescript.py`
- `pipeline_aquareport.xml` (per-stage scores, % flagged by applycal) and `weblog.tgz`
- `spw_definitions.npy`: the exact per-SPW frequency, channel width and line label
  (HI, OH1612, …), keyed by SDM SPW id
- `final_caltable_txt/` (delay, BP amp/phase per SPW, gain amp/phase per antenna),
  `scan_plots_txt/` (per field: amp/phase vs chan, time, uvdist), `uvresid_plots/`,
  `casa-*.log` and `quicklook_imaging/*.fits`
- All the plot text files carry a `freq` column in GHz.

**RFI scans.** `rfi_scans/drift_*.tar.gz` holds 50 CSVs from the VLA L-band RFI survey.
- Coverage: 1–2 GHz at 143 kHz resolution, RR and LL, two pointings ("Er" az≈0 el≈34, "S" az≈180
  el≈30), MJD 61150–61353 (Apr–Nov 2026), A config.
- Columns: `frequency` (MHz), `intensity` (Jy), `spw_id`. The metadata sits in the first row only.
- A quick median-over-scans check recovers the expected emitters:
  - aircraft DME/ADS-B 1025–1150 MHz (1030 and 1090 strongest)
  - 1332 MHz radar
  - Inmarsat 1526–1559 MHz
  - GPS L1 1575 MHz
  - Iridium 1626 MHz
  - about 1680 MHz (GOES)
  - 1992 MHz
- These scans are later than every manual flag (2014–2025), so they are a reference, not ground
  truth for older tracks.

**Code to reuse.**
- `trackmanager/flagcmds.py`: `SPW_RE`, `_ids`, `check_row`, `build_commands`, `flag_file`, which
  parse and validate flag selections in exactly the sheet format.
- `trackmanager/archive.py`: the TAP record carries `spw_names`, `center_frequencies`,
  `nums_channels`, `spectral_resolutions` and `_spw_signature()`. This gives an SPW→frequency
  table for any project without the SDM.
- `trackmanager/sheets_bridge.py:586`: CanfarTrackManager tracks save `tracks/<EB>/flag_tab.csv` at
  DONE. This is a second flag source that grows over time.
- `QAPlotter/qaplotter/parse_weblog.py`: `extract_manual_flagging_log`, `extract_source_table`,
  `get_field_intents`.
- `ReductionPipeline/lband_pipeline/spw_setup.py`: `linerest_dict_GHz`, `line_spw_ids`,
  `continuum_spw_ids`.

**External repos.**
- radio-analyst (Claude Code plugin; skills under `.claude/skills/radio-interferometry/`).
  - Adopt its design rule: "tools measure, the skill reasons". Tools return numbers with a
    completeness flag (`COMPLETE / PARTIAL / UNAVAILABLE`, never a silent 0), and thresholds live
    in the guideline text.
  - Also adopt its PASS/WARN/FAIL table with GO / GO-WITH-CONDITIONS / NO-GO, and "warn, don't
    block".
  - Mine its `06-failure-modes.md` and `13-postcal-rfi-flagging.md` for wording.
- radio-bench.
  - Adopt the claim auditor: every number in the agent's report must trace to a product file or
    metric.
  - Adopt the graded-overlap scoring (`set_f1`, jaccard with an over-flag penalty) for later
    comparisons between agent flags and human flags.
- What we do not adopt from either: MS-level tools, running CASA, synthetic-corruption benchmarks.
  Our agent only reads the pipeline products.

## Decisions (from review of this plan)

| Question | Decision |
|---|---|
| Blind "before review" products? | None for now. The transferred products are post-flag, so phase 1 checks residual issues only. The blind benchmark (rerun with template-only flags) is phase 2. |
| Where does the code live? | In CanfarTrackManager: `trackmanager/qa_review/` (optional `qa-review` extra) and `docs/qa_review/`. |
| Which flag corpus? | All projects, compared in sky frequency through per-setup SPW tables. 20A-346 is validated first. |
| What does the agent output? | (i) Recommended flag rows in the track's flag sheet, **unticked**, QA person `AGENT`. (ii) A separate QA report page in the iteration's QA products (`agent_review/index.html`) that links every finding to the QAPlotter plot pages and weblog stage pages behind it. Verdict: suggested only. |
| What does the agent call look like? | A Python `anthropic` tool runner in its own headless session after QA publish. It uses read-only tools over phase-1 functions and a terminal `submit_review` tool that validates rows (`flagcmds`) and evidence links (link catalog). Sketch under Phase 2. |
| Where do corpus outputs live, and how often are they built? | As a versioned, read-only **reference bundle** in the project space (`reference/<date>/`, with `current` pointing at the latest). It is rebuilt by hand with `build-reference` when inputs grow. The agent only reads `current`, and each review records the bundle version. The repo keeps the hand-written guidelines, the generated `.md` summaries and a thresholds snapshot (§1b). |

### Data findings made while implementing

- **No person names** anywhere in the corpus, bundle, docs or agent inputs and outputs. The reviewer
  cell is reduced to TEMPLATE or blank, notes are dropped, and any names inside descriptions are
  redacted when a sheet is read. The agent's own rows are labelled `AGENT`.
- **Reviewer agreement is not measurable** from this corpus. There are no independent reviews, and
  the two-round EBs hold only the flags each round *added*, so they never overlap. The agreement
  ceiling will come from the phase-2 blind benchmark.
- **The 20A-346 correlator setups differ.** TAP lists 3 setups. In the second (32 EBs, 2022
  D configuration) every SPW index after 2 is one lower (OH1612 is SPW 6), so the default template
  rows point at the wrong windows there: `8:40~63` lands on OH1665/1667 instead of the 1680–1704 MHz
  continuum window, and `31:12~26` has no SPW 31. Reviewers left those rows mostly unticked. The
  guidelines gain a check that template rows fit the track's setup, and the template audit is
  reported per setup.
- **TAP center frequency.** It is half a channel above the band midpoint: channel 0 = center −
  bw/2 − width/2. This matches `spw_definitions.npy` and plotms frequencies exactly.
- **MS SPW numbering.** It is chosen per project and data type by scoring the renumbering schemes
  against the flag rows. Identity wins everywhere except 14B-212 continuum (lines renumbered). Only
  65 of 12,343 applied interval rows fall out of range, almost all typos such as `7:400~512`.
- **Old archive names.** Some EBs use old-style names (`20A-346_sb…_1_1.<mjd>`); these are matched
  by SB id + MJD.

- **Copied tabs.** The same tab often appears in a per-target workbook and in `SB_Issue_Tracking.xlsx`. Tabs with identical rows count once, and the per-target book wins.
- **Review rounds.** Early 20A-346 tracks have two rounds per EB:
  - an older `Lines <X>` / `<X>` pair (speclines / continuum, no data type in J1);
  - a later `<X>_sp` / `<X>_co` pair.

  Each distinct tab is kept as a separate *review* of the track. Per-track occupancy uses their union.
- **Archival label tabs.** The 14A-235 / 15A-175 tabs are named `<project>_<n>`. Three of them carry a stale E1 SB copied from a 20A-346 sheet, so the tab name is used as the track id. Their data type is continuum (per the FRONT tab), and their frequencies can be mapped only when the project has a single TAP setup.
- **Data type.** It comes from J1, else from the tab name (`Lines…`, `_sp`, `_co`), else from the other tab of the same track. CanfarTrackManager `flag_tab.csv` sheets are one per track (`combined`).
- **Messy cells.** Typed values include `56.0`, `13.0`, `0:30` (a single channel), `5, 7, 10` and times with `.0`. All are normalized. `sheet_problems` records what `flagcmds.check_row` would refuse today.
- **SPW tables.** TAP gives the full SDM SPW list (names `EVLA_L#A0C0#N`, center frequencies, channel counts, widths). For 20A-346 speclines, product `spw_definitions.npy` keys equal the SDM SPW index; whether that holds for other setups and continuum MSes is checked per setup and recorded as `verified` / `assumed`.

## Approach

### 1. New subpackage `trackmanager/qa_review/`

- Optional dependency group `qa-review = ["numpy", "pandas", "openpyxl"]` in `pyproject.toml`.
- The controller core stays stdlib + pyyaml, so nothing in `trackmanager/` outside this
  subpackage imports it.
- Runs with `/opt/conda/bin/python`, which already has numpy, pandas and openpyxl.

| Module | Purpose |
|---|---|
| `flag_corpus.py` | Read the workbooks (a working draft of the reader exists in this session's scratchpad), CanfarTrackManager `flag_tab.csv` files and `manual_flagging.txt` into one normalized table. Columns: project, EB/SB, target, config, obs date, data type, reviewer, apply, is_template, raw description, selection columns. Drop duplicates across workbooks; keep multi-reviewer tabs as a separate set. Parse selections with `flagcmds._ids` / `SPW_RE`, and record rows that fail as `unparsed` rather than dropping them. |
| `taxonomy.py` | Map descriptions to rule-based categories: `rfi`, `rfi_template`, `band_edge`, `bad_antenna`, `bad_baseline`, `scan_start_quack`, `not_on_source`, `poor_scan`, `gain_amp_outlier`, `gain_phase_jump`, `bandpass_failure`, `cal_specific_rfi`, `other`. Also derive a structural type from the populated columns (chan / spw / ant / baseline / scan / time / field). Print the most common unmatched descriptions so the rules can be extended. |
| `spw_freq.py` | SPW→frequency tables for each setup (keyed by `archive._spw_signature`). Sources in order: product `spw_definitions.npy` (exact, keyed by `origname` SDM index), then cached TAP rows via `archive.py`. Convert `spw[:chanA~chanB]` to topocentric MHz intervals. Validate TAP against `spw_definitions.npy` on the 17 20A-346 tracks, including how speclines and continuum MS SPW ids relate (the speclines template uses SPW 0–13, the continuum template 16–31). Cache results to JSON. |
| `rfi_reference.py` | Load the RFI survey CSVs. For each frequency bin compute the median intensity over baseline, the occupancy across scans (>3× baseline), the RR/LL difference and the Er/S pointing difference. Merge with a short hand-written table of known L-band allocations (GPS L1/L2/L5, GLONASS, Galileo, Iridium, Inmarsat, DME/ADS-B 1025–1150, ~1.2–1.35 GHz radars, GOES ~1.68 GHz). Output `rfi_reference.csv`. |
| `rfi_stats.py` | Frequency occupancy from the manual flags. For each track, take the union of flagged MHz intervals over the frequencies it observed; occupancy is the fraction of observing tracks that flagged each bin. Split by config, year, calibrator vs target and time-limited vs whole-track, and separate channel-level from whole-SPW flags. Cross-match against `rfi_reference.csv` and against the TEMPLATE rows (which template rows reviewers turn on or off, and the residual hot spots no template covers). |
| `other_stats.py` | Flags that are not RFI: antenna frequency by year (hardware history; refant-avoid column), durations of time-limited flags per category, whole-scan flags on calibrators, baseline flags, category frequencies per project. No reviewer agreement (not measurable from this corpus; see Decisions). |
| `product_metrics.py` | One products tar or folder in, a `metrics.json` per track out. Stream the tar members (`tarfile`); skip FITS by default; cache by tar name+size. Metrics: AQUA stage scores and % flagged; weblog flag summaries (flagdata, checkflag, applycal per SPW/antenna); BP amp/phase scatter and outlier channels per antenna/SPW; gain phase jumps and amp outliers per antenna vs time; delays; calibrator `amp_chan` spikes and target `amp_chan` residual spikes in MHz; uv residual scatter; CASA log SEVERE/WARN counts and known error signatures; missing-product checks. Each metric carries a completeness flag. |
| `residual_check.py` | Checks on post-flag products (what we can test now). (a) Applied flags took effect: channels flagged in `manual_flagging.txt` are absent or blank in the `amp_chan` text. (b) Residual RFI candidates: spikes that remain in target/calibrator spectra, ranked by RFI-survey and corpus occupancy at that frequency. (c) Outlier antennas or scans left in the caltables. The output is a candidate list, used to check the guideline rules for false positives. |
| `__main__` / CLI | `python -m trackmanager.qa_review corpus --flags <dir> [--flag-csv-root <run>] --out <dir>`, `... rfi-ref --scans <tar or dir>`, `... products <tar…> --out <dir>`, `... report --out <dir>`. All are idempotent, so the commands can simply be rerun as more products arrive. |

### 1b. Reference products: what is built once, where it lives, how it is refreshed

There are two kinds of computation, kept apart:

- **The reference bundle** is built offline, refreshed now and then, and read-only for the agent.
  - It is built from the whole corpus: the manual-flag workbooks, every `flag_tab.csv` of tracks
    that reached DONE, the RFI survey scans, and the metrics of every product set reviewed so far.
  - Built by `python -m trackmanager.qa_review build-reference --config <qa_review.yaml>`, which runs
    corpus → spw_freq → rfi_reference → rfi_stats → other_stats → product metrics for any new tars →
    thresholds → generated docs.
  - Slow steps are cached, so a refresh only processes what is new (a new workbook export, newly
    DONE tracks, newly transferred tars, new iterations). Keys: tars by name + size; iteration
    folders by their members' total size and newest mtime; workbooks by content hash. Each key
    carries the code version (`METRICS_VERSION`, `CORPUS_VERSION`, recorded in `manifest.json`),
    so a version bump recomputes.
  - Only the latest iteration of each EB counts (tar suffix `-<i>`, or `iter_<n>`); an earlier one
    is used only when the latest cannot be read (`manifest.product_fallbacks`).
- **Per-review work** runs at review time for the one track under review:
  - `product_metrics` on that iteration's products (written next to them as
    `agent_review/metrics.json`);
  - lookups into the reference bundle.
  - It never recomputes corpus statistics.

Layout in the project space, configurable as `qa_review.reference_root`:

```
/arc/projects/VVINGS/qa_review/
  inputs/                       raw inputs as received (workbook exports, rfi_scans tarballs); read-only
  cache/                        per-module intermediates (parsed tabs, per-tar metrics), safe to delete
  reference/
    2026-12-13/                 one immutable bundle per build
      manifest.json             build time, code commit, input files + checksums, row/track counts
      flags_normalized.parquet  every deduplicated flag row (+ category, MHz intervals)  [large]
      spw_setups.json           SPW→frequency table per setup signature
      rfi_reference.csv         RFI-survey bands (level, occupancy, RR/LL, pointing)
      rfi_occupancy.csv         manual-flag occupancy per 0.1 MHz bin × config × year × cal/target
      rfi_bands.csv             merged band list: MHz range, flag occupancy, survey level, source, template coverage
      antenna_history.csv       per antenna × year/config: flag rate, refant-avoid count
      track_metrics_summary.csv one row per reviewed product set (from metrics.json)
      thresholds.yaml           the numeric triggers guidelines.md refers to (+ the percentile they came from)
      docs/                     rfi_frequencies.md, corpus_summary.md: generated from this bundle
    current -> 2026-12-13       symlink, switched only after a build completes and validates
```

- **What the agent reads:** only `reference/current/` (through `rfi_stats.lookup`,
  `thresholds.yaml` and so on). Each `agent_review.json` records the bundle version it used, so a
  review can be reproduced against the reference it saw.
- **The repo keeps only what is written by hand:** this plan and `docs/qa_review/guidelines.md`,
  which names thresholds by key (e.g. `ant_flag_frac_vs_median`) rather than hard-coding numbers.
- **The generated docs live in each bundle** (`reference/<date>/docs/`, read through
  `reference/current/docs/`): `rfi_frequencies.md` and `corpus_summary.md`, stamped with the
  bundle id. They describe one project's data, change with every build, and so match the bundle
  the agent reads; compare two builds with `diff reference/<old>/docs reference/<new>/docs`.
  (Decided 2026-12-15; the first draft kept them, and a thresholds snapshot, in the repo.)
- Tables, generated docs and thresholds never go in the repo.
- **Refresh cadence:** run by hand for now (new workbook exports, a batch of transferred products).
  Later, the controller can flag the bundle as stale once N new tracks reach DONE since the last
  build (shown on the dashboard), without rebuilding it automatically.
- **Validation before `current` moves:**
  - counts are not lower than the previous bundle unless inputs were removed;
  - fewer than 2% of rows unparsed;
  - the known bands (1030/1090/1575/1626 MHz) are present;
  - and a diff summary against the previous bundle is written into `manifest.json`.

### 2. Guidelines: `docs/qa_review/`

- `guidelines.md` is the document the future agent loads; human reviewers can read it too.
  - **Scope and inputs.** The exact product files the agent reads, and what it must not do (run CASA,
    edit the sheet beyond proposing rows).
  - **Per-product checklist.** For each product, what to compute and a provisional threshold, set
    from corpus percentiles in `metrics.json` (e.g. an antenna's flag fraction above k× the array
    median, a BP channel deviation, a gain phase jump in degrees per scan, AQUA stage score floors).
    Each threshold notes the corpus evidence behind it.
  - **Issue taxonomy.** One entry per category: how it appears in the products, how reviewers have
    flagged it (selection form and typical extent from `rfi_stats` / `other_stats`), and an example
    sheet row that passes `flagcmds.check_row`.
  - **Pipeline failure modes.** Missing products, a failed QA step, fluxboot fit failure, a BP on a
    weak or RFI-hit calibrator, SPWs flagged entirely, refant issues, and CASA log signatures.
  - **Decision rules.** Map the PASS/WARN/FAIL table to the existing verdicts in
    `trackmanager/review.py` (pass, restart, manual_review, help_requested), plus refant
    avoid/keep.
  - **Reporting rules.** Every claim cites a file or metric (claim audit); `UNAVAILABLE` is never
    reported as fine.
- `rfi_frequencies.md`, generated from `rfi_stats` + `rfi_reference`:
  - a table of persistent and intermittent bands with MHz range, manual-flag occupancy, RFI-survey
    occupancy and level, likely source, which 20A-346 SPWs and channels it hits, and the
    recommendation (template, check every track, or calibrator-only);
  - a list of suggested additions or removals for the TEMPLATE rows.
- `corpus_summary.md`, generated:
  - corpus size by project, config and year;
  - category frequencies;
  - antenna history;
  - and what the 17 product sets show.
- Every `build-reference` writes them into its bundle's `docs/`; `python -m trackmanager.qa_review
  docs --bundle DIR` regenerates them after a generator change.

### 3. Tests (`tests/test_qa_review_*.py`, small synthetic fixtures under `tests/fixtures/qa_review/`)

- **Workbook parsing.** A workbook generated by openpyxl in the test: template header, template
  rows, duplicate tabs, and a malformed SPW.
- **SPW conversion.** `spw:chan` → MHz using a fixture SPW dict copied from one
  `spw_definitions.npy`.
- **Taxonomy.** Categorization of a list of descriptions.
- **RFI survey loader.** A 3-row CSV with header-only metadata.
- **Caltable/plot text.** The parser on 20-line snippets in the products' text format.
- **Residual check.** "Applied flag took effect" on a tiny `amp_chan` + `manual_flagging.txt` pair.

The existing suite must keep passing without numpy or pandas: the tests skip if `qa-review` deps
are missing.

## Phase 2 (outline only, not in this plan's work)

Phase 2 is a `REVIEW_AGENT` step after QA publish.
- It runs headless with `guidelines.md` + `product_metrics`, and writes proposed flag rows
  (unticked, QA person "AGENT", category in the description) and a suggested verdict with a
  cited report into the track's flag sheet.
- The human reviewer still decides.
- Blind benchmark: rerun a sample of tracks with template-only flags and score agent rows against
  the sheet rows with set-F1 per axis. That benchmark also supplies the agreement ceiling, which
  the current corpus can't.
- Call sketch:
  - Command: `python -m trackmanager.qa_review.agent --products <iter dir> --metrics <json>`, run in
    its own headless session after QA publish.
  - API: Python `anthropic` beta tool runner (`client.beta.messages.tool_runner`).
  - Model settings: `claude-opus-5-5`, adaptive thinking, effort `high`, server-side `fallbacks="default"`.
  - System prompt: `guidelines.md` + `rfi_frequencies.md` (cacheable prefix).
  - User message: `metrics.json`, `manual_flagging.txt` and the **link catalog** (below).
  - Read-only tools wrap phase-1 functions: `spectrum`, `caltable`, `rfi_history`.
  - The terminal tool `submit_review(verdict, findings, rows, refant_avoid)` checks two things and
    returns any problems so the agent can fix them:
    - rows pass `flagcmds.build_commands`;
    - every finding and row cites at least one evidence id that exists in the catalog.
  - Alternative: Managed Agents. Not chosen, because the products live on `/arc`.
- Phase 1 module APIs (`product_metrics.spectrum/caltable`, `rfi_stats.lookup`) are designed so these
  tools are thin wrappers.

### Agent outputs (two, both written by our code from the validated `submit_review` call)

1. **Recommended flags → the track's flag sheet, not enabled.**
   - The bridge appends one row per recommendation with Apply = FALSE and QA person `AGENT`.
   - Issue Description reads `[AGENT] <category>: <short reason>`. Selection columns are filled as a
     human would fill them.
   - A link to that finding's anchor on the report page goes in the row (description, or the
     notes/Check cell if `spec_v1.yaml` has one; checked during implementation).
   - Rows already in the sheet are not duplicated.
   - The reviewer ticks the rows they accept. Nothing reaches a rerun unless ticked, so
     `review.py` / `flagcmds.py` don't change.
   - The suggested verdict is shown in the report, never written to the verdict cell.
2. **QA report page in the QA products, separate from the QAPlotter pages.**
   - Files: `<products_dir>/<EB>/iter_<n>/agent_review/index.html`, plus `agent_review.json` (the raw
     validated output and model/version provenance).
   - Page contents:
     - the suggested verdict and a summary;
     - a PASS/WARN/FAIL table per check;
     - one section per finding (anchor `#f<k>`), giving the issue, the numbers behind it, the
       proposed flag rows, and **links to the evidence**;
     - a list of checks that could not run (`UNAVAILABLE`).
   - Styling is inline (the ARC files service serves `.css` as text/plain). Group read goes through
     `qa.grant_qa_read`.
   - Linked from the QAPlotter home nav (an "Agent Review" entry, added by a `fix_nav.py`-style
     post-step) and from the per-track index page in `trackmanager/qa.py`.
   - Written with the same atomic `write_if_changed`.
- **Link catalog** (new `qa_review/links.py`, used by both the prompt and the renderer).
  - The catalog is built by scanning the generated pages, so only existing targets are offered:
    - QAPlotter: `scan_plots_QAplots/linker_<field>.html` (per field) and the target amp-time /
      amp-freq summary pages; `final_caltable_QAplots/linker_bp_<i>.html` (the index is mapped to
      the caltable name from that page's sidebar); `quicklook_imaging_figures/linker_ql_<i>.html`;
      `manualflag_check.html`.
    - Weblog: `weblog/html/stage<N>/t2-4m_details.html`, with N mapped from stage name via
      `pipeline_aquareport.xml` (numbering differs between pipeline scripts), plus the top-level
      `t1-*` / `t2-*` pages.
  - The agent cites ids (e.g. `field:M31LARGE_12`, `cal:finalBPcal_amp_spw7`, `stage:hifv_checkflag#2`).
  - The renderer turns ids into relative hrefs, and rejects unknown ids at `submit_review` time.
- Tests: link catalog on a fixture products tree; report render (anchors, hrefs resolve, inline CSS);
  sheet rows appended unticked and not duplicated (fake sheets backend, as in `test_sheets_bridge.py`).

## Verification

1. `cd ~/vla_processing/CanfarTrackManager && /opt/conda/bin/python -m pytest -q`: new and
   existing tests pass.
2. `python -m trackmanager.qa_review corpus --flags ~/VVINGS/vla_review_products/manual_flags --out <dir>`.
   Row and tab counts should match the exploration (1,159 tabs; about 14.6k applied non-template
   rows), and fewer than 2% of rows should be unparsed.
3. `rfi-ref` on the `rfi_scans` tarball. The top bands should include 1030, 1090, 1332, 1526–1559,
   1575, 1626 and 1680 MHz.
4. `spw_freq` validation: TAP-derived frequencies should match `spw_definitions.npy` within one
   channel for all 17 products.
5. `products` on all 17 tars, then `residual_check`. Every `manual_flagging.txt` channel flag
   should show as flagged in the `amp_chan` text. Inspect the residual-RFI candidate list by hand on
   2–3 tracks against the QAPlotter pages.
6. Read the generated `rfi_frequencies.md`. The OH1612 template band (SPW 7:400~511) and the
   template rows for SPW 0 and 8 should appear as high-occupancy bands that agree with the RFI
   survey.
