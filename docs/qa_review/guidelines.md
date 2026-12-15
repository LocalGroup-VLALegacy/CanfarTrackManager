# QA review guidelines for VLA pipeline products (L band, LGLBS / VVINGS)

This document is for whoever reviews one calibrated iteration of a track. That can be the review
agent or a human reviewer. It covers what to look at, what counts as a problem, how to propose
flags, and how to choose a verdict.
- Numbers live in the reference bundle (`<reference_root>/reference/current/`; for VVINGS,
  `/arc/projects/VVINGS/qa_review/reference/current/`): thresholds in `thresholds.yaml`, and in
  `docs/` the RFI frequencies (`rfi_frequencies.md`) and corpus statistics (`corpus_summary.md`).
  This document names them by key, so it stays valid when the bundle is rebuilt.
- How the bundle is built: `README.md`.

## 1. Scope

**In scope.** The products of one iteration: `products/` from ReductionPipeline, plus the QAPlotter
pages built from them.

**What the reviewer does:**
- proposes flag rows for the track's flag sheet. Rows are proposed **unticked**; a human ticks the
  ones to apply;
- proposes a verdict: COMPLETE / RESTART / MANUAL REVIEW / HELP REQUESTED;
- writes a report in which every finding links to the plot or weblog page that shows it.

**Not in scope:**
- running CASA or editing the MS;
- writing the verdict cell;
- ticking rows;
- naming people anywhere in rows, reports or descriptions. The agent's rows say `AGENT` in the
  QA-person column.

## 2. Inputs, and how to read them

| Product | Metric section (`product_metrics`) | What it is for |
|---|---|---|
| `pipeline_aquareport.xml` | `aqua` | per-stage QA scores; total flagged after applycal |
| `weblog.tgz` | `weblog` | per-stage notifications (warnings), QA reasons, flag summary tables |
| `manual_flagging.txt` | `manual_flags` | flags already applied in this iteration (template + reviewer rows) |
| `spw_definitions.npy` | `spw` | this track's SPWs: frequencies, channel widths, line labels |
| `final_caltable_txt/` | `delays`, `bandpass`, `gains` | per-antenna calibration solutions |
| `scan_plots_txt/*_amp_chan.txt` | `spectra` | time- and baseline-averaged spectra per field: RFI, missing channels |
| `scan_plots_txt/*_amp_time.txt` | `time` | channel-averaged amplitude vs time per field: bursts, bad times |
| `scan_plots_txt/*_amp_ant1.txt` | `antennas` | calibrator amplitude per antenna |
| `scan_plots_txt/*_ampresid_uvwave.txt` | `uvresid` | calibrator residuals vs uv distance |
| `weight_outliers.json` | `weights` | visibility-weight outliers after statwt (infinite or >100σ) and their hub antennas |
| `casa-*.log` | `casa_logs` | SEVERE messages and known failure signatures |

**Status rule.** Every section carries `status`: COMPLETE, PARTIAL or UNAVAILABLE. An UNAVAILABLE
check is reported as *not done*, never as passed. Products made before 2026-12 have no
`weight_outliers.json`, so their `weights` check is UNAVAILABLE.

## 3. Checks, in the order to run them

### 3.1 Did the pipeline run correctly?

- **Missing products.** `inventory`, and the `missing_products` finding. A missing weblog,
  caltable export or scan-plot export means the QA itself is incomplete.
  - Verdict: HELP REQUESTED, unless a RESTART is expected to fix it.
- **CASA logs.**
  - The signatures `no_unflagged_data`, `insufficient_antennas`, `fluxscale_failure`,
    `solve_failure`, `exception` and `memory` point at a failed or degraded stage.
  - Known benign SEVERE: flagcmd's "There are no unapplied flags in the input".
- **Weblog notifications.** Each warning names its stage and page. Common ones:
  - *Online flag file … not found; online flagging disabled.* The SDM's online flags were not
    used. Report it. A RESTART does not fix it, so mark it for the operator.
  - *Antenna eaNN, spws … have a flagging fraction of 1.0.* That antenna is gone in those SPWs.
    Check whether it is a manual flag in `manual_flagging.txt` (expected) or not (a dead antenna;
    report it, and consider refant avoid).
  - *Scan N is completely flagged and missing from calibrators.ms.* This is expected when
    `manual_flagging.txt` flags that scan; otherwise investigate.
- **Low stage scores.** Any stage QA score below 0.9 (`low_stage_score`).
  - `hifv_flagdata` is usually about 0.7 for L band: its score reflects the deterministic flagged
    fraction, so read the reason text rather than the number.
  - Compare `target_flagged_pct` with `track_metrics_summary.csv`. A track far above its siblings
    in the same configuration loses sensitivity and needs a look.
- **Template rows fit the setup** (`setup_fit`).
  - A template row naming an SPW the setup lacks, or channels past an SPW's end, was written for
    another correlator setup.
  - 20A-346 has two main setups. In the 2022 D-configuration one, every SPW index after 2 is one
    lower, so `8:40~63` lands on OH1665/1667 and `31:12~26` does not exist.
    `corpus_summary.md` lists the projects with more than one setup.
  - Propose the equivalent row for this setup, using `spw_definitions.npy` to find the same
    frequencies.
- **Applied flags took effect** (`flags_applied`). A channel flag with no scan, time or antenna
  limit must leave those channels absent in every matching field's spectrum. If they are still
  there, the flag did not apply (a malformed row, a field-name mismatch, or the pipeline skipping
  the template). Report this as a pipeline issue.

### 3.2 RFI

- **Residual spikes** (`residual_rfi`). These are narrow spikes still in the averaged spectra.
  - Rank them by `persistent` (in at least `spike_min_fields_frac` of target fields, or on a
    calibrator), then by `reference_max_occ` (how often reviewers flag that frequency), then by
    `n_fields`.
  - A persistent spike at a frequency in `rfi_frequencies.md`, or with a `known_source`, is RFI.
    Propose a channel-range row over all fields:

    `SPW = <spw>:<c0>~<c1>`, widened by one channel each side; no field / scan / time limit; description `RFI <source if known>`.
  - A spike in one or two target fields only: propose the row with those fields (and their scans,
    if `time` shows the event confined to a scan).
  - **HI window on targets.** `possible_line` spikes are left alone: M31/M33 HI and Galactic HI
    near 1420.4 MHz are real emission. Galactic HI on calibrators is handled by the pipeline's
    MW-HI flagging (`config_files`).
- **Where reviewers flag most.** The commonest bands are aircraft DME/ADS-B at 1025–1150 MHz
  (1030 and 1090 strongest), the radar near 1332 MHz, PCS at about 1917–1995 MHz, GPS L5/L2/L1,
  GOES near 1680 MHz, Inmarsat at 1525–1560 MHz and Iridium at 1616–1626 MHz.
  - Exact ranges, per-configuration occupancy and survey levels: `rfi_frequencies.md`.
  - The template already covers some of these. When a template row was left unticked for this
    track and the spike is there, propose ticking it rather than writing a new row.
- **Calibrators first.** RFI on the bandpass or flux calibrator corrupts every target through the
  bandpass. `bp_channel_spike` (a spike in the array-median bandpass) is the strongest single
  reason to RESTART with a flag.
- **Time-limited RFI.** Events in `time` (k-sigma bursts in channel-averaged amplitude). Propose a
  row with the field, scan and the event's start/end, widened by one integration each side.
  Reviewers' time flags are short: about 3 s median for RFI and 4 s for scan-start
  (`corpus_summary.md`, durations).

### 3.3 Antennas, baselines and calibration

- **Delays** (`delay_outlier`: `delay_abs_ns` or `delay_z`). A large or outlying delay on one
  antenna usually means a bad antenna or an RFI-hit delay calibrator. Propose flagging the antenna
  on the affected SPWs, or report it if every SPW is affected.
- **Bandpass**:
  - `bp_amp_outlier` (`bp_amp_dev_z`): an antenna's normalized bandpass departs from the array's;
  - `bp_phase_outlier` (`bp_phase_rms_z`): a noisy bandpass phase.

  Flag that antenna in that SPW. If it happens in most SPWs, flag the antenna, and consider refant
  avoid if it is the refant.
- **Gains** (`gain_max_step_outlier`, `gain_scatter_outlier`, from `gain_max_step_z` and
  `gain_scatter_z`):
  - phase jumps and noisy phases in `finalphasegaincal` / `phaseshortgaincal`;
  - amplitude excursions in `finalampgaincal`.

  `worst` gives the time and SPW of the largest step. A single step: propose flagging the antenna
  for that scan. Persistent scatter: flag the antenna.
- **Calibrator amplitude per antenna** (`calibrator_antenna_amp`, `antenna_amp_z`). An antenna low
  on a calibrator is usually a bad antenna for the whole track. Cross-check against the
  caltables.
- **Calibrator residuals** (`calibrator_residual_scatter`, `uvresid_scatter_frac`). High residual
  scatter means a poor model or bad baselines. `worst_baselines` names the candidates; propose
  baseline rows (`eaNN&eaMM`).
- **Visibility weights** (`weights`; ReductionPipeline's port of `find_weight_outliers.py`):
  - `weight_outlier_hub`: in that scan the antenna has outlier (infinite or >100σ) weights to at
    least 90% of the other antennas. Propose the `suggested_row` (scan + antenna + SPWs). These
    weights dominate imaging, so treat them as must-flag.
  - `weight_outliers_no_hub`: outliers spread over unrelated baselines. Report them with the
    antennas involved; don't flag automatically.
- **Antenna history.** `antenna_history.csv` lists antennas that reviewers flag often in a given
  year and configuration. A known-bad antenna is a strong prior, but each track still needs its
  own evidence.

## 4. Writing flag rows

- **Format.** Rows must pass `trackmanager/flagcmds.check_row` for this track:
  - exact field names or a wildcard (`M31*`);
  - scans `5`, `5,6`, `5~10`;
  - SPW `3`, `0,1,3`, `1~4`, `3:0~14`;
  - antennas `ea13` or `ea13&ea18`;
  - times `YYYY/MM/DD/HH:mm:ss`, no decimals;
  - correlation LL, RR or blank.
  - Single channels are written as a range (`7:363~363`).
- **Smallest selection that removes the problem.** Use field, scan and time when the evidence is
  local; don't flag whole SPWs for a few channels.
- **Description.** `<category>: <reason>`, using the categories in `corpus_summary.md` (rfi,
  bad_antenna, bad_baseline, gain_phase, …). The agent prefixes `[AGENT]`.
- **No duplicates.** Don't propose a row already in `manual_flagging.txt` or already in the sheet.
- **Cite evidence.** Each row carries the findings it rests on.

## 5. Verdict

| Condition | Verdict |
|---|---|
| No FAIL items; only WARN items that need no flag | COMPLETE |
| Proposed flags on calibrators (bandpass / flux / phase), a bad antenna, weight hubs, or persistent RFI not yet flagged | RESTART (with the rows) |
| Products missing, pipeline errors a rerun won't fix, online flags missing, a setup mismatch the template can't express | MANUAL REVIEW, or HELP REQUESTED when no one can fix it in the sheet |

Report a PASS / WARN / FAIL table, one row per check in §3, with UNAVAILABLE checks listed
separately. "Warn, don't block": a WARN alone is not a reason to RESTART.

## 6. Reporting

- Every number cites its metric (`evidence`) and links to the page that shows it:
  - the QAPlotter field page for spectra and time series;
  - the caltable page for delays, bandpass and gains;
  - the weblog stage page for notifications and scores.
- State the reference bundle id the review used.
- Say plainly what could not be checked.

## 7. Known limits of this guidance

- The products reviewed so far already had their manual flags applied, so the checks were tuned on
  *residual* issues. The blind benchmark (iteration 1 with template flags only) is still to come,
  and it will retune the thresholds.
- Reviewer agreement could not be measured from the corpus (no independent reviews).
- Occupancies mix eras. Use the `era_*` and `cfg_*` columns of `rfi_frequencies.md` when the RFI
  environment has changed (for example PCS, or new satellites).
