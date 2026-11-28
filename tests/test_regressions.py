"""Regression coverage for candidate linking, exports, and failure reporting."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from transformer.adapters.ats_json_adapter import ATSJsonAdapter
from transformer.adapters.csv_adapter import CSVAdapter
from transformer.confidence import score_candidate
from transformer.merge.conflict import merge_extractions
from transformer.merge.identity import resolve_identity
from transformer.models.canonical import (
    CanonicalCandidate, ConfigValidationError, ExperienceEntry, ProjectionValidationError, Skill,
)
from transformer.pipeline import Pipeline
from transformer.projection.config import FieldSpec, ProjectionConfig, load_projection_config
from transformer.projection.engine import ProjectionEngine
from transformer.projection.transformers import apply_transform
from transformer.validation import schema_validator

from tests.test_merge import make_extraction

ROOT = Path(__file__).resolve().parents[1]
PHONE = "+14155550101"


def test_identity_links_secondary_emails_and_email_free_records():
    records = [
        make_extraction("ats:one", "ats_json", emails=["ada@example.com", "shared@example.com"]),
        make_extraction("csv:two", "csv", "Ada Example", ["shared@example.com"], [PHONE]),
        make_extraction("csv:three", "csv", "Ada Example", phones=[PHONE]),
    ]
    groups = resolve_identity(records)
    assert list(groups.values()) == [records]
    assert set(resolve_identity(list(reversed(records)))) == set(groups)


def test_name_only_and_ambiguous_phone_records_stay_separate():
    records = [
        make_extraction("ats:one", "ats_json", "Ada Example", ["one@example.com"], [PHONE]),
        make_extraction("csv:two", "csv", "Ada Example", ["two@example.com"], [PHONE]),
        make_extraction("csv:three", "csv", "Ada Example", phones=[PHONE]),
        make_extraction("csv:four", "csv", "Ada Example"),
        make_extraction("csv:five", "csv", "Ada Example"),
    ]
    assert len(resolve_identity(records)) == len(records)


def test_weak_ids_are_stable_for_unchanged_source_rows(tmp_path):
    path = tmp_path / "source.csv"
    path.write_text("name\nAda Example\nAda Example\n")
    adapter = CSVAdapter(str(path))
    original = [c["candidate_id"] for c in Pipeline([adapter]).run().candidates]
    rerun = [c["candidate_id"] for c in Pipeline([adapter]).run().candidates]
    assert len(set(original)) == 2
    assert original == rerun


def test_agreement_retains_all_sources_with_declared_confidence():
    a = make_extraction("csv:a", "csv", "Ada Example", ["a@example.com"], skills_raw=["Python"])
    b = make_extraction("custom:b", "custom", "ADA EXAMPLE", ["a@example.com"], base_confidence=0.95)
    candidate = merge_extractions("ada", [a, b])
    assert candidate.emails == ["a@example.com"]
    assert {p.source: p.confidence for p in candidate.provenance_for_field("emails")} == {
        "csv:a": 0.85,
        "custom:b": 0.95,
    }
    assert not candidate.conflicts()


def test_only_corroborated_skill_gets_confidence_bonus():
    candidate = CanonicalCandidate(skills=[Skill("Python", confidence=0.8, sources=["csv:a"])])
    before = score_candidate(candidate)
    candidate.skills[0].sources.append("ats:b")
    assert score_candidate(candidate) == pytest.approx(before * 1.05)


@pytest.mark.parametrize(("predicate", "expected"), [
    ("confidence >= 0.7", ["Python", "SQL"]),
    ("confidence <= 0.7", ["SQL"]),
    ("confidence == 0.7", ["SQL"]),
    ("confidence != 0.7", ["Python"]),
])
def test_projection_comparators(predicate, expected):
    candidate = CanonicalCandidate(skills=[Skill("Python", confidence=.9), Skill("SQL", confidence=.7)])
    engine = ProjectionEngine(
        ProjectionConfig(fields=[FieldSpec("skills", "selected", filter=predicate, transform="pluck:name")])
    )
    assert engine.project(candidate)["selected"] == expected


def test_projection_wildcard_and_copy():
    candidate = CanonicalCandidate(
        emails=["ada@example.com"],
        experience=[ExperienceEntry("Acme", "Engineer"), ExperienceEntry("Other", "Developer")],
    )
    config = ProjectionConfig(fields=[FieldSpec("experience[*].company", "companies")])
    assert ProjectionEngine(config).project(candidate)["companies"] == ["Acme", "Other"]
    full = ProjectionEngine(ProjectionConfig()).project(candidate)
    full["emails"].clear()
    assert candidate.emails == ["ada@example.com"]


@pytest.mark.parametrize("target", ["candidate_id", "candidate_id.value"])
def test_projection_rejects_overwriting_candidate_id(target):
    with pytest.raises(ConfigValidationError, match="reserved"):
        ProjectionEngine(ProjectionConfig(fields=[FieldSpec("full_name", target)]))


@pytest.mark.parametrize(("years", "band"), [(0, "Junior"), (2, "Mid"), (5, "Senior"), (10, "Staff")])
def test_seniority_range_boundaries(years, band):
    rule = "map_range:[0,2]=Junior,[2,5]=Mid,[5,10]=Senior,[10,]=Staff"
    assert apply_transform(rule, years) == band


def test_ats_years_and_current_roles(tmp_path):
    path = tmp_path / "source.json"
    path.write_text(json.dumps({
        "name": "Ada Example", "email": ["ada@example.com", "ada2@example.com"],
        "yearsExperience": "8.5",
        "jobs": [{"company": "Former Co", "title": "Engineer", "start": "2020-03",
                  "end": "2022-11-30", "isCurrent": "false"}],
    }))
    adapter = ATSJsonAdapter(str(path))
    canonical = Pipeline([adapter]).run().candidates[0]
    assert canonical["years_experience"] == 8.5
    assert canonical["experience"][0]["end"] == "2022-11"
    assert len(canonical["emails"]) == 2
    config = load_projection_config(str(ROOT / "configs" / "ats_integration.yaml"))
    [candidate] = Pipeline([adapter], config).run().candidates
    assert candidate["seniority_band"] == "Senior"
    assert "current_employer" not in candidate
    assert "current_role" not in candidate


def test_short_csv_rows_keep_other_candidates(tmp_path):
    path = tmp_path / "source.csv"
    path.write_text("\ufeffname,email,years_experience\nAda Example,ada@example.com,0\nGrace Example\n")
    candidates = Pipeline([CSVAdapter(str(path))]).run().candidates
    assert [candidate["full_name"] for candidate in candidates] == ["Ada Example", "Grace Example"]
    assert candidates[0]["years_experience"] == 0


def test_csv_import_uses_populated_aliases_and_repeated_headers(tmp_path):
    path = tmp_path / "source.csv"
    path.write_text(
        "\nname,full_name,email,email,email_address\n"
        ",Ada Example,bad,ada@example.com,unrelated@example.com\n"
        ",Grace Example,,,grace@example.com\n"
    )

    result = Pipeline([CSVAdapter(path)]).run()

    assert [(c["full_name"], c["emails"]) for c in result.candidates] == [
        ("Ada Example", ["ada@example.com"]),
        ("Grace Example", ["grace@example.com"]),
    ]
    assert result.source_errors == {}


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_csv_import_recognizes_unicode_bom_without_chardet(encoding, monkeypatch, tmp_path):
    monkeypatch.setattr("transformer.adapters.csv_adapter._CHARDET_AVAILABLE", False)
    path = tmp_path / "source.csv"
    path.write_text("name,email\nAda Example,ada@example.com\n", encoding=encoding)

    result = Pipeline([CSVAdapter(path)]).run()

    assert result.candidates_total == 1
    assert result.source_errors == {}


def test_ats_import_recovers_usable_aliases_and_current_role(tmp_path):
    path = tmp_path / "source.json"
    path.write_text(json.dumps({
        "name": " ", "candidateName": "Ada Example",
        "email": "invalid", "emailAddress": "ada@example.com",
        "currentCompany": "Acme", "currentTitle": "Engineer",
        "workHistory": [{}, {"company": " "}],
        "skills": [], "technologies": ["Python"],
        "education": [{"institution": " ", "school": "Example University"}],
    }))

    [candidate] = Pipeline([ATSJsonAdapter(path)]).run().candidates

    assert candidate["full_name"] == "Ada Example"
    assert candidate["emails"] == ["ada@example.com"]
    assert candidate["experience"][0]["company"] == "Acme"
    assert candidate["experience"][0]["is_current"] is True
    assert candidate["skills"][0]["name"] == "Python"
    assert candidate["education"][0]["institution"] == "Example University"


def test_invalid_ats_envelope_reports_source_error(tmp_path):
    path = tmp_path / "source.json"
    path.write_text('{"candidates": null}')
    adapter = ATSJsonAdapter(str(path))
    assert adapter.extract() == []
    result = Pipeline([adapter]).run()
    assert result.source_errors == {"ats_json:source.json": "Expected a candidates array"}

    path.write_text('{"candidates": []}')
    assert Pipeline([adapter]).run().source_errors == {}


def run_cli(*args):
    return subprocess.run([sys.executable, "-m", "transformer", *map(str, args)],
                          cwd=ROOT, check=False, capture_output=True, text=True, timeout=15)


def test_cli_keeps_partial_results_and_returns_failure(tmp_path):
    input_file = tmp_path / "source.json"
    input_file.write_text('{"email": "ada@example.com"}')
    process = run_cli("--ats", input_file, "--csv", tmp_path / "missing.csv", "--summary", "--no-pretty")
    result = json.loads(process.stdout)
    assert process.returncode == 1
    assert result["source_errors"] == {"csv:missing.csv": "Could not read CSV"}
    assert len(result["candidates"]) == 1
    assert "(no name)" in process.stderr
    assert len(process.stdout.splitlines()) == 1


def test_cli_schema_errors_survive_semantic_validation(tmp_path):
    input_file = tmp_path / "source.json"
    input_file.write_text('{"email": "ada@example.com", "name": "Ada Example"}')
    config = tmp_path / "invalid-output.yaml"
    config.write_text("fields:\n  - source: full_name\n    target: experience\n")
    process = run_cli("--ats", input_file, "--config", config)
    result = json.loads(process.stdout)
    assert process.returncode == 1
    assert result["candidates_failed"] == 0
    assert len(result["candidates"]) == 1
    assert any("experience" in message for errors in result["validation_summary"]["errors"].values()
               for message in errors)


def test_cli_reports_multiple_invalid_github_sources():
    process = run_cli("--github", "https://example.com/one", "https://example.com/two")

    result = json.loads(process.stdout)
    assert process.returncode == 1
    assert result["sources_attempted"] == len(result["source_errors"]) == 2


def test_cli_summary_reads_explicit_ats_score(tmp_path):
    path = tmp_path / "source.json"
    path.write_text('{"name": "Ada Example", "email": "ada@example.com"}')
    process = run_cli("--ats", path, "--config", ROOT / "configs" / "ats_integration.yaml",
                      "--no-confidence", "--summary")

    [candidate] = json.loads(process.stdout)["candidates"]
    assert process.returncode == 0
    assert "overall_confidence" not in candidate
    assert f"{candidate['data_quality_score']:.3f}  ada@example.com" in process.stderr


def test_fallback_validators_handle_bad_types(monkeypatch):
    monkeypatch.setattr(schema_validator, "_JSONSCHEMA_AVAILABLE", False)
    record = {"candidate_id": "ada", "location": {"country": 123},
              "skills": [{"name": "Python", "confidence": .8, "sources": 123}],
              "phones": [123], "experience": ["bad"], "education": [{"end_year": "bad"}]}
    valid, errors = schema_validator.validate_output(record)
    assert not valid
    assert any("country" in message for message in errors)
    assert any("sources" in message for message in errors)
    assert schema_validator.semantic_validate(record) == []



@pytest.mark.parametrize("flag", ["--output", "--log-file"])
def test_cli_rejects_writing_to_an_input_alias(tmp_path, flag):
    source = tmp_path / "source.csv"
    original = "name,email\nAda Example,ada@example.com\n"
    source.write_text(original)
    alias = tmp_path / "same-file"
    alias.hardlink_to(source)

    process = run_cli("--csv", source, flag, alias)

    assert process.returncode == 1
    assert "would overwrite" in process.stderr
    assert source.read_text() == original


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Named pipes need POSIX")
def test_cli_rejects_named_pipe_as_log_file(tmp_path):
    pipe = tmp_path / "log"
    os.mkfifo(pipe)

    process = run_cli("--csv", ROOT / "sample_inputs" / "recruiter_export.csv", "--log-file", pipe)

    assert process.returncode == 1
    assert "Expected a regular log file" in process.stderr


def test_cli_preserves_existing_export_when_replace_fails(monkeypatch, tmp_path):
    from transformer.cli import _write_output

    path = tmp_path / "existing.json"
    path.write_text('{"original": true}')

    def fail_to_replace(self, target):
        raise OSError("simulated write failure")

    monkeypatch.setattr(Path, "replace", fail_to_replace)
    with pytest.raises(OSError, match="simulated write failure"):
        _write_output(path, '{"different": true}')

    assert json.loads(path.read_text()) == {"original": True}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(("flag", "contents", "message"), [
    ("--csv", "name,email\nAda Example,ada@example.com\nBad,wrong,extra\n", "extra columns"),
    ("--ats", '[{"name": "Ada Example", "email": "ada@example.com"}, null]', "must be objects"),
])
def test_invalid_rows_are_reported_without_losing_valid_rows(tmp_path, flag, contents, message):
    source = tmp_path / "source"
    source.write_text(contents)
    process = run_cli(flag, source)

    result = json.loads(process.stdout)
    assert process.returncode == 1
    assert [candidate["full_name"] for candidate in result["candidates"]] == ["Ada Example"]
    assert any(message in error for error in result["source_errors"].values())


def test_ats_rejects_nonstandard_json_constants(tmp_path):
    path = tmp_path / "source.json"
    path.write_text('{"name": "Ada Example", "yearsExperience": NaN}')

    result = Pipeline([ATSJsonAdapter(str(path))]).run()

    assert result.candidates_total == 0
    assert result.source_errors == {"ats_json:source.json": "JSON parse error"}


def test_invalid_adapter_record_preserves_other_candidates():
    from transformer.adapters import SourceAdapter

    valid = make_extraction("custom:source", "custom", "Ada Example",
                            ["ada@example.com"], base_confidence=.8)

    class MixedAdapter(SourceAdapter):
        def extract(self):
            return [None, valid]

    result = Pipeline([MixedAdapter()]).run()

    assert [candidate["full_name"] for candidate in result.candidates] == ["Ada Example"]
    assert result.source_errors == {"unknown:1": "Adapter returned an invalid candidate record"}


def test_bio_only_email_does_not_link_github_candidate(monkeypatch):
    from transformer.adapters import GitHubAdapter

    adapter = GitHubAdapter("https://github.com/sample-name")
    profile = {"name": "Developer Example", "bio": "Press inquiries: press@example.com"}
    monkeypatch.setattr(adapter, "_fetch_user_profile", lambda: profile)
    monkeypatch.setattr(adapter, "_fetch_languages", dict)

    ats = make_extraction("ats:one", "ats_json", "Press Contact", ["press@example.com"])
    [github] = adapter.extract()

    assert github.emails == ["press@example.com"]
    assert len(resolve_identity([ats, github])) == 2

    profile["email"] = "press@example.com"
    assert len(resolve_identity([ats, *adapter.extract()])) == 1
    profile["email"] = "developer@example.com"
    [candidate] = Pipeline([adapter]).run().candidates
    email_methods = {
        entry["normalized_value"]: entry["method"]
        for entry in candidate["provenance"] if entry["field"] == "emails"
    }
    assert email_methods == {"developer@example.com": "api_field", "press@example.com": "regex"}


@pytest.mark.parametrize("rule", ["map_range:[0,2]=Junior,[broken]", "map_range:[3,2]=Invalid", "round:bad", "truncate:"])
def test_malformed_transform_is_rejected_on_config_load(tmp_path, rule):
    config = tmp_path / "broken.yaml"
    config.write_text(f'fields:\n  - source: years_experience\n    transform: "{rule}"\n')
    with pytest.raises(ConfigValidationError, match="Invalid transform"):
        load_projection_config(str(config))


def test_candidate_id_is_protected_after_config_edit():
    config = ProjectionConfig()
    engine = ProjectionEngine(config)
    config.fields.append(FieldSpec("full_name", "candidate_id"))

    with pytest.raises(ConfigValidationError, match="reserved"):
        engine.project(CanonicalCandidate(candidate_id="canonical", full_name="Ada Example"))


def test_explicit_projection_wins_over_auto_metadata():
    candidate = CanonicalCandidate(overall_confidence=0.846)
    rounded = FieldSpec("overall_confidence", "overall_confidence", transform="round:1")
    config = ProjectionConfig(fields=[rounded])
    assert ProjectionEngine(config).project(candidate)["overall_confidence"] == 0.8

    config.fields = [FieldSpec("years_experience", "overall_confidence", missing_policy="omit")]
    assert "overall_confidence" not in ProjectionEngine(config).project(candidate)


def test_projection_does_not_export_methods_or_empty_wildcard_values():
    candidate = CanonicalCandidate(experience=[ExperienceEntry("Acme", "Engineer")])
    config = ProjectionConfig(fields=[
        FieldSpec("emails.copy", "method"),
        FieldSpec("experience[*].start", "start_dates", missing_policy="omit"),
        FieldSpec("experience[00000].company", "company"),
    ])

    output = ProjectionEngine(config).project(candidate)

    assert output["method"] is None
    assert "start_dates" not in output
    assert output["company"] == "Acme"


def test_required_projection_checks_source_before_transform():
    field = FieldSpec("years_experience", "has_experience", required=True, transform="bool_from_path")
    engine = ProjectionEngine(ProjectionConfig(fields=[field]))

    with pytest.raises(ProjectionValidationError, match="years_experience"):
        engine.project(CanonicalCandidate())
    assert engine.project(CanonicalCandidate(years_experience=0))["has_experience"] is False


def test_invalid_json_record_is_reported_and_other_records_are_exported(tmp_path):
    source = tmp_path / "source.csv"
    source.write_text("name,email\nAda,ada@example.com\nNaN,other@example.com\n")
    config = tmp_path / "output.yaml"
    config.write_text('fields:\n  - source: full_name\n    target: metric\n    transform: "round:2"\n')

    process = run_cli("--csv", source, "--config", config)

    def reject_non_json(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    result = json.loads(process.stdout, parse_constant=reject_non_json)
    assert process.returncode == 1
    assert [item["metric"] for item in result["candidates"]] == ["Ada"]
    assert result["candidates_failed"] == 1
    assert any("invalid JSON" in message for errors in result["validation_summary"]["errors"].values()
               for message in errors)


def test_fallback_checks_default_field_types_and_rejects_unavailable_custom_schema(monkeypatch):
    monkeypatch.setattr(schema_validator, "_JSONSCHEMA_AVAILABLE", False)
    assert schema_validator.validate_output({"candidate_id": "valid"})[0]

    valid, errors = schema_validator.validate_output({
        "candidate_id": "field-types",
        "overall_confidence": None,
        "years_experience": True,
        "pipeline_version": 1,
        "provenance": [{"field": "name", "source": "csv", "method": "api", "conflict": 1}],
    })
    assert not valid
    assert {error.split("]")[0] for error in errors} == {
        "[overall_confidence", "[years_experience", "[pipeline_version", "[provenance.0.conflict",
    }
    assert not schema_validator.validate_output(
        {"candidate_id": "valid"}, schema={"required": ["custom_field"]}
    )[0]


@pytest.mark.parametrize("score", [float("nan"), float("inf"), float("-inf")])
def test_validation_rejects_nonfinite_numbers(score):
    valid, errors = schema_validator.validate_output({
        "candidate_id": "record", "overall_confidence": score,
    })
    assert not valid
    assert errors[0].startswith("[overall_confidence]")


@pytest.mark.parametrize("phone", ["+14155550101\n", "+1٤١٥٥٥٥٠١٠١"])
def test_validation_rejects_non_e164_phone_text(phone):
    record = {"candidate_id": "record", "phones": [phone]}

    assert not schema_validator.validate_output(record)[0]
    assert schema_validator.semantic_validate(record)


def test_location_conflict_compares_city_region_and_country():
    ats = make_extraction("ats:one", "ats_json", location_raw="Bristol, UK")
    csv = make_extraction("csv:one", "csv", location_raw="Bristol, GB, Region unavailable")
    record = merge_extractions("bristol", [ats, csv])

    assert record.location.country == "GB"
    assert [entry.source for entry in record.conflicts()] == ["csv:one"]


def test_projection_can_retain_raw_remote_location():
    ats = make_extraction("ats:one", "ats_json", location_raw="Remote")
    candidate = merge_extractions("remote", [ats])
    config = ProjectionConfig(fields=[FieldSpec("location.raw", "work_location")])

    assert ProjectionEngine(config).project(candidate)["work_location"] == "Remote"
    assert ProjectionEngine(ProjectionConfig()).project(candidate)["location"] is None


def test_duplicate_job_preserves_missing_details_from_other_sources():
    job = {"company": "Example Co", "title": "Engineer", "start": "2020-01"}
    ats = make_extraction("ats:one", "ats_json", experience=[job])
    csv = make_extraction("csv:one", "csv", experience=[
        {**job, "end": "2021-12", "summary": "Worked on reporting."},
    ])

    [experience] = merge_extractions("example", [ats, csv]).experience

    assert experience.end == "2021-12"
    assert experience.summary == "Worked on reporting."
