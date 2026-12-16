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
| `target_velocity_ranges.ecsv` | `spectra` | each target's velocity range, for line-aware spike checks |
| `final_caltable_txt/` | `delays`, `bandpass`, `gains` | per-antenna calibration solutions |
| `scan_plots_txt/*_amp_chan.txt` | `spectra` | time- and baseline-averaged spectra per field: RFI, missing channels |
| `scan_plots_txt/*_amp_time.txt` | `time` | channel-averaged amplitude vs time per field: bursts, bad times |
| `scan_plots_txt/*_amp_ant1.txt` | `antennas` | calibrator amplitude per antenna |
| `scan_plots_txt/*_ampresid_uvwave.txt` | `uvresid` | calibrator residuals vs uv distance |
| `weight_outliers.json` | `weights` | visibility-weight outliers after statwt (infinite or >100σ) and their hub antennas |
| `casa-*.log` | `casa_logs` | SEVERE messages and known failure signatures |

**Product formats.** AutoDataIngest-era tars hold field-averaged `.txt` exports. CanfarTrackManager
iterations (`calibrated/products/<EB>/iter_<n>/`) hold per-scan and per-antenna `.ecsv` files and
keep the applied flags in `inputs/manual_flagging.txt`. The metrics read both alike. Thresholds
were tuned on the `.txt` era, so on ECSV products treat borderline findings as WARN until the
pilot set (README, step 2) retunes them.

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
- **Low stage scores.** Any stage QA score below 0.9 (`low_stage_score`). Pipeline 2025.1
  reports several sub-scores per stage (`aqua.metrics`: stage, task, metric name, score,
  message); read the message, not only the number.
  - `hifv_flagdata` is usually about 0.7 for L band: its score reflects the deterministic flagged
    fraction. In 2025.1 it adds per-SPW clipping scores of 0.3 for line SPWs; these are expected.
    `aqua.flagdata_fractions` splits the flagged fraction by agent (clip, edgespw, quack, …).
  - `score_flagged_vla_baddef` (`hifv_testBPdcals`) at 0 means most antennas lost some SPWs to
    bad delays or bandpass. Find which antennas and SPWs in the weblog stage page; when one
    antenna dominates, propose flagging it, and check that it is not the refant.
  - `score_longsolint` 0.3 (`hifv_solint`) is common at L band and needs no action alone.
  - **Stage 16, `hifv_statwt`.** `%StatwtMean`, `%StatwtVariance` and `%StatwtFlagging` near 1 are
    normal; `%StatwtPlotWeight` 0.9 ("high weights") is common. `aqua.statwt_flagged_fraction`
    gives the fraction flagged per target after reweighting. Compare it between the targets of a
    track: one target well above the others points to RFI or a bad scan on that target. Check
    `weights` for hubs.
  - **Refant dropped.** When the weblog says the pipeline replaced the refant, or a refant
    antenna is fully flagged in some SPWs, propose refant avoid for it, with the stage as evidence.
  - Compare `target_flagged_pct` with `track_metrics_summary.csv`. A track far above its siblings
    in the same configuration loses sensitivity and needs a look.
- **Template rows fit the setup** (`setup_fit`).
  - A template row naming an SPW the setup lacks, or channels past an SPW's end, was written for
    another correlator setup.
  - **The template was written for one setup:** the 20A-346 main setup (`8084ef4286e4` in
    `template_audit.csv`). Rows are judged by frequency, never by SPW number alone.
  - **20A-346 second setup** (`0ac021c469ce`, 2022 D configuration). Each SPW number names the
    next window up:
    - `16:0~12` lands at 1051–1065 MHz instead of the 987–1000 MHz band edge;
    - `19`, `20`, `24` and `25` each land one 64 MHz window higher;
    - `8:40~63` lands on a narrow line window near 1652 MHz instead of 1680–1704 MHz;
    - `31:12~26`, `31:51~63` and the OH1612 row `7:400~511` don't fit at all.

    Reviewers left almost all of these unticked. On this setup, don't propose ticking a template
    row. Propose the row that covers the intended frequencies instead (for example `7:40~63` for
    1680–1704 MHz).
  - **Other projects** (14A-235, 14B-088, 17B-162, 22B-225, 23A-148, 23B-317, 24B-224, …). The
    20A-346 template was copied into their sheets, and its rows mostly don't fit. In 22B-225,
    23A-148, 23B-317 and 24B-224, `0:27~33` and `0:38~44` fall at 1374–1417 MHz, inside the HI
    windows. **Never tick these.** Translate the intended frequency into this setup's SPWs, or
    propose nothing.
  - To translate a row, use `spw_definitions.npy` (or the setup's table in `spw_setups.json`) to
    find the channels at the same frequencies. `corpus_summary.md` lists the projects with more
    than one setup.
- **Missing SPWs** (`coverage`):
  - `spw_absent`: an SPW in `spw_definitions.npy` with no spectrum in any field. Usually the SPW
    is flagged in full (an RFI window such as GOES or the radar, or a template row). Confirm it in
    `manual_flagging.txt` and the weblog flag summary; if nothing flagged it, report it as a
    pipeline or export problem.
  - **A lost line SPW** (HI or OH; `label`) that no manual row explains is a FAIL, even when the
    pipeline flagged it itself. Name the stage that flagged it (the per-SPW flag tables of the
    weblog's RFI-flagging and apply-calibration stages) and say whether sibling tracks keep that
    SPW. Put it at the top of the report, apart from the proposed rows. Verdict: §5.
  - A continuum SPW that sibling tracks of the same setup and configuration also lose is a WARN.
  - `spw_low_coverage`: fewer than `spw_min_chan_frac` of its channels left. Report it with the
    cause when found.
- **Per-target SPW setups.** VVINGS targets in one track can use different SPW sets (for example
  one target in SPWs 0–3, two others in 12–15). Check every target field, and count a spike's
  fields only among the targets that observed that SPW.
- **Applied flags took effect** (`flags_applied`). A channel flag with no scan, time or antenna
  limit must leave those channels absent in every matching field's spectrum. If they are still
  there, the flag did not apply (a malformed row, a field-name mismatch, or the pipeline skipping
  the template). Report this as a pipeline issue.

### 3.2 RFI

- **Residual RFI regions** (`residual_rfi`). Reviewers flag the extent of an RFI feature, not its
  individual spikes. A region joins, within an SPW:
  - spikes still in the averaged spectra;
  - deviations of either sign at the edges of channels the pipeline already flagged (a dip next
    to a flagged gap is leftover RFI too);
  - the pipeline's partial flags themselves (`has_gap`): gaps separated by short islands of data.

  Propose the region's channel range ±1 channel; flagging channels that are already flagged costs
  nothing. A gap that the pipeline flagged cleanly, with nothing left at its edges, is not a
  region.
  - Rank them by `confidence`, then `persistent`, then `reference_max_occ` (how often reviewers
    flag that frequency), then `n_fields`.
  - **Confidence** (`residual_check`; benchmark of 176 first iterations against the rows reviewers
    applied, 2026-12-15). Strength and spread decide what reviewers flag; a line SPW does not.

    | Confidence | Rule | Per track | Flagged by reviewers |
    |---|---|---|---|
    | high | persistent, max z ≥ `rfi_high_z` (30), in ≥ half the targets or on a calibrator; or on the channels of a `bp_channel_spike` with z ≥ `bp_spike_z` (15) | 1.6 | 30% |
    | medium | persistent, max z ≥ `rfi_medium_z` (15) | 2.8 | 9% |
    | low | the `rfi_low_rows` (1) strongest of the rest | 1 | 6–8% |
    | none: report only | the rest | 18 | 1% |

    Propose high and medium regions; the one low region is for the reviewer to judge. Most other
    reviewer RFI rows flag a whole SPW in one field and scan: RFI confined in time, which the
    time-averaged spectra don't localize.
  - **SPW mostly lost** (`spw_rfi_dominated`): when the median target has lost ≥ `spw_lost_frac`
    (40%) of the SPW to pipeline flags and RFI regions, propose the whole SPW at medium
    confidence. Its rows match reviewers' rows better than medium RFI regions (mean 0.11 against
    0.04), though reviewers often flag only the regions. Propose the region rows too, and mark
    the whole-SPW row as the **alternative** to them: the reviewer ticks one or the other.
    - `persistent`: seen on a calibrator, or in at least `spike_min_fields` (2) of the target
      fields that observed that SPW *and* at least `spike_min_fields_frac` of them. With one to
      three targets, a spike in a single target is not persistent: check `time` for a burst.
  - **Look at the unranked regions next to flagged channels.** A persistent region with `has_gap`
    that is seen on a calibrator but has no `confidence` is leftover the thresholds pass over.
    Check its spectra and propose it at low confidence only when the feature is plain there. The
    check alone does not justify a row: reviewers flagged none of 11 such regions (z ≥ 8) by
    channel range in the benchmark.
  - A persistent spike at a frequency in `rfi_frequencies.md`, or with a `known_source`, is RFI.
    Propose a channel-range row over all fields:

    `SPW = <spw>:<c0>~<c1>`, widened by one channel each side; no field / scan / time limit; description `RFI <source if known>`.
  - A spike in one or two target fields only: propose the row with those fields (and their scans,
    if `time` shows the event confined to a scan).
  - **Lines, not RFI** (`possible_line`). A target spike within ±50 km/s of the target's velocity
    range (`target_velocity_ranges.ecsv`) around HI, OH1612, OH1665, OH1667 or OH1720 is a
    possible line, in whichever SPW it falls (HI in a continuum SPW, OH in an OH window). Never
    flag it; report it for a human. A possible line also seen on a calibrator is RFI and stays a
    spike (`also_on_calibrator`). Galactic HI on calibrators is handled by the pipeline's MW-HI
    flagging (`config_files`).
- **Where reviewers flag most.** Values below are the fraction of tracks that observed the band
  and flagged it (`occ_chan_peak`, bundle `2026-12-15-2`). Current values, and the split by
  configuration and era, are in `rfi_frequencies.md`.
  - Flagged in about a quarter to a third of tracks, and steady in the 2026 RFI survey: aircraft
    DME/ADS-B at 1082–1151 MHz (1090 strongest); SSR at 1023–1047 MHz (1030); the radar at
    1324–1344 MHz; GOES at 1670–1704 MHz.
  - PCS at 1917–1953 MHz is flagged in about a quarter of tracks, but the survey sees it in only
    26% of scans. Expect it on some tracks, not all.
  - GPS L5 / DME at 1164–1180 MHz is flagged in about a quarter of tracks, most in A configuration
    (40%), though the survey sees it only weakly.
  - Flagged in 5–17% of tracks:
    - PCS at 1957–1979 MHz;
    - DME at 988–1003 MHz;
    - GLONASS L2 / radar at 1243–1297 MHz;
    - Inmarsat at 1522–1564 MHz;
    - Iridium at 1614–1625 MHz;
    - GPS L1 at 1574–1577 MHz and GPS L2 near 1227 MHz;
    - Galileo E5b near 1205 MHz.
  - **By configuration:** most bands are flagged most in B and C configurations. GPS L5 and
    Galileo E5b (1164–1215 MHz) are flagged most in A configuration.
- **Flagged bands with no survey counterpart.** Don't call these RFI from the frequency alone.
  - **1999.5–2011.5 MHz** is the top edge of the band: almost never on calibrators, nothing in the
    survey. It is baseband edge noise, so use category `band_edge`, not `rfi`.
  - **1795–1834 MHz and 1627–1646 MHz** show weak or no survey signal. They may be RFI that has
    gone since older tracks, or instrumental. Flag them only on this track's own evidence.
  - **1423.3–1423.5 MHz** sits at the blue edge of the M31 HI range (about −610 km/s). On targets,
    check the target's HI velocity range before treating a feature here as RFI.
- **Template rows: which to tick** (20A-346 main setup only; `frac_applied` in
  `template_audit.csv`, bundle `2026-12-15-2`).

  | Row | How often reviewers kept it | What to do |
  |---|---|---|
  | `7:400~511` (OH1612, 1615 MHz, speclines); `31` (1948–2012 MHz, continuum); `18:55~63` (1171–1180 MHz, continuum) | 85–93% | Expect them ticked. If unticked and the spike is there, propose ticking. |
  | `24`, `25` (1500–1628 MHz); `19`, `20` (1180–1308 MHz); `16:0~12` (988–1001 MHz band edge); `0:27~33`, `0:38~44` (1027–1045 MHz) in continuum | 53–69% | Propose ticking when the spectrum shows RFI there in this track. |
  | `0:27~33`, `0:38~44` in speclines | 28–31% | Only with clear evidence. |
  | `8:40~63` (1680–1704 MHz) | 11% in speclines, 35% in continuum | Only with clear evidence. |
  | `31:12~26`, `31:51~63` | 23–24% | Only with clear evidence. |

  Proposing to tick an existing template row is better than writing a new row for the same
  channels.
- **Calibrators first.** RFI on the bandpass or flux calibrator corrupts every target through the
  bandpass. A strong `bp_channel_spike` (a spike in the array-median bandpass, z ≥ `bp_spike_z`)
  is RFI on the bandpass calibrator that the pipeline left. It raises the RFI region on its
  channels to high confidence but is not a row by itself. Weak spikes are reported only. Most are
  one recurring channel: SPW 16, channel 58 (1046 MHz) in 20A-346 A-configuration continuum
  tracks, z about 10, which reviewers never flagged.
- **Scans that vary** (`scan_variability`; `scan_var_ratio`, `scan_var_max_base`). A scan whose
  channel-averaged amplitude scatters far more than the field's quiet scans (both correlations).
  Judged only on fields bright enough that the amplitude is not noise. Report it; propose field +
  scans + SPWs only when the amp vs time plot confirms it (reviewers write these as "large amp
  variations", but across the corpus the check's scans rarely match theirs).
  - **Virgo targets near M87** (within a few degrees; NGC4540, NGC4579): large, smooth SPW 0
    variations can be M87 in the far sidelobes of the primary beam, not RFI or calibration. Say
    so in the report and in the row's description. Whether to flag them or deal with them at
    imaging is not decided.
- **Time-limited RFI** (`time_burst`: single-integration jumps of at least `time_event_min_z` in
  at least `time_burst_min_spws` SPWs). Many are scan starts. **Report them; don't propose rows.**
  Give the field, scan, start and end, and the size of the jump against the scan's median, after
  checking the field's amp vs time plot. A reviewer can turn one into a row: widen it by one
  integration each side. (Reviewers do write short time flags, about 3 s median for RFI and 4 s
  for scan-start, `corpus_summary.md`, but in the first dry run none of 10 proposed time rows
  matched one. Revisit when more tracks have been compared.)

### 3.3 Antennas, baselines and calibration

- **Delays** (`delay_outlier`: `delay_abs_ns` or `delay_z`). A large or outlying delay on one
  antenna usually means a bad antenna or an RFI-hit delay calibrator. Propose flagging the antenna
  on the affected SPWs, or report it if every SPW is affected.
- **Bandpass**:
  - `bp_amp_outlier` (`bp_amp_dev_z`): an antenna's normalized bandpass departs from the array's.
    Report it; it raises the confidence of other findings on that antenna but is not a row by
    itself (reviewers almost never flag these).
  - `bp_phase_outlier` (`bp_phase_rms_z`): a noisy bandpass phase.

  Flag that antenna in that SPW. If it happens in most SPWs, flag the antenna, and consider refant
  avoid if it is the refant.
- **Gains** (`gain_max_step_outlier`, `gain_scatter_outlier`, from `gain_max_step_z` and
  `gain_scatter_z`):
  - phase jumps and noisy phases in `finalphasegaincal` / `phaseshortgaincal`;
  - amplitude excursions in `finalampgaincal`.

  `bad_solutions` gives the scans and SPWs of the antenna's off solutions. Propose the antenna over
  that scan range (gain solutions are on calibrator scans; the range covers the targets between)
  and those SPWs. Flag the whole track only when the off solutions span it. When only one
  correlation is off, set it in the row.
- **Calibrator amplitude per antenna** (`calibrator_antenna_amp`: beyond `antenna_amp_z` *and* at
  least `antenna_amp_min_dev`, 10%, from the array). An antenna low on a calibrator is usually a
  bad antenna for the whole track. Cross-check against the
  caltables.
- **Bad baselines** (`baselines`; `baseline_z`, `baseline_min_dev`, `baseline_min_fields`). A bad
  baseline sits below the cloud in the calibrator's amp vs uvdist and amp vs antenna plots, and in
  the residuals; it is often in one correlation only, and often one SPW. The check compares each
  baseline's median over scans with the SPW's other baselines, per correlation.
  - `baseline_outlier`: low amplitude on at least two calibrators. Propose `eaA&eaB` with its SPWs,
    and the correlation when only one is affected.
  - `baseline_outlier_one_field`: low on one calibrator only. Look at the plots before proposing.
  - `baseline_high_amp`: high amplitude, usually RFI on a short baseline. Report it; flag it as
    RFI only when the spectra show it.
- **Calibrator residuals** (`calibrator_residual_scatter`, `uvresid_scatter_frac`). High residual
  scatter means a poor model or bad baselines. `worst_baselines` lists the largest residuals;
  propose a baseline row only when `baselines` also singles it out.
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
  local; don't flag whole SPWs for a few channels. The one exception is a mostly lost SPW
  (§3.2, `spw_rfi_dominated`), proposed as an alternative to its region rows.
- **Description.** `<category>: <reason> (confidence: high|medium|low)`, using the categories in
  `corpus_summary.md` (rfi, bad_antenna, bad_baseline, gain_phase, …). The agent prefixes
  `[AGENT]`. Use the finding's `confidence`:
  - high: `baseline_outlier`; RFI regions as in §3.2; an antenna whose gain phase steps at least
    `gain_phase_step_deg` (90°) with off solutions on two or more scans. Reviewers flagged 91%
    of such antennas in the benchmark (amplitude collapses have too few cases for a rule);
  - medium: an antenna named by two check families (bandpass, delay, gain, calibrator amplitude);
  - medium: `spw_rfi_dominated`;
  - low: an antenna named by one family.

  `bp_amp_outlier`, `bp_channel_spike`, `scan_variability` and `time_burst` are reported, not
  proposed: their rows rarely matched reviewers'. `scan_variability` alone is proposed when the
  plot confirms it (§3.2). A few low rows are fine. The reviewer decides whether to keep them.
- **No duplicates.** Don't propose a row already in `manual_flagging.txt` or already in the sheet.
- **Cite evidence.** Each row carries the findings it rests on.

## 5. Verdict

| Condition | Verdict |
|---|---|
| No FAIL items; only WARN items that need no flag | COMPLETE |
| Proposed flags on calibrators (bandpass / flux / phase), a bad antenna, weight hubs, or persistent RFI not yet flagged | RESTART (with the rows) |
| A line SPW lost (§3.1) and no row to apply | MANUAL REVIEW |
| Products missing, pipeline errors a rerun won't fix, online flags missing, a setup mismatch the template can't express | MANUAL REVIEW, or HELP REQUESTED when no one can fix it in the sheet |

When rows call for a RESTART and a line SPW is also lost, the verdict stays RESTART; state the
lost SPW first, since the rows may not recover it.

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
