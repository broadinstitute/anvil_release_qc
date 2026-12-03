# Running the QC commands locally (CLI)

Release QC normally runs as Terra workflows (see the [README](../README.md#3-run-the-qc-workflows-in-terra)).
The same `ade-qc` / `tdr-qc` commands also run from your own machine, which is handy for one-off checks,
debugging, and verifying your access. Set up the environment as in the
[README](../README.md#local-setup) first.

## Settings

That setup is enough for **prod**: billing defaults to `--billing-project anvil-developer-work` and
`--billing-google-project-id terra-ec38e08d` (override either with the flag). For **dev**, pass both
flags (there are no dev defaults, so a dev run never borrows prod billing).

An **optional**, gitignored `config/config.yaml` (copy `config/config.example.yaml`) saves per-tier local
settings: a saved ADC file per tier (`adc_credentials_file`) and billing overrides. It is loaded
automatically when present, or with `--config <path>`. The WDLs never use it. Precedence: flag > local
config > built-in default. Credential details: [operator_onboarding.md](operator_onboarding.md).

Open-access datasets need nothing more. Controlled-access is enabled with the default-off
`--allow-controlled-access` opt-in: `ade-qc` also needs your Azul token (run `anvil-release-qc
azul-login --tier <tier>` first), while `tdr-qc` needs none. Either way, your own Terra account must
already have access to the controlled data.

## Commands

**Release QC through the ADE/Azul export** (exports the snapshot to a new workspace and verifies it):

```bash
anvil-release-qc ade-qc --snapshot-id <tdr-snapshot-id> --tier prod --catalog anvil16
```

**The same QC through a direct TDR export** (no ADE/Azul; for very large datasets that fail the ADE
export):

```bash
anvil-release-qc tdr-qc --snapshot-id <tdr-snapshot-id> --tier prod
```

Useful flags on both:
- `--dry-run`: validate the export side only (no workspace created, no import run).
- `--allow-controlled-access`: permit a non-`NRES` snapshot (see above).
- `--keep-workspace`: keep the created workspace even when the QC passes (by default it is deleted on a
  pass and kept on a failure, for investigation).

**Verify your access first.** `--verify-auth` is a fast, side-effect-free preflight (Terra identity,
Azul token for `ade-qc`, snapshot access, consent gate, BigQuery access); it exits before any export or
signed URL. Handy when switching accounts or tiers:

```bash
anvil-release-qc tdr-qc --snapshot-id <tdr-snapshot-id> --tier prod --verify-auth   # also on ade-qc
#   prints "✓ AUTH VERIFIED — … operating as <you>; snapshot <name> readable and <open|controlled> …"
```

## Exit codes

| Code | Meaning |
|---|---|
| `0` | QC PASS |
| `1` | QC failure: the workspace does not match the snapshot |
| `2` | not run: safety abort (a controlled snapshot without the opt-in, an Azul reindex in progress, a controlled-access snapshot whose token is missing, unreadable, or has < 10 min left) or a preflight/config failure; usually retryable once the cause is fixed |
| `3` | did not finish: the export or import failed or timed out, or a service call errored; no QC verdict. The report's `Overall QC — DID NOT FINISH` line gives the error, and the detailed log the traceback |

How to read the report: [overview.md](overview.md#reading-the-report). Errors and their fixes:
[operator_onboarding.md](operator_onboarding.md#troubleshooting--what-the-friendly-errors-mean).
