<p align="center">
  <img src="docs/assets/confluency-logo.svg" alt="Confluency logo showing three streams converging into one arrow">
</p>

<h1 align="center">Candidate data transformer</h1>

<p align="center">
  Confluency combines recruiter CSV exports, applicant tracking system (ATS) JSON, and public GitHub profiles into candidate records. It normalizes fields, groups matching records, tracks field origins, and scores data confidence. A YAML configuration can reshape the JSON for another system.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> · <a href="#architecture">Architecture</a> · <a href="#projection-engine">Projection</a> · <a href="#outputs">Outputs</a> · <a href="#tests">Tests</a>
</p>

## Quick start

```bash
git clone https://github.com/akshayks13/Confluency.git
cd Confluency

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

python -m transformer \
  --csv sample_inputs/recruiter_export.csv \
  --ats sample_inputs/ats_candidates.json
```

On Windows PowerShell, activate the environment with `.venv\Scripts\Activate.ps1`.

### Inputs and options

Pass at least one source. Use `--github` with one or more public profile URLs, and set `GITHUB_TOKEN` in the environment to authenticate those API calls.

| Input | CLI flag | Adapter | Base confidence |
| --- | --- | --- | ---: |
| Recruiter CSV | `--csv FILE` | [CSVAdapter](transformer/adapters/csv_adapter.py) | 0.85 |
| ATS export | `--ats FILE` | [ATSJsonAdapter](transformer/adapters/ats_json_adapter.py) | 0.88 |
| GitHub public profile | `--github URL [URL ...]` | [GitHubAdapter](transformer/adapters/github_adapter.py) | 0.75 |

```bash
# Write an ATS-shaped export and print a summary to stderr
python -m transformer \
  --csv sample_inputs/recruiter_export.csv \
  --ats sample_inputs/ats_candidates.json \
  --config configs/ats_integration.yaml \
  --output results.json \
  --summary

# List all flags
python -m transformer --help
```

Without `--output`, JSON goes to stdout. Output and log paths must be separate from the inputs and each other. `--no-provenance` and `--no-confidence` disable automatic metadata. A custom config can still select those fields explicitly.

## Architecture

<p align="center">
  <img src="docs/assets/architecture.svg" alt="Recruiter CSV, ATS JSON, and GitHub feed adapters that produce raw extractions. The pipeline groups, merges, and scores them, then returns default or custom JSON with a run report.">
</p>

Adapters produce `RawExtraction` records. The pipeline builds a `CanonicalCandidate` per group, then projects it into the selected output format. New sources implement the [SourceAdapter](transformer/adapters/base.py) interface and can be passed to [Pipeline](transformer/pipeline.py) directly.

### Pipeline flow

<p align="center">
  <img src="docs/assets/pipeline-flow.svg" alt="Six stages in sequence: adapt, resolve identity, merge, score, project, and validate, followed by JSON output.">
</p>

Schema errors and semantic warnings are recorded in the run’s validation summary. Candidates that fail during processing are counted separately. The CLI exits with status 1 if a source fails, a candidate fails, or validation finds a schema error. The output includes records that could be processed and the run’s error details.

### Identity resolution

<p align="center">
  <img src="docs/assets/identity-resolution.svg" alt="Records link through a shared contact email or an unambiguous name-and-phone match. Records with insufficient contact information stay separate.">
</p>

The resolver compares normalized emails and strips Gmail `+` tags when matching. For GitHub, only the account’s public profile email can link it to another record. Addresses mentioned in a bio are extracted as data. An email-free record can join a group through its normalized name and phone when that match is unambiguous. Records with only a name stay separate. Candidate IDs are derived from the alphabetically first matching email in the final group, with a UUID v5 fallback for groups without an eligible email. An ID can change when additional source data changes the group’s identifying details.

### Normalization examples

<p align="center">
  <img src="docs/assets/normalization.svg" alt="Seven before-and-after examples covering names, emails, phones, dates, locations, skills, and URLs.">
</p>

Normalizers run on identity fields during grouping and on other raw values during merge. Skills are matched against the [skills taxonomy](resources/skills_taxonomy.json). Unknown skills are kept with lower confidence.

### Merge and conflict resolution

<p align="center">
  <img src="docs/assets/merge-conflicts.svg" alt="A candidate group splits into scalar and multi-value merge rules. The results come together in a canonical record.">
</p>

- **Scalar fields** such as name, headline, location, and stated years of experience use the highest field confidence. The adapter’s base confidence contributes to that score. Provenance flags values that differ from the selected value.
- **Emails and phones** are deduplicated by normalized value, with provenance retained from each source. **Skills** combine aliases and sources and keep the highest score. GitHub language signals receive a `0.85` multiplier.
- **Experience** entries are deduplicated by company, title, and start date.

### Confidence scoring

The overall score is a weighted average of field scores for email, name, phones, skills, experience, location, and headline. Matching values and skills gain a confidence bonus when independent sources agree. Missing fields contribute zero. If either email or name is missing, the overall score is capped at `0.50`.

### Projection engine

<p align="center">
  <img src="docs/assets/projection-engine.svg" alt="The canonical record and YAML config feed the custom projection. Each rule resolves a source path, filters and transforms the value, applies the missing-value policy, and writes the target. Optional metadata can be added to the JSON.">
</p>

The default view serializes the canonical fields. A custom view can select and rename fields, filter arrays, apply transforms, and choose how to handle missing values. The following rules come from the [ATS integration config](configs/ats_integration.yaml).

```yaml
provenance: false
confidence: true
missing_value_policy: "omit"

fields:
  - source: "full_name"
    target: "candidate_name"
    required: true
  - source: "emails[0]"
    target: "primary_email"
    required: true
  - source: "skills"
    target: "technical_skills"
    filter: "confidence > 0.65"
    transform: "pluck:name"
```

Missing-value policies are `null`, `omit`, and `error`. Required fields raise a projection error if missing. The ATS view exports the most recent current role and uses explicitly provided years of experience for its seniority band. See the [transform implementations](transformer/projection/transformers.py) for available operations.

## Outputs

| Example | Contents |
| --- | --- |
| [Default JSON](outputs/default_output.json) | Canonical fields, provenance, and confidence scores |
| [ATS JSON](outputs/custom_ats_output.json) | Renamed and filtered fields for the sample ATS integration |

Both examples use the bundled [recruiter CSV](sample_inputs/recruiter_export.csv) and [ATS export](sample_inputs/ats_candidates.json). The JSON wrapper includes run metadata, candidate counts, `candidates`, `source_errors`, and `validation_summary`. The ATS configuration retains `candidate_id` and selects fields for the integration.

```bash
python -m transformer \
  --csv sample_inputs/recruiter_export.csv \
  --ats sample_inputs/ats_candidates.json \
  --output outputs/default_output.json

python -m transformer \
  --csv sample_inputs/recruiter_export.csv \
  --ats sample_inputs/ats_candidates.json \
  --config configs/ats_integration.yaml \
  --output outputs/custom_ats_output.json
```

## Tests

```bash
python -m pytest -m "not live"
```

The offline suite covers normalization, merging, pipeline integration, and the GitHub adapter with mocked HTTP. Run the live GitHub tests with `python -m pytest -m live` after setting `GITHUB_TOKEN`.

## Author

**Akshay KS** · `akshayks1005@gmail.com`
