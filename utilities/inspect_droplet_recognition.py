#!/usr/bin/env python3
"""Inspect full-frame workflow detections, including those rejected by analysis."""
import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from services import AppConfig, DatabaseService
from services.image_processor import ImageProcessor
from models import Image


def render_predictions(processor, path, predictions, *, normalize=False, preprocessing=None):
    data = processor._inference_image_bytes(str(path), normalize_histogram=normalize,
                                          preprocessing=preprocessing)
    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if frame.dtype != np.uint8:
        # Some exported images use the 16-bit range despite the configured sensor depth.
        scale = (1 << processor.input_bit_depth) - 1
        if frame.max() > scale:
            scale = np.iinfo(frame.dtype).max
        frame = np.clip(frame.astype(float) / scale * 255, 0, 255).astype(np.uint8)
    if frame.ndim == 2:
        frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    for pred in predictions:
        color = (0, 230, 0) if pred['passes_pipeline_filters'] else (0, 170, 255)
        x, y = pred['x'], pred['y']
        x0,y0 = int(x-pred['width']/2),int(y-pred['height']/2)
        x1,y1 = int(x+pred['width']/2),int(y+pred['height']/2)
        cv2.rectangle(frame,(x0,y0),(x1,y1),color,1)
        label = f"{pred['confidence']*100:.1f}% | width {pred['width_percent']:.1f}%"
        origin = (max(0,x0),max(14,y0-4))
        cv2.putText(frame,label,origin,cv2.FONT_HERSHEY_SIMPLEX,.42,(0,0,0),3,cv2.LINE_AA)
        cv2.putText(frame,label,origin,cv2.FONT_HERSHEY_SIMPLEX,.42,color,1,cv2.LINE_AA)
    return frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run_id', type=int)
    parser.add_argument('temperature', type=float)
    parser.add_argument('samples', type=int, nargs='+')
    parser.add_argument('--config', default='config_mac.yaml')
    parser.add_argument('--output-dir', default='outputs/droplet_recognition')
    parser.add_argument('--compare-preprocessing', action='store_true',
                        help='Compare raw, percentile stretching, and stretching plus CLAHE.')
    args = parser.parse_args()
    config = AppConfig(args.config)
    db = DatabaseService(config.get('sqlite_db'))
    processor = ImageProcessor(db)
    processor.confidence_threshold = 0.0
    root = Path(args.output_dir) / f'run_{args.run_id}_temp_{args.temperature:.2f}'
    root.mkdir(parents=True, exist_ok=True)
    with db.Session() as session:
        images = session.query(Image).filter(
            Image.result_run_id == args.run_id, Image.sample_id.in_(args.samples),
            Image.led_number == 5,
            Image.temperature.between(args.temperature - .15, args.temperature + .15),
        ).order_by(Image.sample_id, Image.site_number, Image.stack_number).all()
    if not images:
        raise ValueError('No matching LED 5 images')
    report = []
    for index, image in enumerate(images, 1):
        path = Path(config.get('image_file_directory')) / image.file_path
        raw = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if raw is None:
            raise ValueError(f'Cannot read {path}')
        h, w = raw.shape[:2]
        bright = float(np.percentile(raw, 99.5))
        scale = 255 if raw.dtype == np.uint8 else (1 << processor.input_bit_depth) - 1
        row = dict(sample_id=image.sample_id, site=image.site_number, stack=image.stack_number,
                   image=image.file_path, dtype=str(raw.dtype), maximum=int(raw.max()),
                   bright_percentile=bright, full_scale=scale,
                   normalization_triggered=bright < .5 * scale, modes={})
        modes = ('raw', 'stretch', 'clahe') if args.compare_preprocessing else ('raw', 'pipeline')
        for mode in modes:
            normalize = mode == 'pipeline'
            preprocessing = mode if mode != 'pipeline' else 'conditional'
            preds, annotation = processor._infer_image(str(path), preprocessing=preprocessing)
            accepted = 0
            for pred in preds:
                radius = max(pred['width'], pred['height']) / 2
                fraction = radius * 2 / w
                x, y = pred['x'], pred['y']
                passes = (pred['confidence'] >= .93 and .03 <= fraction <= .12 and radius > 2
                          and x-radius > 1 and y-radius > 1 and x+radius < w-1 and y+radius < h-1
                          and not processor._is_touching_edge(pred, w, h))
                pred['passes_pipeline_filters'] = passes
                pred['width_percent'] = fraction * 100
                accepted += int(passes)
            folder = root / f'sample_{image.sample_id}'
            folder.mkdir(exist_ok=True)
            stem = f'site_{image.site_number}_stack_{image.stack_number:03d}_{mode}'
            output = folder / f'{stem}_boxes.png'
            frame = render_predictions(processor, path, preds, preprocessing=preprocessing)
            cv2.imwrite(str(output),frame)
            if annotation:
                (folder / f'{stem}_workflow.png').write_bytes(annotation)
            row['modes'][mode] = dict(detection_count=len(preds), accepted_count=accepted,
                                      predictions=preds, annotated_path=str(output.relative_to(root)))
        report.append(row)
        (root/'detections.json').write_text(json.dumps(report,indent=2))
        print(f"{index}/{len(images)} sample={image.sample_id} stack={image.stack_number} "
              f"normalize={row['normalization_triggered']} "
              + ' '.join(f"{m}={v['detection_count']} (pass {v['accepted_count']})" for m,v in row['modes'].items()),flush=True)
    sections = []
    comparison = []
    for sid in args.samples:
        sample_rows = [row for row in report if row['sample_id'] == sid]
        for mode in modes:
            best = max(sample_rows, key=lambda r: (r['modes'][mode]['accepted_count'], r['modes'][mode]['detection_count']))
            comparison.append(dict(sample_id=sid, mode=mode, best_stack=best['stack'],
                                   detections=best['modes'][mode]['detection_count'],
                                   accepted=best['modes'][mode]['accepted_count'],
                                   image=best['modes'][mode]['annotated_path']))
    (root/'comparison_summary.json').write_text(json.dumps(comparison, indent=2))
    for row in report:
        panels = ''.join(f'<figure><a href="{v["annotated_path"]}"><img src="{v["annotated_path"]}"></a>'
                         f'<figcaption>{mode}: {v["detection_count"]} detected, {v["accepted_count"]} pass</figcaption></figure>'
                         for mode,v in row['modes'].items())
        sections.append(f'<section><h2>Sample {row["sample_id"]}, site {row["site"]}, stack {row["stack"]}</h2>'
                        f'<p>Normalization triggered: {row["normalization_triggered"]}; '
                        f'bright end {row["bright_percentile"]:.0f}/{row["full_scale"]}</p><div>{panels}</div></section>')
    (root/'index.html').write_text('<!doctype html><meta charset="utf-8"><title>Droplet recognition</title>'
        '<style>body{font-family:sans-serif;background:#202020;color:white}div{display:flex}figure{flex:1;min-width:0;margin:8px}'
        'img{width:100%}section{border-bottom:1px solid #888}</style><h1>LED 5 Roboflow detections</h1>'
        '<p>Green: passes 93% confidence and 3-12% width. Orange: rejected. '
        'Boxes are Roboflow predictions, not fitted circles. Click images for full resolution. '
        'All predictions returned by the workflow are shown; its internal threshold still applies.</p>' + ''.join(sections))
    print(f'Gallery: {root / "index.html"}',flush=True)


if __name__ == '__main__':
    main()
