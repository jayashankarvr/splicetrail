"""Versioned JSON forensic report.

The report is the stable output contract for SpliceTrail: a machine-readable,
reproducible record of a match. It captures *what* was
compared (input file hashes + shapes), *how* (tool version + config), and the
*result* (localization, the recovered affine color transform, and how
significant each matched region is).

Two numbers that are easy to confuse:

* ``fit_p_value`` (per match): chi-square goodness-of-fit of one patch pair.
  It says the pair is *consistent* with a copy, not that it *is* one.
* ``log10_nfa`` (per region): log10 of the expected number of regions at least
  this good if chance matches were spread evenly over the images. Text,
  repeating patterns and blurred or smooth areas break that assumption, so
  unrelated images holding them can get a very low value too.

``result.match_found`` is true as soon as any single patch matched, which happens
with unrelated images as well. ``result.detected`` says whether a region was found.

Everything downstream - the benchmark harness, the CLI/API, third-party
integrations - should consume this schema rather than SpliceTrail's in-memory objects.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from PIL import Image

from splicetrail.images import as_rgb, rotation_tag, rotation_warning

log = logging.getLogger(__name__)

# Every output shows one of these with its result.
MATCH_CAVEAT = (
    "A match means the pixels agree, not that one was copied from the other. "
    "Unrelated images can match, even with a very low NFA, where both hold text, "
    "repeating patterns, or blurred or smooth areas. Look at both regions before "
    "concluding."
)
NO_MATCH_CAVEAT = (
    "Finding no region doesn't show that nothing was copied. Copies can be missed, "
    "more often small, flat, heavily compressed, resized or turned ones."
)
REPEATED_CAVEAT = (
    'Regions marked "not judged" hold repeated, printed or smooth content that fits '
    "another place in the matched image about as well, or a piece that was pasted "
    "there more than once. They can be copies, but their NFA doesn't show it."
)
# Follows such a region's NFA wherever that is shown.
REPEATED_LABEL = "repeated, printed or smooth content, not judged"


def result_caveats(regions: Sequence) -> List[str]:
    """What to say with these reported regions (or none)."""
    caveats = [result_caveat(bool(regions))]
    if any(r.repeated for r in regions):
        caveats.append(REPEATED_CAVEAT)
    return caveats


def result_caveat(found: bool) -> str:
    """The caveat for a result with or without reported regions."""
    return MATCH_CAVEAT if found else NO_MATCH_CAVEAT


# Bump on any breaking change to the structure below.
# 1.1: added top-level "cues" (image-level forensic signals) + result.localization.
# 2.0: match "probability" renamed "fit_p_value"; regions gain "log10_nfa" and
#      "significant"; result gains "detected"; localization covers significant
#      regions and its "detection_score" is -log10(NFA) of the best region.
# 2.1: regions gain "mirrored", "source_scale" and "rotation_degrees"; "offset" is
#      null for mirrored or rescaled regions, where no single translation maps
#      source to target (use the two bboxes). Config records the search settings.
# 2.2: image entries under "inputs" gain "hashes" (PDQ, pHash, and libpHash when
#      installed), left out when the optional hashing packages aren't there.
# 2.3: result gains "skipped_targets" ([{image_id, reason}] for indexed targets
#      that couldn't be checked: file missing, changed since indexing, or
#      unreadable) and "all_targets_checked", so "no match" can be told apart
#      from "not every target was checked".
# 2.4: added top-level "caveats" (list of strings), "candidate" per region
#      (significant, but NFA above 1e-3) and "exif_orientation" in an input entry
#      whose file has a rotation tag that wasn't applied.
# 2.5: regions gain "rival_log10_nfa" (the NFA again, against the best competing
#      place in the target; null for copy-move, which has that built in) and
#      "repeated" (significant, but not by that score). "significant",
#      "detected" and "log10_nfa" mean what they did.
SCHEMA_VERSION = "2.5"

# Config fields worth recording for reproducibility (kept deliberately small and
# forensically relevant rather than dumping the whole Config).
_REPORTED_CONFIG_FIELDS = (
    "patch_size",
    "stride",
    "entropy_threshold",
    "k_neighbors",
    "distance_threshold",
    "min_probability",
    "noise_sigma",
    "max_nfa",
    "pyramid_enabled",
    "pyramid_scales",
    "query_scales",
    "flip_invariant",
    "rotation_invariant",
    "thorough",
    "index_type",
    "ivf_nprobe",
    "coherence_enabled",
)


def region_offset(region) -> Optional[List[int]]:
    """Source-to-target translation, or None when the region isn't a plain translation.

    Mirrored and rescaled regions are clustered in the coordinates of their
    search pass, so their stored offset doesn't map original source pixels
    to the target. Their geometry is in the two bounding boxes instead.
    """
    if region.mirrored or region.source_scale != 1.0:
        return None
    return [int(region.offset[0]), int(region.offset[1])]


def sha256_file(path: str) -> Optional[str]:
    """Return the SHA-256 hex digest of a file, or None if it can't be read."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _image_hashes(image: Optional[np.ndarray]) -> Dict[str, Dict[str, Any]]:
    """Perceptual hashes of an image, for the algorithms installed here.

    Never includes photodna (that needs a licence and sends the image away).
    Returns {} when there is no image or no hashing package is installed.
    """
    if image is None:
        return {}
    from splicetrail.hashing import available_algorithms, hash_image

    out: Dict[str, Dict[str, Any]] = {}
    for name in available_algorithms():
        # A hash is a bonus; whatever goes wrong with one must not sink the report.
        try:
            hashes = hash_image(image, [name])
        except Exception as e:
            log.warning("Leaving the %s hash out of the report: %s", name, e)
            continue
        for h in hashes:
            entry: Dict[str, Any] = {"hash": h.hex}
            if h.quality is not None:
                entry["quality"] = h.quality
            out[h.algorithm] = entry
    return out


def _pixels_to_hash(path: Optional[str], image: Optional[np.ndarray]):
    """What ``splicetrail hash`` would hash for this file.

    Matching scales a 16-bit or float file by the bit depth it uses, hashing doesn't, so
    those are read again. Anything else hashes the same either way.
    """
    if path is None or image is None:
        return image
    try:
        with open(path, "rb") as f, Image.open(f) as opened:  # as in load_image
            if opened.mode.startswith(("I", "F")):
                pixels = as_rgb(opened, fit_depth=False)
                if pixels.shape[:2] == image.shape[:2]:
                    return pixels
    except Exception as e:
        log.warning("Hashing the given pixels, can't read %s again: %s", path, e)
    return image


def _file_rotation(path: Optional[str]) -> Optional[int]:
    try:
        if path is not None:
            with Image.open(path) as opened:
                return rotation_tag(opened)
    except Exception:  # not an image file, or gone; the pixels were given anyway
        pass
    return None


def _image_meta(path: Optional[str], image: Optional[np.ndarray]) -> Dict[str, Any]:
    meta: Dict[str, Any] = {"path": path, "sha256": sha256_file(path) if path else None}
    if image is not None:
        meta["height"] = int(image.shape[0])
        meta["width"] = int(image.shape[1])
    else:
        meta["height"] = None
        meta["width"] = None
    orientation = _file_rotation(path)
    if orientation is not None:
        meta["exif_orientation"] = orientation
    hashes = _image_hashes(_pixels_to_hash(path, image))
    if hashes:
        meta["hashes"] = hashes
    return meta


def _color_transform(
    M: Optional[np.ndarray], b: Optional[np.ndarray], ndigits: int = 6
) -> Optional[Dict[str, Any]]:
    """Serialize a recovered affine color transform (target = M @ source + b)."""
    if M is None or b is None:
        return None
    M = np.asarray(M, dtype=float)
    b = np.asarray(b, dtype=float)
    if M.shape != (3, 3) or b.shape != (3,):
        return None
    is_identity = bool(
        np.allclose(M, np.eye(3), atol=1e-3) and np.allclose(b, 0, atol=1e-3)
    )
    return {
        "M": np.round(M, ndigits).tolist(),
        "b": np.round(b, ndigits).tolist(),
        "is_identity": is_identity,
    }


def _match_dict(match: Any) -> Optional[Dict[str, Any]]:
    if match is None:
        return None
    return {
        "source_coord": [int(match.source_coord[0]), int(match.source_coord[1])],
        "target_coord": [int(match.target_coord[0]), int(match.target_coord[1])],
        "patch_size": int(match.patch_size),
        "fit_p_value": float(match.probability),
        "image_id": match.image_id,
        "color_transform": _color_transform(
            getattr(match, "color_M", None), getattr(match, "color_b", None)
        ),
    }


def _bbox_dict(bbox: Any) -> Dict[str, int]:
    return {
        "x": int(bbox[0]),
        "y": int(bbox[1]),
        "width": int(bbox[2]),
        "height": int(bbox[3]),
    }


def _region_color_transform(region: Any) -> Optional[Dict[str, Any]]:
    """The region's color transform: its own fit if present, else the median of its matches'."""
    if getattr(region, "color_M", None) is not None:
        return _color_transform(region.color_M, region.color_b)
    Ms = [m.color_M for m in region.matches if getattr(m, "color_M", None) is not None]
    bs = [m.color_b for m in region.matches if getattr(m, "color_b", None) is not None]
    if not Ms or not bs:
        return None
    return _color_transform(
        np.median(np.stack(Ms), axis=0), np.median(np.stack(bs), axis=0)
    )


def _best_log10_nfa(result: Any) -> Optional[float]:
    values = [r.log10_nfa for r in result.coherent_regions if r.log10_nfa is not None]
    return min(values) if values else None


def _config_dict(config: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for name in _REPORTED_CONFIG_FIELDS:
        if hasattr(config, name):
            out[name] = getattr(config, name)
    return out


def build_report(
    *,
    result: Any,
    config: Any,
    source_path: Optional[str] = None,
    source_image: Optional[np.ndarray] = None,
    target_path: Optional[str] = None,
    target_image: Optional[np.ndarray] = None,
    heatmap_path: Optional[str] = None,
    tool_version: Optional[str] = None,
    generated_at: Optional[str] = None,
    compute_cues: bool = True,
) -> Dict[str, Any]:
    """Build a forensic report dict from a MatchResult.

    Args:
        result: a ``MatchResult`` (matches, best_match, coherent_regions, stats).
        config: the engine ``Config`` used (a relevant subset is recorded).
        source_path/source_image, target_path/target_image: inputs (paths hashed).
            The arrays must be the files' own pixels when both are given: a 16-bit
            file is read again for its perceptual hashes.
        heatmap_path: path to a written heatmap artifact, if any.
        tool_version: SpliceTrail version string (defaults to the installed version).
        generated_at: ISO-8601 timestamp (defaults to now, UTC).

    Returns:
        A JSON-serializable dict conforming to ``SCHEMA_VERSION``.
    """
    if tool_version is None:
        from splicetrail import __version__ as tool_version
    if generated_at is None:
        generated_at = datetime.now(timezone.utc).isoformat()

    # Localization in source/query coordinates. The engine computes it from the
    # significant regions; for a hand-built result fall back to the largest
    # connected component of whatever matches there are.
    localization: Optional[Dict[str, Any]] = None
    if source_image is not None:
        loc = getattr(result, "localization", None)
        if loc is None:
            from splicetrail.aggregation.localize import localize_region

            coherent = [m for r in result.coherent_regions for m in r.matches]
            shape = (int(source_image.shape[0]), int(source_image.shape[1]))
            loc = localize_region(coherent or result.matches, shape)
        best_nfa = _best_log10_nfa(result)
        localization = {
            "bbox": _bbox_dict(loc.bbox),
            "area_px": loc.area,
            "area_fraction": round(loc.area_fraction, 6),
            "detection_score": None if best_nfa is None else round(-best_nfa, 4),
        }

    # Image-level forensic cues, independent of the match. Computed on the source
    # (suspected tampered) image. Currently: resize/resampling inconsistency.
    # Opt-out via compute_cues=False (it does a per-window resample round trip).
    cues: Optional[Dict[str, Any]] = None
    if compute_cues and source_image is not None:
        from splicetrail.scale import scale_inconsistency

        si = scale_inconsistency(source_image)
        cues = {
            "scale_inconsistency": {
                "score": round(si.score, 6),
                "min_native_fraction": round(si.min_fraction, 4),
                "median_native_fraction": round(si.median_fraction, 4),
                "anomaly_bbox": {
                    "x": si.anomaly_bbox[0],
                    "y": si.anomaly_bbox[1],
                    "width": si.anomaly_bbox[2],
                    "height": si.anomaly_bbox[3],
                },
            }
        }

    regions: List[Dict[str, Any]] = []
    for region in result.coherent_regions:
        regions.append(
            {
                "offset": region_offset(region),
                "num_matches": len(region.matches),
                "confidence": float(region.confidence),
                "source_bbox": _bbox_dict(region.source_bbox),
                "target_bbox": _bbox_dict(region.target_bbox),
                "color_transform": _region_color_transform(region),
                "log10_nfa": (
                    None
                    if region.log10_nfa is None
                    else round(float(region.log10_nfa), 4)
                ),
                "significant": bool(region.significant),
                "candidate": bool(region.candidate),
                "rival_log10_nfa": (
                    None
                    if region.rival_log10_nfa is None
                    else round(float(region.rival_log10_nfa), 4)
                ),
                "repeated": bool(region.repeated),
                "mirrored": bool(region.mirrored),
                "source_scale": float(region.source_scale),
                "rotation_degrees": round(float(np.degrees(region.rotation)), 2),
            }
        )

    skipped = list(result.stats.get("skipped_targets", []))
    significant = [r for r in result.coherent_regions if r.significant]
    detected = bool(significant)
    inputs = {
        "source": _image_meta(source_path, source_image),
        "target": _image_meta(target_path, target_image),
    }
    caveats = result_caveats(significant)
    turned = [str(m["path"]) for m in inputs.values() if "exif_orientation" in m]
    if turned:
        caveats.append(rotation_warning(list(dict.fromkeys(turned))))
    return {
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": "splicetrail", "version": tool_version},
        "generated_at": generated_at,
        "inputs": inputs,
        "config": _config_dict(config),
        "caveats": caveats,
        "result": {
            # Any patch match at all, also between unrelated images; "detected"
            # is the one that says a region was found.
            "match_found": result.best_match is not None,
            "detected": detected,
            "num_matches": len(result.matches),
            "num_coherent_regions": len(result.coherent_regions),
            "localization": localization,
            "best_match": _match_dict(result.best_match),
            "coherent_regions": regions,
            "all_targets_checked": not skipped,
            "skipped_targets": skipped,
            "stats": dict(result.stats),
        },
        "cues": cues,
        "artifacts": {"heatmap": heatmap_path},
    }


def _json_default(o: Any) -> Any:
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def to_json(report: Dict[str, Any], indent: int = 2) -> str:
    """Serialize a report dict to a JSON string."""
    return json.dumps(report, indent=indent, default=_json_default)


def write_report(report: Dict[str, Any], path: str) -> None:
    """Write a report dict to a JSON file."""
    with open(path, "w") as f:
        f.write(to_json(report))
