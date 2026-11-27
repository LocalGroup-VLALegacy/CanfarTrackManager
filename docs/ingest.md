# NRAO ingest: request, paste the link, download (M6)

For projects with `inputs.source: nrao_link`. NRAO has no scripted download path for this use, so
one step is done by hand: you request the data in a browser. Everything after the emailed link
is automatic.

## The flow

1. **The archive sync finds the EB.** Preflight passes it, and it waits at `AWAITING_DATA`
   (`request_state: needs_request`). The dashboard's **Needs you** lists it as `request_data`,
   with the EB's archive page (`archive_url`).
2. **Request the raw SDM at NRAO.** Open the archive page and request the **SDM-BDF** (raw) data,
   not calibrated measurement sets. A `LOCKED` (proprietary) EB needs a login with data rights.
3. **Send `requested`** for the track (dashboard action, or
   `python -m trackmanager.decide --root <root> --eb <EB> --action requested`). This records the
   time and starts the stale-request clock. No stage change.
4. **NRAO emails a download link** once the data is staged. Paste it, either:
   - in the dashboard: select the track, then **Download link** → **Send link** (the field hides
     what you type); or
   - from a terminal: `python -m trackmanager.link --root <root> --eb <EB>` (a hidden prompt, or
     one line on stdin).
5. **The controller takes the link on its next cycle.** The track goes to `STAGING`, and a
   `fetch_raw` session (kind `stage`, one of `max_workers.stage`, admitted by the disk gate with
   the archive's size estimate) runs:

   ```
   wget -r -np -nH --cut-dirs=<depth of the link> --reject "index.html*" -e robots=off --continue <link>
   ```

   into `tracks/<EB>/raw/.partial/dl/`. The Tracks table and the track detail show
   "downloading x / y GB" (updated every `inputs.fetch.progress_s`).
6. **Verification.** These are the same checks as a local stage (`stage_worker.verify`):
   - `ASDM.xml` and `Main.xml` are present;
   - the BDF count equals the `Main.xml` rows;
   - the SDM name equals the archive's;
   - the size is within `pipeline.stage_worker.size_tolerance` of the TAP estimate (the ratio is
     recorded as `size_ratio`);
   - the `Scan.xml` intents match how the cfgs classify each field.

   Then the SDM is renamed to `raw/<SDM>`, `.partial` is removed, and the track goes on to
   `CALIBRATING`. The link file is deleted once the SDM is verified.

## When things go wrong

| What happened | What you see | What to do |
|---|---|---|
| The download session was killed (`canfar delete`, node loss) or the network dropped | An event "download attempt k … automatic retry", then "submitting download attempt k+1, resuming from x GB" | Nothing. Finished files are kept and skipped; a partial file continues where it stopped. While each attempt adds bytes, this repeats up to `inputs.fetch.max_attempts` times per link |
| Attempts add no bytes (server unreachable) | After `controller.auto_retry` such attempts: `AWAITING_DECISION`, "operator decision needed" | Check the job's logs (Jobs tab, `stage-a<k>`). Then `retry`, or paste a new link |
| The link expired or is wrong (HTTP 401/403/404/410) | `AWAITING_DECISION`, "link refused (HTTP 404 not found): … request the data again" | Request the data again at NRAO and paste the new link. The track is retried with it, keeping what was already downloaded |
| No link has arrived after `dashboard.stale_request_h` (default 48 h) | A `stale_request` alarm and needs-you item | Check NRAO's email. If you re-requested, send `requested` again to restart the clock |
| Verification failed (wrong SDM, BDF count, size) | `AWAITING_DECISION` with the manifest's problems | Look at `tracks/<EB>/stage/manifest.json`. `retry` checks the downloaded SDM again (wget skips complete files); `skip` drops the track |
| You don't want the EB | | `skip` at `AWAITING_DATA` (or after a failed download) |

A `reopen` of a DONE `nrao_link` track goes back to `AWAITING_DATA`. Raw data is deleted at DONE,
so request the data again and paste the new link. The old manifest is kept aside
(`manifest.superseded-*.json`) and the old link is dropped.

## Keeping the link secret

Anyone holding the link can download the data while NRAO keeps it staged, so it is handled like a
password:

- `inbox/links/` is written at mode 640. With group ACLs (`python -m trackmanager.access`), only
  the operators' group can write there, and viewers have no entry under `inbox/`.
- The controller moves the link to `secrets/links/<EB>.json` (mode 600, folder 700). Group ACL
  entries are stripped from `secrets/`.
- The download session reads it from that path (`LINK_FILE`). The URL is never in the session's
  env, attempt files, state, events, the job log, `status.html` or the inbox archive; those carry
  only its host and a 12-character hash. `wget`'s output is redacted before it reaches the log.
- A pasted link must be `https` on a host in `inputs.fetch.link_hosts` (default `nrao.edu`), with
  no spaces, quotes or credentials.

## Settings (`project.yaml`)

```yaml
inputs:
  source: nrao_link
  fetch:
    link_hosts: [nrao.edu]   # a pasted link's host must end with one of these
    limit_rate: null         # wget --limit-rate, e.g. 20m
    max_attempts: 20         # resumed attempts per link while each one adds bytes
    progress_s: 60           # how often the download session records its bytes
dashboard:
  stale_request_h: 48        # alarm when a requested SDM has no link after this
```

The download runs on `pipeline.stage_worker.image` (default the controller image,
`skaha/base-notebook`, which has `wget` 1.21.2).
