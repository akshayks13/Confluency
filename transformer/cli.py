"""
cli.py — Command-line interface for the candidate transformer.

Usage:
  python3 -m transformer.cli --help
  python3 -m transformer.cli --csv sample_inputs/recruiter_export.csv
  python3 -m transformer.cli --ats sample_inputs/ats_candidates.json --github https://github.com/torvalds
  python3 -m transformer.cli --csv sample_inputs/recruiter_export.csv --config configs/ats_integration.yaml
  python3 -m transformer.cli --csv sample_inputs/recruiter_export.csv --output results.json
"""
from __future__ import annotations

import argparse
import logging
import stat
import sys
import tempfile
from pathlib import Path
from typing import List, Optional

from transformer.adapters.ats_json_adapter import ATSJsonAdapter
from transformer.adapters.csv_adapter import CSVAdapter
from transformer.adapters.github_adapter import GitHubAdapter
from transformer.adapters.base import SourceAdapter
from transformer.pipeline import Pipeline
from transformer.projection.config import load_projection_config, default_projection_config

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="transformer",
        description=(
            "Multi-Source Candidate Data Transformer\n"
            "Merges candidate data from CSV, ATS JSON, and GitHub into a canonical profile.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Default schema, CSV only
  python3 -m transformer.cli --csv sample_inputs/recruiter_export.csv

  # ATS JSON + GitHub
  python3 -m transformer.cli --ats sample_inputs/ats_candidates.json --github https://github.com/torvalds

  # CSV and ATS with a custom projection
  python3 -m transformer.cli \\
    --csv sample_inputs/recruiter_export.csv \\
    --ats sample_inputs/ats_candidates.json \\
    --config configs/ats_integration.yaml \\
    --output results.json

  # Suppress provenance (clean output)
  python3 -m transformer.cli --csv sample_inputs/recruiter_export.csv --no-provenance
        """,
    )

    # Source inputs
    source_group = parser.add_argument_group("Source Inputs")
    source_group.add_argument(
        "--csv",
        metavar="FILE",
        help="Path to recruiter CSV export file",
    )
    source_group.add_argument(
        "--ats",
        metavar="FILE",
        help="Path to ATS JSON blob file",
    )
    source_group.add_argument(
        "--github",
        metavar="URL",
        nargs="+",
        help="One or more GitHub profile URLs (e.g. https://github.com/torvalds)",
    )

    # Config
    config_group = parser.add_argument_group("Configuration")
    config_group.add_argument(
        "--config",
        metavar="FILE",
        help="Path to projection config YAML (default: full canonical output)",
    )
    config_group.add_argument(
        "--no-provenance",
        action="store_true",
        help="Strip provenance from output",
    )
    config_group.add_argument(
        "--no-confidence",
        action="store_true",
        help="Strip confidence scores from output",
    )

    # Output
    output_group = parser.add_argument_group("Output")
    output_group.add_argument(
        "--output",
        "-o",
        metavar="FILE",
        help="Write output JSON to FILE instead of stdout",
    )
    output_group.add_argument(
        "--pretty",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pretty-print JSON output (use --no-pretty for compact JSON)",
    )
    output_group.add_argument(
        "--summary",
        action="store_true",
        help="Print a human-readable summary to stderr",
    )

    # Logging
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="WARNING",
        help="Logging verbosity (default: WARNING)",
    )
    parser.add_argument(
        "--log-file",
        metavar="FILE",
        help="Write structured logs to FILE",
    )

    return parser


def setup_logging(level: str, log_file: Optional[str]) -> None:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        try:
            mode = Path(log_file).stat().st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(mode):
                raise OSError(f"Expected a regular log file: {log_file}")
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
        handlers=handlers,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        input_paths = [Path(value).resolve() for value in (args.csv, args.ats, args.config) if value]
        log_path = _resolve_write_path(args.log_file, input_paths, "Log file")
        output_path = _resolve_write_path(
            args.output, [*input_paths, log_path] if log_path else input_paths, "Output file"
        )
        setup_logging(args.log_level, str(log_path) if log_path else None)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Error preparing file paths: {exc}", file=sys.stderr)
        return 1

    # --- Build adapters ---
    adapters: List[SourceAdapter] = []

    if args.csv:
        adapters.append(CSVAdapter(args.csv))

    if args.ats:
        adapters.append(ATSJsonAdapter(args.ats))

    github_urls = getattr(args, "github", None) or []
    for url in github_urls:
        adapters.append(GitHubAdapter(url))

    if not adapters:
        print(
            "Error: at least one source is required (--csv, --ats, or --github).",
            file=sys.stderr,
        )
        parser.print_help(sys.stderr)
        return 1

    # --- Load projection config ---
    try:
        if args.config:
            config = load_projection_config(args.config)
        else:
            config = default_projection_config()

        # CLI flags override config file
        if args.no_provenance:
            config.provenance = False
        if args.no_confidence:
            config.confidence = False

    except Exception as e:
        print(f"Error loading config: {e}", file=sys.stderr)
        return 1

    # --- Run pipeline ---
    pipeline = Pipeline(adapters=adapters, config=config)
    result = pipeline.run()

    # --- Output ---
    indent = 2 if args.pretty else None
    output_json = result.to_json(indent=indent)

    if output_path:
        try:
            _write_output(output_path, output_json)
        except OSError as exc:
            print(f"Error writing output: {exc}", file=sys.stderr)
            return 1
        print(f"Output written to: {args.output}", file=sys.stderr)
    else:
        print(output_json)

    # --- Optional summary ---
    if args.summary:
        _print_summary(result)

    return int(bool(result.source_errors or result.candidates_failed or result.validation_errors))


def _resolve_write_path(value: str | None, protected: list[Path], label: str) -> Path | None:
    if not value:
        return None
    path = Path(value).resolve()
    for other in protected:
        if path == other:
            raise ValueError(f"{label} would overwrite {other}")
        try:
            aliased = path.samefile(other)
        except FileNotFoundError:
            continue
        if aliased:
            raise ValueError(f"{label} would overwrite {other}")
    return path


def _write_output(path: Path, contents: str) -> None:
    """Replace an export only after its full contents have been written."""
    try:
        current_mode = path.stat().st_mode
    except FileNotFoundError:
        current_mode = None
    if current_mode is not None and not stat.S_ISREG(current_mode):
        raise OSError(f"Expected a regular output file: {path}")

    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".confluency-", delete=False
        ) as stream:
            pending = Path(stream.name)
            stream.write(contents)
        if current_mode is not None:
            pending.chmod(stat.S_IMODE(current_mode) & 0o777)
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _print_summary(result) -> None:
    print("\n" + "=" * 60, file=sys.stderr)
    print("  Pipeline Summary", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    print(f"  Run ID          : {result.run_id}", file=sys.stderr)
    print(f"  Run At          : {result.run_at}", file=sys.stderr)
    print(f"  Sources         : {result.sources_attempted}", file=sys.stderr)
    print(f"  Source Errors   : {len(result.source_errors)}", file=sys.stderr)
    print(f"  Candidates      : {result.candidates_total}", file=sys.stderr)
    print(f"  Failed          : {result.candidates_failed}", file=sys.stderr)
    print(f"  Validation Errors: {len(result.validation_errors)}", file=sys.stderr)
    print(f"  Semantic Warns  : {len(result.validation_warnings)}", file=sys.stderr)

    if result.candidates:
        print("\n  Candidate Scores:", file=sys.stderr)
        for c in result.candidates:
            cid = str(c.get("candidate_id") or "?")[:12]
            name = c.get("full_name") or c.get("candidate_name") or "(no name)"
            conf = c.get("overall_confidence", c.get("data_quality_score"))
            conf = conf if type(conf) in (float, int) and 0 <= conf <= 1 else 0.0
            addresses = c.get("emails")
            emails = ", ".join(email for email in addresses if isinstance(email, str)) if isinstance(addresses, list) else ""
            emails = emails or c.get("primary_email") or "(no email)"
            bar = "█" * int(conf * 20) + "░" * (20 - int(conf * 20))
            print(f"    {cid}  {str(name):<25} [{bar}] {conf:.3f}  {emails}", file=sys.stderr)

    print("=" * 60 + "\n", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
