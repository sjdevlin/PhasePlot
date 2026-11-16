#!/usr/bin/env python3

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import AppConfig, DatabaseService, PhaseDiagramAnalyzer


def _discover_default_config() -> str:
    candidates = [
        Path("config.yaml"),
        Path("config_mac.yaml"),
        Path("config_20X.yaml"),
        Path("config_40X.yaml"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError(
        "No config file found. Expected one of: config.yaml, config_mac.yaml, config_20X.yaml, config_40X.yaml."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate dense/dilute concentration estimates and a ratio-fit plot for a target "
            "result run temperature using configurable droplet and condensate LED channels."
        )
    )
    parser.add_argument("result_run_id", type=int, help="Result run id")
    parser.add_argument("target_temperature", type=float, help="Target temperature in Celsius")
    parser.add_argument(
        "--droplet-led-channel", type=int, default=5,
        help="LED channel used for droplet sizing (default: 5).",
    )
    parser.add_argument(
        "--condensate-led-channel", type=int, default=6,
        help="LED channel used for condensate sizing (default: 6).",
    )
    parser.add_argument(
        "sample_number",
        nargs="?",
        type=int,
        default=None,
        help="Optional sample id filter. If provided, only this sample is analysed.",
    )

    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to YAML config file (defaults to config.yaml/config_mac.yaml/config_20X.yaml/config_40X.yaml).",
    )
    parser.add_argument(
        "--temperature-tolerance",
        type=float,
        default=0.15,
        help="Allowed absolute temperature delta from target in Celsius (default: 0.15).",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default="outputs/phase_diagrams",
        help="Directory root for plots/crops/summary output.",
    )
    parser.add_argument(
        "--max-droplets",
        type=int,
        default=0,
        help="Maximum droplet crops per site; 0 means all eligible droplets (default: 0).",
    )
    parser.add_argument(
        "--min-droplet-width-fraction", type=float, default=0.03,
        help="Minimum droplet width as a fraction of image width (default: 0.03).",
    )
    parser.add_argument(
        "--max-droplet-width-fraction", type=float, default=0.12,
        help="Maximum droplet width as a fraction of image width (default: 0.12).",
    )
    parser.add_argument(
        "--confidence-threshold", type=float, default=0.93,
        help="Roboflow confidence cutoff (default: 0.93).",
    )
    parser.add_argument(
        "--min-edge-sharpness", type=float, default=0.125,
        help="Require edge sharpness strictly greater than this in both channels (default: 0.125).",
    )
    parser.add_argument(
        "--condensate-boundary-mode", choices=('radial_falloff', 'intensity_contour'),
        default='radial_falloff',
        help="Condensate sizing method; intensity_contour reproduces the pre-radial-filter analysis.",
    )
    parser.add_argument(
        "--condensate-min-circularity", type=float, default=0.85,
        help="Minimum condensate contour circularity (default: 0.85).",
    )
    parser.add_argument(
        "--condensate-min-radial-support", type=float, default=0.75,
        help="Minimum fraction of angles supporting the radial edge (default: 0.75).",
    )
    parser.add_argument(
        "--condensate-radial-support-tolerance", type=float, default=0.08,
        help="Allowed radial-edge deviation as a fraction of radius, with a 1.5 px floor (default: 0.08).",
    )
    parser.add_argument(
        "--axis-consistency-tolerance",
        type=float,
        default=0.05,
        help=(
            "Relative tolerance used by circle-fit inlier checks "
            "(default: 0.05, i.e. 5%% of fitted radius)."
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Save two selected measurement crops per accepted crop, one per channel, with overlays.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not 0 < args.min_droplet_width_fraction < args.max_droplet_width_fraction <= 1:
        parser.error("Droplet width fractions must satisfy 0 < min < max <= 1.")
    if args.confidence_threshold is not None and not 0 <= args.confidence_threshold <= 1:
        parser.error("Confidence threshold must be between 0 and 1.")
    if not all(0 < value <= 1 for value in (
        args.condensate_min_circularity, args.condensate_min_radial_support,
        args.condensate_radial_support_tolerance,
    )):
        parser.error("Condensate circularity, radial support and radial tolerance must be in (0, 1].")

    config_path = args.config or _discover_default_config()
    config = AppConfig(config_path)
    db = DatabaseService(config.get("sqlite_db"))
    print(f"Using config: {config_path}", flush=True)
    print(f"Opening database: {config.get('sqlite_db')}", flush=True)
    if args.sample_number is not None:
        print(f"Sample filter: {args.sample_number}", flush=True)
    print(f"Debug crop save: {args.debug}", flush=True)

    analyzer = PhaseDiagramAnalyzer(
        db_service=db,
        image_directory=config.get("image_file_directory"),
        output_directory=args.output_dir,
        temperature_tolerance=args.temperature_tolerance,
        max_droplets_per_site=args.max_droplets,
        droplet_led_channel=args.droplet_led_channel,
        condensate_led_channel=args.condensate_led_channel,
        min_droplet_width_fraction=args.min_droplet_width_fraction,
        max_droplet_width_fraction=args.max_droplet_width_fraction,
        axis_consistency_tolerance=args.axis_consistency_tolerance,
        min_edge_sharpness=args.min_edge_sharpness,
        condensate_min_circularity=args.condensate_min_circularity,
        condensate_boundary_mode=args.condensate_boundary_mode,
        condensate_min_radial_support=args.condensate_min_radial_support,
        condensate_radial_support_tolerance=args.condensate_radial_support_tolerance,
        debug_save_crops=args.debug,
        progress_callback=lambda msg: print(msg, flush=True),
    )
    if args.confidence_threshold is not None:
        analyzer.image_processor.confidence_threshold = args.confidence_threshold
    print(
        f"Condensate boundary mode: {args.condensate_boundary_mode}", flush=True,
    )
    print(
        f"Condensate filter: circularity >= {args.condensate_min_circularity:.2f}; "
        f"radial support >= {args.condensate_min_radial_support:.0%}; "
        f"radial tolerance = {args.condensate_radial_support_tolerance:.0%}",
        flush=True,
    )
    print(
        f"Droplet width range: {args.min_droplet_width_fraction:.1%} to "
        f"{args.max_droplet_width_fraction:.1%}; "
        f"confidence cutoff: {analyzer.image_processor.confidence_threshold:.2f}",
        flush=True,
    )

    try:
        summary = analyzer.analyze(
            result_run_id=args.result_run_id,
            target_temperature=args.target_temperature,
            sample_id=args.sample_number,
        )
    except Exception as exc:
        print(f"Analysis failed: {exc}", file=sys.stderr)
        return 1

    fit = summary.get("fit", {})
    print("Analysis complete")
    print(f"  Experiment: {summary['experiment_id']}")
    print(f"  Result run: {summary['result_run_id']}")
    print(f"  Temperature: {summary['target_temperature_c']:.2f} C")
    if summary.get("sample_filter_id") is not None:
        print(f"  Sample filter: {summary['sample_filter_id']}")
    print(
        "  Channels: "
        f"LED{summary['droplet_led_channel']} (droplet), "
        f"LED{summary['condensate_led_channel']} (condensate)"
    )
    print(f"  Valid sites: {summary['valid_site_count']}")
    print(f"  Dropped sites: {summary['dropped_site_count']}")
    print(
        "  Circle-fit inlier tolerance: "
        f"{summary.get('axis_consistency_tolerance', args.axis_consistency_tolerance):.3f}"
    )
    def _fmt(v):
        return "NA" if v is None else f"{float(v):.2f}"
    print("  Droplet counts by valid site:")
    for row in sorted(
        summary.get("site_measurements", []),
        key=lambda r: (int(r.get("sample_id", -1)), int(r.get("site_number", -1))),
    ):
        print(
            "    "
            f"sample={row.get('sample_id')} "
            f"site={row.get('site_number')} "
            f"candidates_in_range={row.get('droplet_candidate_count_in_range', 0)} "
            f"selected={row.get('selected_droplet_count', row.get('crop_count', 0))} "
            f"valid={row.get('valid_crop_count', 0)} "
            f"debug_csv={row.get('debug_csv_path', '')} "
            f"debug_crops={row.get('debug_crop_directory', '')}"
        )
        for crop in row.get("per_crop_measurements", []):
            print(
                "      PASS "
                f"sample={row.get('sample_id')} "
                f"site={row.get('site_number')} "
                f"crop={int(crop.get('crop_index', -1)) + 1} "
                f"led{summary.get('droplet_led_channel')}stack={crop.get('droplet_stack_number')} "
                f"led{summary.get('condensate_led_channel')}stack={crop.get('condensate_stack_number')}"
            )
        for crop in row.get("dropped_crop_measurements", []):
            print(
                "      DROP "
                f"sample={row.get('sample_id')} "
                f"site={row.get('site_number')} "
                f"crop={int(crop.get('crop_index', -1)) + 1} "
                f"dx_droplet={_fmt(crop.get('droplet_diameter_x_px'))} "
                f"dy_droplet={_fmt(crop.get('droplet_diameter_y_px'))} "
                f"dx_cond={_fmt(crop.get('condensate_diameter_x_px'))} "
                f"dy_cond={_fmt(crop.get('condensate_diameter_y_px'))} "
                f"reason={crop.get('reason', 'unknown')}"
            )

    dropped_sites = summary.get("dropped_sites", [])
    if dropped_sites:
        print("  Dropped site reasons:")
        for row in sorted(
            dropped_sites,
            key=lambda r: (int(r.get("sample_id", -1)), int(r.get("site_number", -1))),
        ):
            print(
                "    "
                f"sample={row.get('sample_id')} "
                f"site={row.get('site_number')} "
                f"reason={row.get('reason', 'unknown')}"
            )
    if fit.get("success"):
        print(f"  Dilute concentration (uM): {fit['dilute_concentration_uM']:.6f}")
        print(f"  Dense concentration (uM): {fit['dense_concentration_uM']:.6f}")
        print(f"  Linear fit R^2: {fit['r_squared']:.6f}")
    else:
        print(f"  Fit status: failed ({fit.get('reason', 'unknown')})")

    print(f"  Ratio plot: {summary['plot_path']}")
    print(f"  Summary JSON: {summary['summary_json_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
