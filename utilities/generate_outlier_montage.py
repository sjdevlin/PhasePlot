#!/usr/bin/env python3
"""Inspect saved crop pairs ranked by distance from an existing fitted line."""

import argparse
import json
import math
from pathlib import Path

import cv2
import matplotlib
import numpy as np

matplotlib.use('Agg')
import matplotlib.pyplot as plt


def rank_measurements(summary):
    fit = summary['fit']
    if not fit.get('success'):
        raise ValueError('The saved analysis does not contain a successful fit')
    readings = []
    for site in summary['site_measurements']:
        concentration = site['ns_concentration_uM']
        predicted = fit['slope'] * concentration + fit['intercept']
        for measurement in site['per_crop_measurements']:
            fraction = measurement['dense_phase_fraction']
            residual = fraction - predicted
            readings.append(dict(
                sample_id=site['sample_id'], site_number=site['site_number'],
                crop_number=measurement['crop_index']+1,
                starting_concentration_uM=concentration,
                measured_fraction=fraction, fitted_fraction=predicted,
                residual=residual, absolute_residual=abs(residual),
                droplet=measurement['droplet'], condensate=measurement['condensate'],
                droplet_crop_path=measurement['droplet_crop_path'],
                condensate_crop_path=measurement['condensate_crop_path'],
            ))
    readings.sort(key=lambda row: (-row['absolute_residual'], row['sample_id'],
                                   row['site_number'], row['crop_number']))
    for rank, row in enumerate(readings, 1):
        row['rank'] = rank
    return readings


def draw_crop(ax, row, channel, root):
    measurement = row[channel]
    image_path = Path(measurement['image_path'])
    image = cv2.imread(str(image_path), cv2.IMREAD_UNCHANGED) if image_path.exists() else None
    if image is not None:
        x0, y0, x1, y1 = measurement['crop_box']
        crop = image[y0:y1, x0:x1]
        if crop.ndim == 3:
            crop = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        lo, hi = np.percentile(crop, [1, 99])
        ax.imshow(crop, cmap='gray', vmin=lo, vmax=max(hi, lo+1), interpolation='nearest')
        color = '#39e547' if channel == 'droplet' else '#ffea00'
        cx, cy = measurement['center_x'], measurement['center_y']
        ax.add_patch(plt.Circle((cx, cy), measurement['radius_px'],
                               fill=False, color=color, linewidth=1))
        ax.plot(cx, cy, '+', color=color, ms=5, mew=.7)
    else:
        path = Path(row[f'{channel}_crop_path'])
        if not path.is_absolute():
            path = root / path
        crop = cv2.imread(str(path))
        if crop is None:
            raise FileNotFoundError(f'Neither original nor saved crop is available: {path}')
        ax.imshow(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
    ax.set_title(f"{channel.capitalize()} | z={measurement['stack_number']} | "
                 f"d={measurement['diameter_px']:.1f}px", fontsize=8, pad=3)
    ax.axis('off')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('summary', type=Path)
    parser.add_argument('--top', type=int, default=20)
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    if args.top < 1:
        parser.error('--top must be positive')
    root = Path(__file__).resolve().parents[1]
    source = args.summary.resolve()
    summary = json.loads(source.read_text())
    readings = rank_measurements(summary)
    selected = readings[:args.top]
    if not selected:
        raise ValueError('No accepted readings in saved analysis')
    output = args.output_dir or source.parent / 'outlier_montages'
    output.mkdir(parents=True, exist_ok=True)
    columns = min(4, len(selected))
    rows = math.ceil(len(selected)/columns)
    fig_width, fig_height = 5*columns, 3.5*rows+1
    fig = plt.figure(figsize=(fig_width, fig_height))
    cell_width, cell_height = .96/columns, .88/rows
    image_width = .46*cell_width
    image_height = image_width*fig_width/fig_height
    for index, row in enumerate(selected):
        left = .02+(index%columns)*cell_width
        top = .925-(index//columns)*cell_height
        fig.text(left, top,
            f"#{row['rank']:02d}  Sample {row['sample_id']} | site {row['site_number']} | crop {row['crop_number']:02d}\n"
            f"C={row['starting_concentration_uM']:g} uM | fraction={row['measured_fraction']:.4f}\n"
            f"Fit={row['fitted_fraction']:.4f} | residual={row['residual']:+.4f}",
            va='top', fontsize=10,
            color='#a82c1c' if row['residual'] > 0 else '#16558c')
        for col, channel in enumerate(('droplet', 'condensate')):
            ax = fig.add_axes([left+col*.5*cell_width,
                               top-cell_height+.008, image_width, image_height])
            draw_crop(ax, row, channel, root)
    fit = summary['fit']
    fig.suptitle(
        f"Run {summary['result_run_id']} at {summary['target_temperature_c']:g} C | "
        f"Roboflow {summary['detection_confidence_threshold']:.0%} | saved fit R2={fit['r_squared']:.4f}\n"
        f"Top {len(selected)} of {len(readings)} readings by absolute vertical residual "
        "(measured fraction minus fitted fraction)\n"
        f"Green: droplet LED {summary['droplet_led_channel']}; "
        f"yellow: condensate LED {summary['condensate_led_channel']}. "
        "Stored circles and stack planes unchanged; display contrast stretched locally.",
        fontsize=14, y=.995)
    montage = output / f'top_{len(selected):02d}_residual_crop_pairs.png'
    fig.savefig(montage, dpi=150)
    plt.close(fig)
    ranking = output / 'all_readings_ranked_by_fit_residual.json'
    ranking.write_text(json.dumps(dict(
        source_summary=str(source), fit=fit,
        ranking_method='absolute individual vertical residual from saved concentration-pooled fit',
        readings=readings,
    ), indent=2))
    print(montage.resolve())
    print(ranking.resolve())
    for row in selected:
        print(f"{row['rank']:2d} sample={row['sample_id']} crop={row['crop_number']:02d} "
              f"fraction={row['measured_fraction']:.4f} fitted={row['fitted_fraction']:.4f} "
              f"residual={row['residual']:+.4f}")


if __name__ == '__main__':
    main()
