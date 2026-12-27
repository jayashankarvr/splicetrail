"""Benchmark runner: load a dataset, run detectors, report numbers.

Runs SpliceTrail against the baselines to see where it actually stands. Any change
to matching defaults should be checked here.

Usage:
    python -m splicetrail.bench.runner --n 40 --grade 0.15
    python -m splicetrail.bench.runner --dataset photos --n 60 --negatives 60 --calibrate
    python -m splicetrail.bench.runner --dataset lookalikes --n 20 --negatives 20 --no-baselines
    python -m splicetrail.bench.runner --dataset casia2 --n 300 --negatives 300 --calibrate --json out.json
    python -m splicetrail.bench.runner --dataset casia2 --n 40 --negatives 40 --query-scales 1.0 0.75 0.5
    python -m splicetrail.bench.runner --dataset photos --n 20 --negatives 20 --thorough
"""

from __future__ import annotations

import argparse
import json
import time
from typing import Dict, List, Optional, Sequence

from splicetrail.bench import calibration
from splicetrail.bench.baselines import Detector, RootSiftRansacDetector
from splicetrail.bench.datasets import load, split_labels
from splicetrail.bench.metrics import aggregate, detection_auc, localization_scores
from splicetrail.bench.synthetic import make_negative_pair, make_recolored_splice


def build_samples(
    n: int,
    image_size: int,
    fragment_size: int,
    color_grade_strength: float,
    jpeg_quality=None,
    negatives: int = 0,
):
    """Synthetic positives and negatives (kept for existing callers)."""
    positives = [
        make_recolored_splice(
            seed=i,
            image_size=image_size,
            fragment_size=fragment_size,
            color_grade_strength=color_grade_strength,
            jpeg_quality=jpeg_quality,
        )
        for i in range(n)
    ]
    negs = [
        make_negative_pair(seed=10_000 + i, image_size=image_size)
        for i in range(negatives)
    ]
    return positives, negs


def evaluate(detector: Detector, positives: Sequence, negatives: Sequence) -> Dict:
    """Run one detector over positives (localization) + all samples (detection)."""
    loc_scores: List[Dict[str, float]] = []
    det_scores: List[float] = []
    det_labels: List[int] = []

    t0 = time.perf_counter()
    for s in positives:
        mask, score = detector.detect(s.donor, s.tampered)
        loc_scores.append(localization_scores(mask, s.mask))
        det_scores.append(score)
        det_labels.append(1)
    for s in negatives:
        _, score = detector.detect(s.donor, s.tampered)
        det_scores.append(score)
        det_labels.append(0)
    elapsed = time.perf_counter() - t0

    n_imgs = len(positives) + len(negatives)
    out = aggregate(loc_scores)
    out["det_auc"] = (
        detection_auc(det_scores, det_labels) if negatives else float("nan")
    )
    out["sec_per_image"] = elapsed / max(n_imgs, 1)
    return out


def run(
    n: int = 40,
    image_size: int = 96,
    fragment_size: int = 24,
    color_grade_strength: float = 0.15,
    jpeg_quality=None,
    negatives: int = 0,
    detectors: Optional[Sequence[Detector]] = None,
) -> Dict[str, Dict]:
    """Synthetic benchmark across detectors (SpliceTrail + RootSIFT by default)."""
    from splicetrail.bench.baselines import SpliceTrailDetector

    if detectors is None:
        detectors = [SpliceTrailDetector(), RootSiftRansacDetector()]
    positives, negs = build_samples(
        n, image_size, fragment_size, color_grade_strength, jpeg_quality, negatives
    )
    return {d.name: evaluate(d, positives, negs) for d in detectors}


def _format_table(results: Dict[str, Dict]) -> str:
    cols = ["iou", "f1", "precision", "recall", "mcc", "det_auc", "sec_per_image"]
    width = max(len(n) for n in results) + 2
    # Wider than the longest column name, so neighbouring names never touch.
    col = max(len(c) for c in cols) + 2
    header = "detector".ljust(width) + "".join(c.rjust(col) for c in cols)
    lines = [header, "-" * len(header)]
    for name, r in results.items():
        row = name.ljust(width) + "".join(
            f"{r.get(c, float('nan')):{col}.4f}" for c in cols
        )
        lines.append(row)
    return "\n".join(lines)


def _dataset_kwargs(args) -> Dict:
    copy_move = args.task == "copymove"
    if args.dataset == "synthetic":
        return dict(
            n=args.n,
            negatives=args.negatives,
            image_size=args.image_size,
            fragment_size=args.fragment_size,
            color_grade_strength=args.grade,
            jpeg_quality=args.jpeg,
            seed=args.seed,
            tone_curve_strength=args.curve,
            copy_move=copy_move,
        )
    if args.dataset == "photos":
        geometry = dict(rotation=args.rotation, flip=args.flip)
        if copy_move:
            return dict(
                n=args.n,
                negatives=args.negatives,
                color_grade_strength=args.grade,
                jpeg_quality=args.jpeg,
                seed=args.seed,
                copy_move=True,
                **geometry,
            )
        return dict(
            n=args.n,
            negatives=args.negatives,
            color_grade_strength=args.grade,
            jpeg_quality=args.jpeg,
            seed=args.seed,
            tone_curve_strength=args.curve,
            **geometry,
        )
    if args.dataset == "lookalikes":  # n and negatives count per family
        return dict(
            n=args.n, negatives=args.negatives, jpeg_quality=args.jpeg, seed=args.seed
        )
    if args.dataset == "coverage":  # copy-move by nature
        return dict(root=args.root, n=args.n, negatives=args.negatives, seed=args.seed)
    if args.dataset == "comofod":
        return dict(
            root=args.root,
            n=args.n,
            negatives=args.negatives,
            seed=args.seed,
            category=args.category,
        )
    if args.dataset == "casia2":
        return dict(
            root=args.root,
            n=args.n,
            negatives=args.negatives,
            seed=args.seed,
            copy_move=copy_move,
        )
    return dict(path=args.root)


def _engine_config(args):
    """The engine settings the command line asks for (defaults otherwise)."""
    from splicetrail.engine import Config

    kwargs: Dict = {}
    if args.thorough:
        kwargs["thorough"] = True
    if args.query_scales:
        kwargs["query_scales"] = list(args.query_scales)
    return Config(**kwargs)


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="python -m splicetrail.bench.runner",
        description="SpliceTrail benchmark runner",
    )
    p.add_argument(
        "--dataset",
        default="synthetic",
        choices=[
            "synthetic",
            "photos",
            "lookalikes",
            "casia2",
            "coverage",
            "comofod",
            "manifest",
        ],
    )
    p.add_argument(
        "--task",
        default="splice",
        choices=["splice", "copymove"],
        help="splice: donor image given; copymove: find duplicates within one image",
    )
    p.add_argument(
        "--root",
        default=None,
        help="dataset folder (casia2, coverage, comofod) or manifest CSV path",
    )
    p.add_argument(
        "--category",
        default=None,
        choices=["translation", "rotation", "scaling"],
        help="comofod only: one kind of copy-move",
    )
    p.add_argument(
        "--n",
        type=int,
        default=40,
        help="number of positive (spliced) samples (lookalikes: per family)",
    )
    p.add_argument(
        "--negatives",
        type=int,
        default=20,
        help="number of negative (unrelated) pairs (lookalikes: per family)",
    )
    p.add_argument("--image-size", type=int, default=96, help="synthetic only")
    p.add_argument("--fragment-size", type=int, default=24, help="synthetic only")
    p.add_argument(
        "--grade",
        type=float,
        default=0.15,
        help="color-grade strength (generated datasets)",
    )
    p.add_argument(
        "--jpeg",
        type=int,
        default=None,
        help="JPEG quality for the tampered image (generated datasets; lookalikes: both)",
    )
    p.add_argument(
        "--curve",
        type=float,
        default=0.0,
        help="tone-curve (per-channel gamma) strength (generated datasets)",
    )
    p.add_argument(
        "--rotation",
        type=float,
        default=0.0,
        help="max rotation of the copied fragment, degrees (photos)",
    )
    p.add_argument(
        "--flip", action="store_true", help="mirror half the copied fragments (photos)"
    )
    p.add_argument("--seed", type=int, default=0)
    p.add_argument(
        "--query-scales",
        type=float,
        nargs="+",
        default=None,
        metavar="SCALE",
        help="also search the questioned image at these scales, e.g. 1.0 0.75 0.5 "
        "(Config.query_scales; for copies enlarged before pasting)",
    )
    p.add_argument(
        "--thorough",
        action="store_true",
        help="Config(thorough=True): also mirrored, enlarged and rotated copies",
    )
    p.add_argument(
        "--calibrate",
        action="store_true",
        help="also report false regions per pair vs NFA threshold",
    )
    p.add_argument(
        "--no-baselines", action="store_true", help="skip the RootSIFT baseline"
    )
    p.add_argument("--json", default=None, help="write all numbers to this file")
    args = p.parse_args(argv)
    if args.dataset == "lookalikes" and args.task == "copymove":
        p.error("lookalikes has no copy-move variant")
    try:
        config = _engine_config(args)
    except ValueError as e:  # ConfigurationError, e.g. a query scale above 1
        p.error(str(e))

    samples = load(args.dataset, **_dataset_kwargs(args))
    if not samples:
        raise SystemExit(f"no samples loaded from {args.dataset}")
    positives, negatives = split_labels(samples)

    records = calibration.score_samples(samples, config=config, progress=True)
    results = {"splicetrail": calibration.summary(records)}
    if not args.no_baselines and all(
        s.donor is not None for s in samples
    ):  # the baselines need a donor
        results["rootsift+ransac"] = evaluate(
            RootSiftRansacDetector(), positives, negatives
        )

    task = "copymove" if all(x.donor is None for x in samples) else "splice"
    grade = "none" if args.dataset == "lookalikes" else args.grade
    print(
        f"\nSpliceTrail benchmark | {args.dataset} {task} | {len(positives)} pos + {len(negatives)} neg | "
        f"grade={grade} jpeg={args.jpeg} thorough={args.thorough} "
        f"query_scales={config.query_scales}\n"
    )
    print(_format_table(results))

    report = {"dataset": args.dataset, "args": vars(args), "results": results}
    if args.dataset == "lookalikes":
        families = calibration.family_table(samples, records)
        print("\nPer family, regions with NFA < 10^-3:\n")
        print(calibration.format_family_table(families))
        report["families"] = families
    if args.calibrate:
        rows = calibration.calibration_table(records)
        print("\nNFA calibration (false regions per pair should stay <= epsilon):\n")
        print(calibration.format_table(rows))
        report["calibration"] = rows

    if args.json:
        with open(args.json, "w") as f:
            json.dump(report, f, indent=2, default=float)
        print(f"\nWrote {args.json}")
    return report


if __name__ == "__main__":
    main()
