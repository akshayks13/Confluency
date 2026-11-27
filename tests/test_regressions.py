"""Regression coverage for candidate linking, exports, and failure reporting."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from transformer.adapters.ats_json_adapter import ATSJsonAdapter
from transformer.adapters.csv_adapter import CSVAdapter
from transformer.confidence import score_candidate
from transformer.merge.conflict import merge_extractions
from transformer.merge.identity import resolve_identity
from transformer.models.canonical import CanonicalCandidate, ConfigValidationError, ExperienceEntry, Skill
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
                          cwd=ROOT, check=False, capture_output=True, text=True)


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
