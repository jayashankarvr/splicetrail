"""Main forensics engine that orchestrates the full pipeline.

Pipeline for ``match``:

1. Extract source patches and describe them by their normalized luminance
   pattern (``LuminanceDescriptor``).
2. Batched exact k-NN search against every indexed target patch.
3. Cheap per-patch check: fit grey-level gain and offset to each candidate pair
   and keep those whose residual passes a chi-square test.
4. Cluster surviving matches by translation (per target image and scale).
5. For each cluster fit *one* 3x3 color transform over all of its pixels, keep
   the patches whose luminance agrees with it, and score the region with an
   a-contrario NFA.

Step 5 is where the decision is made. A single patch says little on its own;
a single transform shared by dozens of neighbouring patches at one offset is
hard to get by accident, and the NFA estimates how hard, except where content
repeats (see ``splicetrail.verification.nfa``). Residuals are tested on
luminance because JPEG keeps it at full resolution while subsampling color.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import math
import os
import struct
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

import numpy as np
from PIL import Image
from scipy import ndimage

from splicetrail.aggregation.heatmap import Match, MatchList, SpatialAggregator
from splicetrail.aggregation.localize import Localization, localize_region, mask_to_bbox
from splicetrail.descriptors.core import LUMA, LuminanceDescriptor, luminance
from splicetrail.exceptions import (
    ConfigurationError,
    ImageSizeError,
    IndexStoreError,
    InvalidImageError,
    TargetExistsError,
)
from splicetrail.extraction.patches import PatchExtractor, max_entropy
from splicetrail.extraction.orientation import (
    RingDescriptor,
    relative_angles,
    ring_footprint,
    ring_samples,
)
from splicetrail.extraction.pyramid import ImagePyramid
from splicetrail.images import as_rgb, load_image as load_image
from splicetrail.jpeg import quantization_sigma
from splicetrail.logging_config import get_logger
from splicetrail.report import sha256_file
from splicetrail.search.index import ANNIndex
from splicetrail.verification.affine import AffineVerifier, fit_gain_offset_batch
from splicetrail.verification.coherence import (
    CoherentRegion,
    cluster_offsets,
    find_rigid_regions,
    make_region,
    rotate_points,
)
from splicetrail.verification.nfa import log10_nfa, overlap_factor
from splicetrail.verification.probability import ProbabilityModel

logger = get_logger("engine")

# Regions are verified biggest-first; past this many, the rest are tiny clusters
# that couldn't reach significance anyway.
_MAX_REGIONS = 100
# Channel values within one 8-bit level of either end count as clipped.
_CLIP_LOW, _CLIP_HIGH = 1.0 / 255, 254.0 / 255
# Pixel pairs used for one region-level color fit. Plenty for 12 parameters.
_MAX_FIT_PIXELS = 20000
_FIT_CHUNK = 20000
# 2: each target row gains the SHA-256 of its image file (null when it had none).
_BUNDLE_VERSION = 2
_READABLE_BUNDLE_VERSIONS = (1, 2)
# Rotation-invariant mode: matches within this angle of a region's rotation agree.
_ANGLE_TOLERANCE = float(np.radians(15))


def _env_int(
    key: str, default: int, min_val: Optional[int] = None, max_val: Optional[int] = None
) -> int:
    """
    Get integer from environment variable with validation.

    Args:
        key: Environment variable name
        default: Default value if not set
        min_val: Optional minimum allowed value
        max_val: Optional maximum allowed value

    Returns:
        Validated integer value

    Raises:
        ConfigurationError: If value is invalid or out of range
    """
    val_str = os.environ.get(key)
    if val_str is None:
        return default

    try:
        val = int(val_str)
    except (ValueError, TypeError) as e:
        raise ConfigurationError(
            f"Invalid integer value for {key}='{val_str}'. "
            f"Expected integer, got: {type(val_str).__name__}. "
            f"Example: {key}={default}"
        ) from e

    if min_val is not None and val < min_val:
        raise ConfigurationError(
            f"Value for {key}={val} is below minimum allowed value {min_val}. "
            f"Please set {key} >= {min_val}"
        )

    if max_val is not None and val > max_val:
        raise ConfigurationError(
            f"Value for {key}={val} exceeds maximum allowed value {max_val}. "
            f"Please set {key} <= {max_val}"
        )

    return val


def _env_float(
    key: str,
    default: float,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
) -> float:
    """
    Get float from environment variable with validation.

    Args:
        key: Environment variable name
        default: Default value if not set
        min_val: Optional minimum allowed value
        max_val: Optional maximum allowed value

    Returns:
        Validated float value

    Raises:
        ConfigurationError: If value is invalid or out of range
    """
    val_str = os.environ.get(key)
    if val_str is None:
        return default

    try:
        val = float(val_str)
    except (ValueError, TypeError) as e:
        raise ConfigurationError(
            f"Invalid float value for {key}='{val_str}'. "
            f"Expected number, got: {type(val_str).__name__}. "
            f"Example: {key}={default}"
        ) from e

    # float() accepts "nan" and "inf", which slip past the range checks below.
    if not math.isfinite(val):
        raise ConfigurationError(
            f"Value for {key}='{val_str}' must be a finite number. Example: {key}={default}"
        )

    if min_val is not None and val < min_val:
        raise ConfigurationError(
            f"Value for {key}={val} is below minimum allowed value {min_val}. "
            f"Please set {key} >= {min_val}"
        )

    if max_val is not None and val > max_val:
        raise ConfigurationError(
            f"Value for {key}={val} exceeds maximum allowed value {max_val}. "
            f"Please set {key} <= {max_val}"
        )

    return val


def _env_bool(key: str, default: bool) -> bool:
    """
    Get boolean from environment variable with validation.

    Args:
        key: Environment variable name
        default: Default value if not set

    Returns:
        Boolean value

    Raises:
        ConfigurationError: If value is invalid
    """
    val = os.environ.get(key)
    if val is None:
        return default

    val_lower = val.lower()
    if val_lower in ("true", "1", "yes", "on"):
        return True
    elif val_lower in ("false", "0", "no", "off"):
        return False
    else:
        raise ConfigurationError(
            f"Invalid boolean value for {key}='{val}'. "
            f"Expected one of: true/false, 1/0, yes/no, on/off (case-insensitive). "
            f"Example: {key}=true"
        )


def _env_optional_float(key: str, min_val: Optional[float] = None) -> Optional[float]:
    """Float from the environment, or None when the variable is unset or empty."""
    if not os.environ.get(key):
        return None
    return _env_float(key, 0.0, min_val=min_val)


@dataclass
class Config:
    """
    Configuration for the forensics engine.

    Every field can be set through an environment variable with the SPLICETRAIL_
    prefix (SPLICETRAIL_PATCH_SIZE, SPLICETRAIL_K_NEIGHBORS, SPLICETRAIL_MAX_NFA, ...).
    """

    patch_size: int = field(
        default_factory=lambda: _env_int(
            "SPLICETRAIL_PATCH_SIZE", 5, min_val=3, max_val=16
        )
    )
    # Step between the questioned image's patches; larger is faster. Targets are
    # always indexed at every pixel, or only copies whose shift is a multiple of
    # the step would line up with them.
    stride: int = field(
        default_factory=lambda: _env_int("SPLICETRAIL_STRIDE", 1, min_val=1)
    )
    # Optional grey-level entropy floor in bits. Flat patches are always dropped by
    # the descriptor, so this is only for pruning weakly textured ones.
    entropy_threshold: Optional[float] = field(
        default_factory=lambda: _env_optional_float(
            "SPLICETRAIL_ENTROPY_THRESHOLD", min_val=0.0
        )
    )
    k_neighbors: int = field(
        default_factory=lambda: _env_int("SPLICETRAIL_K_NEIGHBORS", 8, min_val=1)
    )
    # Squared L2 distance between descriptors (normalized luminance patterns)
    # for a candidate match.
    distance_threshold: float = field(
        default_factory=lambda: _env_float(
            "SPLICETRAIL_DISTANCE_THRESHOLD", 0.5, min_val=0.0
        )
    )
    # Per-patch chi-square p-value floor; the cheap pre-filter, not the decision.
    min_probability: float = field(
        default_factory=lambda: _env_float(
            "SPLICETRAIL_MIN_PROBABILITY", 0.01, min_val=0.0, max_val=1.0
        )
    )
    noise_sigma: float = field(
        default_factory=lambda: _env_float("SPLICETRAIL_NOISE_SIGMA", 0.02, min_val=0.0)
    )
    smoothing_sigma: float = field(
        default_factory=lambda: _env_float(
            "SPLICETRAIL_SMOOTHING_SIGMA", 2.0, min_val=0.0
        )
    )
    # Region clustering and significance
    coherence_enabled: bool = field(
        default_factory=lambda: _env_bool("SPLICETRAIL_COHERENCE_ENABLED", True)
    )
    coherence_offset_tolerance: int = field(
        default_factory=lambda: _env_int(
            "SPLICETRAIL_COHERENCE_OFFSET_TOLERANCE", 2, min_val=0
        )
    )
    coherence_min_cluster: int = field(
        default_factory=lambda: _env_int(
            "SPLICETRAIL_COHERENCE_MIN_CLUSTER", 3, min_val=2
        )
    )
    # A region is reported as significant when its NFA is below this.
    max_nfa: float = field(
        default_factory=lambda: _env_float("SPLICETRAIL_MAX_NFA", 1.0, min_val=0.0)
    )
    # Descriptor index: "flat" (exact) or "ivfpq" (compressed and much faster
    # on large collections; approximate candidates, still verified on pixels).
    index_type: str = field(
        default_factory=lambda: os.environ.get("SPLICETRAIL_INDEX_TYPE", "ivfpq")
    )
    ivf_nprobe: int = field(
        default_factory=lambda: _env_int("SPLICETRAIL_IVF_NPROBE", 16, min_val=1)
    )
    # ivfpq trains once this many patches are indexed; until then search is exact.
    ivf_train_size: int = field(
        default_factory=lambda: _env_int(
            "SPLICETRAIL_IVF_TRAIN_SIZE", 50_000, min_val=1000
        )
    )
    # Match copies at any rotation: patches are compared as rings around their
    # centres (splicetrail.extraction.orientation) and regions are rigid transforms
    # instead of translations.
    rotation_invariant: bool = field(
        default_factory=lambda: _env_bool("SPLICETRAIL_ROTATION_INVARIANT", False)
    )
    # Also search the mirrored source, so horizontally flipped copies are found
    # (vertical flips too, together with rotation_invariant). Doubles the time;
    # on with thorough.
    flip_invariant: bool = field(
        default_factory=lambda: _env_bool("SPLICETRAIL_FLIP_INVARIANT", False)
    )
    # Check every kind of copy SpliceTrail knows, not just the common ones (copied or
    # cropped, recolored, recompressed, shrunk): also mirrored and enlarged
    # copies, and a second, rotation-invariant search for rotated ones (in
    # cross-image search; not rotation combined with a scale change). Turns
    # flip_invariant on and widens query_scales. About 9x slower and twice the
    # memory; region NFAs are multiplied by the number of searches combined.
    thorough: bool = field(
        default_factory=lambda: _env_bool("SPLICETRAIL_THOROUGH", False)
    )
    # Also search the questioned image shrunk to these scales, for copies that
    # were enlarged before pasting (the pyramid covers shrunk ones).
    query_scales: List[float] = field(default_factory=lambda: [1.0])
    # Multi-scale pyramid (targets only)
    pyramid_enabled: bool = field(
        default_factory=lambda: _env_bool("SPLICETRAIL_PYRAMID_ENABLED", True)
    )
    pyramid_scales: List[float] = field(default_factory=lambda: [1.0, 0.75, 0.5])
    pyramid_min_size: int = field(
        default_factory=lambda: _env_int("SPLICETRAIL_PYRAMID_MIN_SIZE", 16, min_val=3)
    )
    # Memory management: least recently indexed targets are evicted past this.
    max_targets: Optional[int] = field(
        default_factory=lambda: (
            _env_int("SPLICETRAIL_MAX_TARGETS", 1000, min_val=1)
            if os.environ.get("SPLICETRAIL_MAX_TARGETS")
            else None
        )
    )

    def __post_init__(self):
        # First, because NaN passes every comparison below and infinity passes
        # the minimum-only ones. No field is meant to take either.
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            for item in value if isinstance(value, (list, tuple)) else [value]:
                if isinstance(item, (float, np.floating)) and not math.isfinite(item):
                    raise ConfigurationError(
                        f"{f.name} must be a finite number, got {value}"
                    )
        if not (3 <= self.patch_size <= 16):
            raise ConfigurationError(
                f"patch_size must be between 3 and 16, got {self.patch_size}"
            )
        if self.stride < 1:
            raise ConfigurationError(f"stride must be >= 1, got {self.stride}")
        if self.k_neighbors < 1:
            raise ConfigurationError(
                f"k_neighbors must be >= 1, got {self.k_neighbors}"
            )
        if not 0 <= self.min_probability <= 1:
            raise ConfigurationError(
                f"min_probability must be 0-1, got {self.min_probability}"
            )
        if self.noise_sigma <= 0:
            raise ConfigurationError(f"noise_sigma must be > 0, got {self.noise_sigma}")
        if self.max_nfa <= 0:
            raise ConfigurationError(f"max_nfa must be > 0, got {self.max_nfa}")
        if self.entropy_threshold is not None:
            ceiling = max_entropy(self.patch_size)
            if not 0 <= self.entropy_threshold < ceiling:
                raise ConfigurationError(
                    f"entropy_threshold must be in [0, {ceiling:.2f}) for {self.patch_size}x{self.patch_size} "
                    f"patches, got {self.entropy_threshold} (nothing would pass)"
                )
        if self.coherence_offset_tolerance < 0:
            raise ConfigurationError(
                f"coherence_offset_tolerance must be >= 0, got {self.coherence_offset_tolerance}"
            )
        if self.coherence_min_cluster < 2:
            raise ConfigurationError(
                f"coherence_min_cluster must be >= 2, got {self.coherence_min_cluster}"
            )
        if self.pyramid_enabled:
            if not self.pyramid_scales:
                raise ConfigurationError(
                    "pyramid_scales must not be empty when pyramid_enabled"
                )
            if not all(scale > 0 for scale in self.pyramid_scales):
                raise ConfigurationError(
                    f"All pyramid_scales must be > 0, got {self.pyramid_scales}"
                )
            if 1.0 not in self.pyramid_scales:
                raise ConfigurationError(
                    f"pyramid_scales must include 1.0 (original scale), got {self.pyramid_scales}"
                )
        if self.index_type not in ("flat", "ivfpq"):
            raise ConfigurationError(
                f"index_type must be 'flat' or 'ivfpq', got {self.index_type!r}"
            )
        if (
            not self.query_scales
            or not all(0 < q <= 1 for q in self.query_scales)
            or 1.0 not in self.query_scales
        ):
            raise ConfigurationError(
                f"query_scales must be in (0, 1] and include 1.0, got {self.query_scales}"
            )
        if self.rotation_invariant and self.pyramid_enabled:
            # The pyramid is on by default, so asking for rotation alone lands here.
            logger.warning(
                "rotation_invariant doesn't support the pyramid yet; indexing targets at full size only"
            )
            self.pyramid_enabled = False
        if self.max_targets is not None and self.max_targets < 1:
            raise ConfigurationError(
                f"max_targets must be >= 1 or None, got {self.max_targets}"
            )
        if self.thorough:
            self.flip_invariant = True
            if self.query_scales == [1.0]:
                self.query_scales = [1.0, 0.75, 0.5]

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], **overrides) -> "Config":
        known = {f.name for f in dataclasses.fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        values.update(overrides)
        return cls(**values)


@dataclass
class MatchResult:
    """Result from matching source against indexed targets."""

    matches: Sequence[Match]  # a MatchList: list-like, objects made on access
    best_match: Optional[Match]
    heatmap: Optional[np.ndarray]
    coherent_regions: List[CoherentRegion]
    stats: Dict[str, Any]
    # Footprint of the significant regions in source coordinates.
    localization: Optional[Localization] = None

    @property
    def significant_regions(self) -> List[CoherentRegion]:
        return [r for r in self.coherent_regions if r.significant]


@dataclass
class _Target:
    """What we keep per indexed image: its pixels, and where each indexed patch sits.

    Patches are cut from ``levels`` when needed rather than stored: a patch
    per pixel costs ~25x the image itself. ``levels`` may be dropped and
    reloaded from ``path``. Row i of the per-patch arrays is index entry i.
    """

    shape: Tuple[int, int]
    path: Optional[str]
    levels: Optional[Dict[float, np.ndarray]] = (
        None  # scale -> uint8 (h, w, 3) image at that scale
    )
    coords: Optional[np.ndarray] = None  # (N, 2) full-resolution (x, y)
    level_coords: Optional[np.ndarray] = None  # (N, 2) (x, y) in its pyramid level
    scales: Optional[np.ndarray] = None  # (N,) pyramid scale of each patch
    jpeg_sigma: float = 0.0  # rounding-error std of the file it came from
    ring_planes: Optional[Tuple[np.ndarray, ...]] = (
        None  # rotation mode: float32 colour planes, made once
    )
    # SHA-256 of the file at ``path`` when indexed; None for in-memory targets
    # and for bundles written before hashes were stored.
    sha256: Optional[str] = None
    # Why the file at ``path`` couldn't be used, and which state of it that was.
    failure: Optional[Tuple[Tuple, str]] = None


@dataclass
class _Candidates:
    """Verified per-patch matches, as parallel arrays (one row per match); ``matches[i]`` is row i."""

    src_idx: np.ndarray
    tgt_idx: np.ndarray
    prob: np.ndarray  # per-patch fit p-value
    offsets: np.ndarray  # (N, 2) target - source, at the target's pyramid level
    groups: np.ndarray  # one id per (target image, pyramid scale)
    image_ids: np.ndarray  # target image id per row (object array)
    matches: MatchList


class ForensicsEngine:
    """
    Main SpliceTrail engine for image fragment forensics.

    Usage:
        engine = ForensicsEngine()
        engine.index_target(target_image, "target_id")
        result = engine.match(source_image)
        for region in result.significant_regions:
            print(region.image_id, region.offset, region.log10_nfa)
    """

    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config()
        self.extractor = PatchExtractor(
            size=self.config.patch_size,
            stride=self.config.stride,
            entropy_threshold=self.config.entropy_threshold,
        )
        self._index_extractor = PatchExtractor(
            size=self.config.patch_size,
            stride=1,
            entropy_threshold=self.config.entropy_threshold,
        )
        # Rotation mode describes rings around each patch centre instead of the
        # square (splicetrail.extraction.orientation).
        self.descriptor = (
            RingDescriptor(self.config.patch_size)
            if self.config.rotation_invariant
            else LuminanceDescriptor(self.config.patch_size)
        )
        self.index = ANNIndex(
            dim=self.descriptor.dim,
            kind=self.config.index_type,
            train_size=self.config.ivf_train_size,
            nprobe=self.config.ivf_nprobe,
        )
        self.verifier = AffineVerifier(noise_sigma=self.config.noise_sigma)
        self.aggregator = SpatialAggregator(smoothing_sigma=self.config.smoothing_sigma)
        self.pyramid: Optional[ImagePyramid] = None
        if self.config.pyramid_enabled:
            self.pyramid = ImagePyramid(
                scales=self.config.pyramid_scales,
                min_size=self.config.pyramid_min_size,
            )
        self._targets: "OrderedDict[str, _Target]" = OrderedDict()
        # Ids the last index_target call evicted to stay under max_targets.
        self.last_evicted: List[str] = []
        self._load_lock = threading.Lock()
        # Legacy targets (no stored hash) already warned about, to warn once each.
        self._unhashed_warned: set = set()
        # thorough: rotated copies need their own index (ring descriptors), so a
        # second engine in rotation mode searches alongside this one.
        self._rotated: Optional["ForensicsEngine"] = None
        if self.config.thorough and not self.config.rotation_invariant:
            self._rotated = ForensicsEngine(
                dataclasses.replace(
                    self.config,
                    thorough=False,
                    rotation_invariant=True,
                    pyramid_enabled=False,
                    flip_invariant=True,
                    query_scales=[1.0],
                )
            )
            # One warning per legacy target, not one per engine.
            self._rotated._unhashed_warned = self._unhashed_warned
        # Set only on the private engine match_self builds: search the image
        # against itself, ignoring offsets shorter than this.
        self._self_min_offset: Optional[int] = None

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    def index_target(
        self,
        image: np.ndarray,
        image_id: str,
        image_path: Optional[str] = None,
        jpeg_sigma: Optional[float] = None,
    ) -> int:
        """
        Index a target image for later matching.

        Args:
            image: RGB image as numpy array
            image_id: Unique identifier for this image
            image_path: Optional file path; lets a saved index reload the
                image's patches later instead of keeping them in the bundle
            jpeg_sigma: the image's JPEG rounding error (``splicetrail.jpeg``); read
                from ``image_path`` when not given

        Returns:
            Number of patches indexed (flat patches are skipped)

        Raises:
            TargetExistsError: if ``image_id`` is already indexed

        Targets evicted to stay under ``max_targets`` are listed in
        ``last_evicted`` afterwards.
        """
        self.last_evicted = []
        if image_id in self._targets:
            raise TargetExistsError(f"Target '{image_id}' is already indexed")
        image = self._normalize_image(image)
        target, descriptors = self._describe_target(image)
        if jpeg_sigma is None:
            jpeg_sigma = (quantization_sigma(image_path) if image_path else None) or 0.0
        target.path, target.jpeg_sigma = image_path, float(jpeg_sigma)
        # Reloading re-reads pixels from the file and pairs them with these
        # descriptors, so record what the file was to catch it changing.
        target.sha256 = sha256_file(image_path) if image_path else None
        # Evict only once the new target is ready, so a failure above costs nothing.
        self.last_evicted = self._evict_lru_if_needed()
        try:
            self.index.add(image_id, descriptors)
        except BaseException:
            # Training can run out of memory with the vectors already in, and the
            # id would be taken by a target that doesn't exist.
            self.index.remove(image_id)
            raise
        self._targets[image_id] = target
        if self._rotated is not None:
            try:
                self._rotated.index_target(
                    image, image_id, image_path=image_path, jpeg_sigma=jpeg_sigma
                )
            except Exception:
                self.remove_target(image_id)  # keep the two indexes in step
                raise
        return len(descriptors)

    def _describe_target(self, image: np.ndarray) -> Tuple[_Target, np.ndarray]:
        """A target record (pixels + patch positions) and its descriptors, flat patches removed."""
        shape = (int(image.shape[0]), int(image.shape[1]))
        if self.pyramid is not None:
            # Keyed by float32 scale, the dtype the per-patch scales are stored in.
            levels = {
                float(np.float32(lvl.scale)): lvl.image
                for lvl in self.pyramid.build(image)
            }
            pyr = self.pyramid.extract_patches(image, self._index_extractor)
            descriptors, keep = self.descriptor.compute_batch(pyr.patches)
            target = _Target(
                shape=shape,
                path=None,
                levels={s: _to_uint8(img) for s, img in levels.items()},
                coords=pyr.original_coords[keep],
                level_coords=pyr.coords[keep],
                scales=pyr.scales[keep],
            )
            return target, descriptors[keep]
        _, coords, descriptors = self._extract(image, self._index_extractor)
        target = _Target(
            shape=shape,
            path=None,
            levels={1.0: _to_uint8(image)},
            coords=coords,
            level_coords=coords,
            scales=np.ones(len(coords), dtype=np.float32),
        )
        return target, descriptors

    def _target_patches(
        self, target: _Target, idx: np.ndarray, angles: Optional[np.ndarray] = None
    ) -> np.ndarray:
        """Cut the patches for index entries ``idx`` out of the target's stored pixels.

        Rotation mode returns ring samples instead, read starting at ``angles``
        (a match's measured turn) when given. It indexes full resolution only.
        """
        size = self.config.patch_size
        # Callers load the target's pixels first (levels may have been dropped).
        assert target.levels is not None and target.level_coords is not None
        if self.config.rotation_invariant:
            if target.ring_planes is None:
                level = target.levels[1.0]
                target.ring_planes = tuple(
                    np.ascontiguousarray(level[..., c], dtype=np.float32) / 255.0
                    for c in range(level.shape[2])
                )
            return ring_samples(
                target.ring_planes, target.level_coords[idx], size, phase=angles
            )
        out = np.empty((len(idx), size, size, 3), dtype=np.float32)
        assert target.scales is not None
        scales = target.scales[idx]
        for scale in np.unique(scales):
            sel = np.nonzero(scales == scale)[0]
            level = target.levels[float(scale)]
            coords = target.level_coords[idx[sel]]
            # Select on the uint8 view and convert only those patches; converting
            # the whole level per call costs ~70 ms on a 12 MP donor.
            windows = np.lib.stride_tricks.sliding_window_view(level, (size, size, 3))
            out[sel] = windows[coords[:, 1], coords[:, 0], 0] / np.float32(255.0)
        return out

    def _extract(self, image: np.ndarray, extractor: PatchExtractor):
        """Patches, coords and descriptors at full resolution, flat patches removed.

        In rotation mode the "patches" are ring samples around each patch centre.
        """
        col = extractor.extract(image)
        patches, coords = col.patches, col.coords
        if self.config.rotation_invariant:
            patches = ring_samples(image, coords, self.config.patch_size)
        descriptors, keep = self.descriptor.compute_batch(patches)
        return patches[keep], coords[keep], descriptors[keep]

    def _evict_lru_if_needed(self) -> List[str]:
        """Evict the oldest targets until there is room for one more; returns their ids."""
        evicted: List[str] = []
        if self.config.max_targets is None:
            return evicted
        while len(self._targets) >= self.config.max_targets:
            oldest_id = next(iter(self._targets))
            logger.warning(
                f"Max targets ({self.config.max_targets}) reached. Evicting oldest target: {oldest_id}"
            )
            self.remove_target(oldest_id)
            evicted.append(oldest_id)
        return evicted

    def remove_target(self, image_id: str) -> bool:
        """Remove a target and its descriptors. Returns False if it wasn't indexed."""
        if image_id not in self._targets:
            return False
        del self._targets[image_id]
        self.index.remove(image_id)
        if self._rotated is not None:
            self._rotated.remove_target(image_id)
        return True

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    def match(
        self,
        source_image: np.ndarray,
        target_ids: Optional[List[str]] = None,
        return_heatmap: bool = True,
        jpeg_sigma: float = 0.0,
    ) -> MatchResult:
        """
        Match source image against indexed targets.

        Args:
            source_image: RGB image to search for
            target_ids: Optional list of specific targets to match against
            return_heatmap: Whether to generate a target heatmap for the best match
            jpeg_sigma: the source's JPEG rounding error; use
                ``splicetrail.jpeg.quantization_sigma(path)`` for a file

        Returns:
            MatchResult. ``coherent_regions`` are sorted most significant first;
            use ``significant_regions`` for the ones with NFA < max_nfa.
        """
        if self._rotated is None:
            return self._search(source_image, target_ids, return_heatmap, jpeg_sigma)
        plain = self._search(source_image, target_ids, False, jpeg_sigma)
        rotated = self._rotated.match(source_image, target_ids, False, jpeg_sigma)
        return self._combine_searches(
            [plain, rotated],
            self._normalize_image(source_image).shape[:2],
            return_heatmap,
        )

    def _combine_searches(
        self, results: List[MatchResult], shape, return_heatmap: bool
    ) -> MatchResult:
        """Merge independent searches of one source (thorough mode) into one result.

        Each search tried its own family of hypotheses, so every region's NFA
        and test count are multiplied by the number of searches.
        """
        factor = float(len(results))
        regions = []
        for result in results:
            for region in result.coherent_regions:
                assert region.log10_nfa is not None  # every returned region is scored
                region.scale_tests(factor)
            regions.extend(result.coherent_regions)
        regions = _drop_duplicate_regions(regions)
        matches = MatchList.concat([cast(MatchList, r.matches) for r in results])
        best_match = (
            max(regions[0].matches, key=lambda m: m.probability)
            if regions
            else matches.best()
        )
        significant = [m for r in regions if r.significant for m in r.matches]
        stats = self._stats(results[0].stats["source_patches"], len(matches), regions)
        # The union of the searches' hypotheses (each region NFA carries the factor).
        stats["n_tests"] = sum(r.stats.get("n_tests", 0.0) for r in results)
        stats["skipped_targets"] = _merge_skipped(r.stats for r in results)
        stats["searches"] = ["translation", "rotation"]
        return MatchResult(
            matches=matches,
            best_match=best_match,
            heatmap=(
                self._heatmap(matches, regions, best_match) if return_heatmap else None
            ),
            coherent_regions=regions,
            stats=stats,
            localization=localize_region(
                significant, tuple(shape), largest_component=False
            ),
        )

    def _search(
        self, source_image, target_ids, return_heatmap, jpeg_sigma
    ) -> MatchResult:
        """One search family: the plain (and mirrored / rescaled) passes of this engine's mode."""
        source_image = self._normalize_image(source_image)
        h, w = source_image.shape[:2]
        scales = (
            [1.0]
            if self._self_min_offset is not None
            else sorted(set(self.config.query_scales), reverse=True)
        )
        jobs = []
        for scale in scales:
            image = source_image if scale == 1.0 else _resize(source_image, scale)
            if min(image.shape[:2]) < self.config.patch_size:
                continue
            for mirrored in ([False, True] if self.config.flip_invariant else [False]):
                query = np.ascontiguousarray(image[:, ::-1]) if mirrored else image
                jobs.append((query, scale, mirrored, image.shape[1]))

        def run(job):
            query, scale, mirrored, width = job
            result = self._match_once(
                query,
                target_ids,
                False,
                jpeg_sigma,
                mirror_width=width if mirrored else None,
            )
            return result, scale, mirrored, width

        # Passes are independent and spend their time in FAISS and NumPy, which
        # release the GIL, so threads overlap them.
        if len(jobs) > 1:
            with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                passes = list(pool.map(run, jobs))
        else:
            passes = [run(job) for job in jobs]
        if (
            not passes
        ):  # smaller than one patch: the plain pass returns the empty result
            return self._match_once(
                source_image, target_ids, return_heatmap, jpeg_sigma
            )
        if len(passes) == 1:
            result: MatchResult = passes[0][0]
            if return_heatmap:
                result.heatmap = self._heatmap(
                    result.matches, result.coherent_regions, result.best_match
                )
            return result
        return self._merge_passes(passes, (h, w), return_heatmap)

    def _match_once(
        self, source_image, target_ids, return_heatmap, jpeg_sigma, mirror_width=None
    ) -> MatchResult:
        """One search pass. ``mirror_width``: the source was mirrored about an image this wide."""
        source_shape = (int(source_image.shape[0]), int(source_image.shape[1]))
        src_patches, src_coords, descriptors = self._extract(
            source_image, self.extractor
        )

        # Targets that can't be checked, with why: a missing file is known up
        # front; a changed or unreadable one only once its pixels are needed,
        # and from then on until the file changes again.
        wanted = None if target_ids is None else set(target_ids)
        skipped: Dict[str, str] = {}
        for image_id, target in self._targets.items():
            if wanted is None or image_id in wanted:
                reason = _known_problem(target)
                if reason:
                    skipped[image_id] = reason
        if len(src_patches) == 0 or self.index.size == 0:
            return MatchResult(
                MatchList.empty(self.config.patch_size),
                None,
                None,
                [],
                {
                    **self._stats(len(src_patches), 0, []),
                    "skipped_targets": _skipped_list(skipped),
                },
                localization=localize_region([], source_shape),
            )

        searched = [t for t in self._targets if wanted is None or t in wanted]
        candidates, verified_per_target = self._verified_candidates(
            src_patches,
            src_coords,
            descriptors,
            # Uncheckable targets would only take the others' k_neighbors places.
            [t for t in searched if t not in skipped] if skipped else target_ids,
            jpeg_sigma,
            mirror_width,
            skipped=skipped,
        )
        matches = candidates.matches

        n_tests = self._count_tests(source_shape, len(src_patches), searched)
        regions: List[CoherentRegion] = []
        if self.config.coherence_enabled and matches:
            regions = self._significant_regions(
                candidates,
                src_patches,
                src_coords,
                verified_per_target,
                n_tests,
                jpeg_sigma,
            )
        n_rounds = 1
        if any(r.significant for r in regions) and len(searched) > 1:
            more, more_matches, n_rounds = self._search_remaining(
                regions,
                searched,
                (src_patches, src_coords, descriptors),
                n_tests,
                jpeg_sigma,
                mirror_width,
                skipped,
            )
            if more:
                matches = MatchList.concat([matches, *more_matches])
                regions = sorted(
                    regions + more, key=lambda r: (r.log10_nfa, -len(r.matches))
                )

        best_match = None
        if regions:
            best_match = max(regions[0].matches, key=lambda m: m.probability)
        elif matches:
            best_match = matches.best()

        heatmap = (
            self._heatmap(matches, regions, best_match) if return_heatmap else None
        )

        significant = [m for r in regions if r.significant for m in r.matches]
        localization = localize_region(
            significant, source_shape, largest_component=False
        )

        return MatchResult(
            matches=matches,
            best_match=best_match,
            heatmap=heatmap,
            coherent_regions=regions,
            stats={
                **self._stats(len(src_patches), len(matches), regions),
                "n_tests": n_tests * n_rounds,
                "skipped_targets": _skipped_list(skipped),
            },
            localization=localization,
        )

    def _search_remaining(
        self, regions, searched, source, n_tests, jpeg_sigma, mirror_width, skipped
    ):
        """Look for the regions just found in the targets that didn't turn up yet.

        Each patch keeps ``k_neighbors`` hits, so when a collection holds many
        versions of one image they crowd each other out. Search the found
        areas again without the targets already reported, until a round adds
        none.

        Every round is another try at the same hypotheses, so round r counts
        r^2 times the tests: over all rounds that adds less than the first
        search's own allowance.

        Returns (new significant regions, their rounds' matches, rounds run).
        """
        src_patches, src_coords, descriptors = source
        found = {r.image_id for r in regions if r.significant}
        fresh = [r for r in regions if r.significant]
        inside = np.zeros(len(src_coords), dtype=bool)
        more: List[CoherentRegion] = []
        more_matches = []
        rounds = 1
        while fresh:
            left = [t for t in searched if t not in found and t not in skipped]
            if not left:
                break
            # The more versions there are, the more each round should bring in.
            widen = min(2**rounds, 8)
            for r in fresh:
                x, y, w, h = r.source_bbox
                inside |= (
                    (src_coords[:, 0] >= x)
                    & (src_coords[:, 0] < x + w)
                    & (src_coords[:, 1] >= y)
                    & (src_coords[:, 1] < y + h)
                )
            patches, coords = src_patches[inside], src_coords[inside]
            candidates, verified = self._verified_candidates(
                patches,
                coords,
                descriptors[inside],
                left,
                jpeg_sigma,
                mirror_width,
                skipped=skipped,
                widen=widen,
            )
            rounds += 1
            if not candidates.matches:
                break
            fresh = [
                r
                for r in self._significant_regions(
                    candidates,
                    patches,
                    coords,
                    verified,
                    n_tests * rounds**2,
                    jpeg_sigma,
                    widen=widen,
                )
                if r.significant
            ]
            if fresh:
                more += fresh
                more_matches.append(candidates.matches)
                found |= {r.image_id for r in fresh}
        return more, more_matches, rounds

    def _heatmap(self, matches, regions, best_match) -> Optional[np.ndarray]:
        """Target heatmap of the best region, or of the best match's image when no region formed."""
        if best_match is None:
            return None
        if regions:
            heat_matches = regions[0].matches
        else:
            heat_matches = matches.for_image(best_match.image_id)
        return self.aggregator.aggregate(
            heat_matches, self._targets[best_match.image_id].shape
        )

    def _merge_passes(self, passes, shape, return_heatmap) -> MatchResult:
        """Bring every query pass (rescaled and/or mirrored) back to original coordinates and combine.

        All passes are hypotheses of one search, so every region's NFA and the
        test count are multiplied by the number of passes.
        """
        h, w = shape
        n_passes = float(len(passes))
        regions = []
        for result, scale, mirrored, pass_width in passes:
            result.matches.map_to_original(scale, mirrored, pass_width)
            for region in result.coherent_regions:
                x, y, bw, bh = region.source_bbox
                if mirrored:
                    x = pass_width - x - bw
                region.source_bbox = (
                    int(round(x / scale)),
                    int(round(y / scale)),
                    int(round(bw / scale)),
                    int(round(bh / scale)),
                )
                region.mirrored, region.source_scale = mirrored, scale
                region.scale_tests(n_passes)
            regions.extend(result.coherent_regions)
        matches = MatchList.concat([result.matches for result, *_ in passes])
        regions = _drop_duplicate_regions(regions)

        best_match = (
            max(regions[0].matches, key=lambda m: m.probability)
            if regions
            else matches.best()
        )
        heatmap = (
            self._heatmap(matches, regions, best_match) if return_heatmap else None
        )
        significant = [m for r in regions if r.significant for m in r.matches]
        plain = passes[0][0]
        stats = self._stats(plain.stats["source_patches"], len(matches), regions)
        stats["n_tests"] = n_passes * max(
            r.stats.get("n_tests", 0.0) for r, *_ in passes
        )
        stats["skipped_targets"] = _merge_skipped(r.stats for r, *_ in passes)
        return MatchResult(
            matches=matches,
            best_match=best_match,
            heatmap=heatmap,
            coherent_regions=regions,
            stats=stats,
            localization=localize_region(significant, (h, w), largest_component=False),
        )

    def match_self(
        self,
        image: np.ndarray,
        min_offset: Optional[int] = None,
        jpeg_sigma: float = 0.0,
    ) -> MatchResult:
        """Find regions copied within one image (copy-move).

        The image is matched against itself, ignoring offsets shorter than
        ``min_offset`` (default: twice the patch size) so a region doesn't
        match its own neighbourhood. Each duplicated pair is reported once, as
        a region whose source and target are the two copies; which one is the
        original can't be told from the image alone. ``localization`` covers
        both copies. Doesn't touch this engine's index.

        Mirrored matches whose two halves touch side by side are dropped: that
        is a symmetric object (a face, a facade, the rim of a round photo)
        meeting its own mirror axis, not a pasted copy. A mirrored copy pasted
        right against its source is missed as a result. In rotation mode,
        regions that turn about a point inside both copies are dropped too: a
        round object with a radial pattern matching itself turned.
        """
        # Rotated copy-moves aren't handled yet, so thorough adds no rotation search here.
        engine = ForensicsEngine(
            dataclasses.replace(
                self.config, pyramid_enabled=False, max_targets=None, thorough=False
            )
        )
        engine._self_min_offset = (
            min_offset if min_offset is not None else 2 * self.config.patch_size
        )
        image = self._normalize_image(image)
        engine.index_target(image, "self", jpeg_sigma=jpeg_sigma)
        result = engine.match(image, return_heatmap=False, jpeg_sigma=jpeg_sigma)
        result.coherent_regions = [
            r
            for r in result.coherent_regions
            if not (r.mirrored and _halves_touch(r, engine._self_min_offset))
            and not _turns_onto_itself(r)
        ]
        # After the filter: a symmetric object isn't evidence of a copy.
        _accept_further_copies(
            result.coherent_regions,
            slack=2 * self.config.coherence_offset_tolerance + 3,
        )
        result.coherent_regions.sort(key=lambda r: (r.log10_nfa, -len(r.matches)))
        result.stats.update(
            coherent_regions=len(result.coherent_regions),
            significant_regions=len(result.significant_regions),
        )
        shape = image.shape[:2]
        both = np.zeros(shape, dtype=bool)
        for region in result.significant_regions:
            for m in region.matches:
                for x, y in (m.source_coord, m.target_coord):
                    both[y : y + m.patch_size, x : x + m.patch_size] = True
        result.localization = Localization(
            mask=both,
            bbox=mask_to_bbox(both),
            area=int(both.sum()),
            area_fraction=float(both.sum()) / float(shape[0] * shape[1]),
        )
        return result

    @staticmethod
    def _stats(
        n_source: int, n_matches: int, regions: List[CoherentRegion]
    ) -> Dict[str, Any]:
        return {
            "source_patches": n_source,
            "total_matches": n_matches,
            "coherent_regions": len(regions),
            "significant_regions": sum(1 for r in regions if r.significant),
        }

    def _noise_model(self, image_id: str, source_jpeg_sigma: float) -> ProbabilityModel:
        """Residual noise for a pair: base noise plus both sides' JPEG rounding error."""
        target_sigma = self._targets[image_id].jpeg_sigma
        sigma = np.sqrt(
            self.config.noise_sigma**2 + source_jpeg_sigma**2 + target_sigma**2
        )
        return ProbabilityModel(noise_sigma=float(sigma))

    def _verified_candidates(
        self,
        src_patches,
        src_coords,
        descriptors,
        target_ids,
        jpeg_sigma=0.0,
        mirror_width=None,
        skipped=None,
        widen=1,
    ):
        """k-NN search plus the per-patch chi-square pre-filter, vectorized.

        ``widen`` multiplies ``k_neighbors``.
        Targets whose pixels can't be loaded are recorded in ``skipped`` (id -> reason),
        and the search is repeated without them: their hits took the places of others.
        """
        k = self.config.k_neighbors * widen
        if self._self_min_offset is not None:
            # A patch's nearest neighbours in its own image are mostly itself and
            # its slightly shifted copies; ask for more so real duplicates survive.
            k = 4 * k
        while True:
            hits = self.index.search(descriptors, k, only=target_ids)
            valid = (hits.owner >= 0) & (
                hits.distances <= self.config.distance_threshold
            )
            rows, cols = np.nonzero(valid)
            owners = hits.owner[rows, cols]
            tgt_all = hits.patch_idx[rows, cols]
            targets = {
                owner: self._load_target(hits.image_ids[owner], skipped)
                for owner in np.unique(owners)
            }
            unusable = {hits.image_ids[o] for o, t in targets.items() if t is None}
            if not unusable:
                break
            wanted = self._targets if target_ids is None else target_ids
            target_ids = [t for t in wanted if t not in unusable]

        verified_per_target: Dict[str, int] = {}
        parts = []  # one dict of row arrays per verified chunk
        # Per source patch, computed once rather than once per candidate.
        src_grey = luminance(src_patches).reshape(len(src_patches), -1)
        src_unclipped = _unclipped(src_patches)
        src_pinned = _pinned_channels(src_patches).any(axis=(1, 2))

        for owner, target in targets.items():
            image_id = hits.image_ids[owner]
            sel = owners == owner
            src_idx, tgt_idx = rows[sel], tgt_all[sel]
            noise = self._noise_model(image_id, jpeg_sigma)
            if self._self_min_offset is not None:
                source_xy = src_coords[src_idx].copy()
                if (
                    mirror_width is not None
                ):  # judge distance and direction in original coordinates
                    source_xy[:, 0] = (
                        mirror_width - self.config.patch_size - source_xy[:, 0]
                    )
                offset = target.coords[tgt_idx] - source_xy
                # Drop trivial self-matches, and keep one direction of each copy
                # pair (A->B and B->A are the same evidence).
                forward = (offset[:, 0] > 0) | (
                    (offset[:, 0] == 0) & (offset[:, 1] > 0)
                )
                keep = forward & (np.abs(offset).max(axis=1) >= self._self_min_offset)
                src_idx, tgt_idx = src_idx[keep], tgt_idx[keep]

            for start in range(0, len(src_idx), _FIT_CHUNK):
                s_chunk = src_idx[start : start + _FIT_CHUNK]
                t_chunk = tgt_idx[start : start + _FIT_CHUNK]
                tgt_chunk = self._target_patches(target, t_chunk)
                angles = np.zeros(len(t_chunk))
                free = 2  # gain and offset
                if self.config.rotation_invariant:
                    # Measure each pair's turn, then read the target's rings at it.
                    tgt_grey = luminance(tgt_chunk)
                    angles = relative_angles(
                        src_grey[s_chunk].reshape(tgt_grey.shape), tgt_grey
                    )
                    tgt_chunk = self._target_patches(target, t_chunk, angles)
                    free = 3  # and the angle
                usable = src_unclipped[s_chunk] & _unclipped(tgt_chunk)
                pinned = np.nonzero(src_pinned[s_chunk])[0]
                if len(pinned):
                    usable[pinned] = _usable_pixels(
                        src_patches[s_chunk[pinned]], tgt_chunk[pinned]
                    )
                rss = fit_gain_offset_batch(
                    src_grey[s_chunk],
                    luminance(tgt_chunk).reshape(len(t_chunk), -1),
                    usable,
                )
                prob = noise.compute(rss, usable.sum(axis=1) - free)
                ok = np.nonzero(prob >= self.config.min_probability)[0]
                s_ok, t_ok = s_chunk[ok], t_chunk[ok]
                parts.append(
                    {
                        "src_idx": s_ok,
                        "tgt_idx": t_ok,
                        "prob": prob[ok].astype(np.float64),
                        "src_xy": src_coords[s_ok],
                        "tgt_xy": target.coords[t_ok],
                        "scale": target.scales[t_ok].astype(np.float64),
                        "rotation": _wrap_angle(angles[ok]).astype(np.float64),
                        "owner": np.full(len(ok), owner, dtype=np.int64),
                    }
                )
                verified_per_target[image_id] = verified_per_target.get(
                    image_id, 0
                ) + len(ok)

        candidates = self._candidates_from(parts, hits.image_ids)
        return candidates, verified_per_target

    def _candidates_from(self, parts, image_ids) -> _Candidates:
        """Concatenate the verified chunks and build the Match objects in one pass."""
        keys = (
            "src_idx",
            "tgt_idx",
            "prob",
            "src_xy",
            "tgt_xy",
            "scale",
            "rotation",
            "owner",
        )
        if parts:
            cols = {k: np.concatenate([p[k] for p in parts]) for k in keys}
        else:
            cols = {k: np.zeros((0, 2) if k.endswith("_xy") else 0) for k in keys}
            cols.update(
                src_idx=cols["src_idx"].astype(np.int64),
                tgt_idx=cols["tgt_idx"].astype(np.int64),
                owner=cols["owner"].astype(np.int64),
            )
        scale = cols["scale"]
        # Same rounding as match_offset (half to even, like Python's round).
        level_xy = np.round(cols["tgt_xy"] * scale[:, None]).astype(np.int64)
        offsets = (level_xy - cols["src_xy"]).astype(np.int64).reshape(-1, 2)
        scale_idx = (
            np.unique(scale, return_inverse=True)[1].reshape(-1)
            if len(scale)
            else np.zeros(0, np.int64)
        )
        groups = cols["owner"] * (len(np.unique(scale)) + 1) + scale_idx
        ids = (
            np.array(list(image_ids) + [""], dtype=object)[cols["owner"]]
            if len(scale)
            else np.zeros(0, object)
        )

        # In rotation mode a patch reads a disc wider than its square, so matches
        # carry that footprint (top-left of the disc) for boxes, heatmaps and masks.
        footprint = self._footprint()
        shift = (footprint - self.config.patch_size) // 2
        matches = MatchList(
            footprint,
            cols["src_xy"] - shift,
            cols["tgt_xy"] - shift,
            cols["prob"],
            ids,
            scale,
            cols["rotation"],
        )
        return _Candidates(
            src_idx=cols["src_idx"],
            tgt_idx=cols["tgt_idx"],
            prob=cols["prob"],
            offsets=offsets,
            groups=groups,
            image_ids=ids,
            matches=matches,
        )

    # ------------------------------------------------------------------
    # Region-level verification
    # ------------------------------------------------------------------

    def _footprint(self) -> int:
        """Width of the pixels one patch reads: the square, or the rings' disc in rotation mode."""
        return (
            ring_footprint(self.config.patch_size)
            if self.config.rotation_invariant
            else self.config.patch_size
        )

    def _count_tests(self, source_shape, n_source: int, searched: List[str]) -> float:
        """Region hypotheses a search tries: offsets x scales x region seeds, over every target searched.

        Every target counts, hits or not; leaving out the ones without hits
        would understate how hard we looked.
        """
        cfg = self.config
        overlap = overlap_factor(self._footprint(), cfg.stride)
        window = (2 * cfg.coherence_offset_tolerance + 1) ** 2
        n_scales = len(cfg.pyramid_scales) if self.pyramid is not None else 1
        sh, sw = source_shape
        n_offsets = sum(
            (sw + self._targets[t].shape[1])
            * (sh + self._targets[t].shape[0])
            / window
            * n_scales
            for t in searched
        )
        n_tests = max(n_offsets, 1.0) * max(n_source / overlap, 1.0)
        if cfg.rotation_invariant:
            n_tests *= np.pi / _ANGLE_TOLERANCE  # rotation hypotheses
        if self._self_min_offset is None:
            # Cross-image regions are connected parts whose box is drawn around
            # the patches that agree, so the region's size is picked from the
            # data too: count about one hypothesis per power-of-two width and
            # height.
            n_tests *= np.ceil(np.log2(max(sw, 2))) * np.ceil(np.log2(max(sh, 2)))
        return float(n_tests)

    def _significant_regions(
        self,
        candidates,
        src_patches,
        src_coords,
        verified_per_target,
        n_tests,
        jpeg_sigma,
        widen=1,
    ):
        """Cluster, fit one color transform per cluster, keep consistent patches, score by NFA.

        ``widen`` as in ``_verified_candidates``: more hits hold more regions.
        """
        cfg = self.config
        max_regions = _MAX_REGIONS * widen
        # Each cluster: (offset, member rows, image id, rotation).
        if cfg.rotation_invariant:
            row_of = {id(m): i for i, m in enumerate(candidates.matches)}
            clusters = [
                (
                    r.offset,
                    np.array([row_of[id(m)] for m in r.matches]),
                    r.image_id,
                    r.rotation,
                )
                for r in find_rigid_regions(
                    candidates.matches,
                    cfg.coherence_offset_tolerance,
                    cfg.coherence_min_cluster,
                    _ANGLE_TOLERANCE,
                )
            ]
        else:
            # Biggest first; equal sizes by mean fit p-value (the old confidence order).
            clusters = [
                (peak, rows, candidates.image_ids[rows[0]], 0.0)
                for peak, rows in cluster_offsets(
                    candidates.offsets,
                    candidates.groups,
                    cfg.coherence_offset_tolerance,
                    cfg.coherence_min_cluster,
                    scores=candidates.prob,
                    # Clusters are split below, so a compact copy can rank low by total size.
                    limit=(
                        max_regions
                        if self._self_min_offset is not None
                        else 4 * max_regions
                    ),
                )
            ]
        # An offset cluster can hold the copy plus chance matches that happen to
        # share its offset anywhere in the image. Left together, they stretch
        # the region's box over half the image and drown the copy. A copy is
        # usually one connected piece, so score each connected part alone (a
        # copy crossed by a flat band, where no patches are kept, comes out in
        # pieces with less evidence each). _count_tests pays for choosing the
        # region size this way. Parts with fewer matches than one patch's
        # overlap can't reach significance and are dropped.
        # Not for copy-move: within one image, splitting also exposes objects
        # that genuinely repeat (identical printed logos, rows of windows), and
        # nothing here tells those from a copy yet. On CoMoFoD and COVERAGE
        # originals it flagged 12-28% of untouched photos.
        if self._self_min_offset is None:
            src_xy = src_coords[candidates.src_idx]
            smallest = max(
                cfg.coherence_min_cluster,
                int(np.ceil(overlap_factor(self._footprint(), cfg.stride))),
            )
            clusters = [
                (offset, part, image_id, rotation)
                for offset, rows, image_id, rotation in clusters
                for part in _connected_parts(
                    rows, src_xy[rows], max(cfg.patch_size, cfg.stride)
                )
                if len(part) >= smallest
            ]
        clusters.sort(key=lambda c: len(c[1]), reverse=True)

        n_source = len(src_patches)
        overlap = overlap_factor(self._footprint(), cfg.stride)
        window = (2 * cfg.coherence_offset_tolerance + 1) ** 2
        max_log10_nfa = float(np.log10(cfg.max_nfa))
        regions = []
        for offset, rows, image_id, rotation in clusters[:max_regions]:
            target = self._targets[image_id]
            src = src_patches[candidates.src_idx[rows]]
            tgt = self._target_patches(
                target,
                candidates.tgt_idx[rows],
                candidates.matches.rotation[rows] if cfg.rotation_invariant else None,
            )

            usable = _usable_pixels(src, tgt)
            M, b = self._fit_region_transform(src, tgt, usable)
            residual = tgt.reshape(len(rows), -1, 3) - (
                src.reshape(len(rows), -1, 3) @ M.T + b
            )
            # The transform is shared by the region, so each patch keeps one
            # degree of freedom per usable pixel.
            rss = (usable * (residual @ LUMA) ** 2).sum(axis=1)
            prob = self._noise_model(image_id, jpeg_sigma).compute(
                rss, usable.sum(axis=1)
            )
            consistent = prob >= cfg.min_probability
            inliers = [candidates.matches[i] for i in rows[consistent]]
            if len(inliers) < cfg.coherence_min_cluster:
                continue

            region = make_region(offset, inliers, image_id)
            region.rotation = rotation
            region.color_M, region.color_b = M, b
            for m in inliers:
                m.color_M, m.color_b = M, b

            # k: distinct source positions that agree; n: source positions tested in that area.
            k = len({m.source_coord for m in inliers})
            # The box spans the matches' footprints; count the patch positions inside it.
            footprint = self._footprint()
            shift = (footprint - cfg.patch_size) // 2
            x0, y0, w, h = region.source_bbox
            first_x, first_y = x0 + shift, y0 + shift
            last_x, last_y = x0 + w - footprint + shift, y0 + h - footprint + shift
            in_box = (
                (src_coords[:, 0] >= first_x)
                & (src_coords[:, 0] <= last_x)
                & (src_coords[:, 1] >= first_y)
                & (src_coords[:, 1] <= last_y)
            )
            n = max(int(in_box.sum()), k)
            n_target = max(self.index.count(image_id), 1)
            p = min(1.0, verified_per_target[image_id] / (n_source * n_target) * window)
            if cfg.rotation_invariant:
                # A chance match must also agree on the angle.
                p *= _ANGLE_TOLERANCE / np.pi
            if self._self_min_offset is not None:
                region.support = (k / overlap, n / overlap, p)
                region.rivals = self._competing_offsets(
                    candidates, np.nonzero(in_box)[0], offset, image_id
                )
                p = max(p, float(region.rivals[:, 2].max(initial=0.0)))
            else:
                rivals = self._competing_offsets(
                    candidates,
                    np.nonzero(in_box)[0],
                    offset,
                    image_id,
                    region=region,
                )
                region.rival_log10_nfa = log10_nfa(
                    k / overlap,
                    n / overlap,
                    max(p, float(rivals[:, 2].max(initial=0.0))),
                    n_tests,
                )
            region.log10_nfa = log10_nfa(k / overlap, n / overlap, p, n_tests)
            region.max_log10_nfa = max_log10_nfa
            region.n_tests = n_tests
            regions.append(region)

        regions.sort(key=lambda r: (r.log10_nfa, -len(r.matches)))
        return regions

    def _lands_elsewhere(self, matches: MatchList, rows, region) -> np.ndarray:
        """Which of the matches ``rows`` lead to another place in the target than ``region`` does.

        A copy also matches its own source in the target's shrunk levels, and a
        rotated one at a different offset for every patch. Neither competes with
        it, so compare places in the full-size target rather than offsets.
        """
        src, tgt = matches.src_xy[rows], matches.tgt_xy[rows]
        half = (self._footprint() - 1) / 2.0
        own_scale = region.matches[0].target_scale
        offset = np.asarray(region.offset, dtype=float)
        if self.config.rotation_invariant:
            centres = rotate_points(src + half, region.rotation)
            expected = centres + offset - half
        else:
            expected = (src + offset) / own_scale
        distance = np.abs(tgt - expected).max(axis=1)
        slack = self.config.coherence_offset_tolerance + 3
        return np.asarray(distance > slack / np.minimum(matches.scale[rows], own_scale))

    def _competing_offsets(
        self, candidates, box: np.ndarray, offset, image_id: str, region=None
    ) -> np.ndarray:
        """Other offsets the region's patches agree on, as rows of (dx, dy, share of patches).

        Within one image, texture repeats: brick, lattices, grass match
        themselves at several offsets, and a region test using the image-wide
        chance rate calls that a copy. A copy-move gives one dominant offset.
        So the chance rate for a region is at least the support its own patches
        give the best competing offset (outside a small neighbourhood of its own),
        a region-level version of Lowe's ratio test. For self-matching it decides
        the NFA itself: it cut false regions on real photos ~100x there. Across
        images it cost recall, so there it only gives ``rival_log10_nfa``.

        With ``region``, matches compete by where they land in the target
        (``_lands_elsewhere``), not by the distance between offsets.
        """
        none = np.zeros((0, 3))
        if len(box) == 0:
            return none
        tol = self.config.coherence_offset_tolerance
        rows = np.nonzero(
            np.isin(candidates.src_idx, box) & (candidates.image_ids == image_id)
        )[0]
        if len(rows) == 0:
            return none
        if region is None:
            distance = np.abs(candidates.offsets[rows] - np.array(offset)).max(axis=1)
            far = rows[distance > tol + 3]
        else:
            far = rows[self._lands_elsewhere(candidates.matches, rows, region)]
        if len(far) == 0:
            return none
        offsets = candidates.offsets[far]
        if region is not None and self.config.rotation_invariant:
            # Turned content has a different offset at every patch. Another place
            # it fits is turned about the same way, so take the turn out first.
            centres = candidates.matches.src_xy[far] + (self._footprint() - 1) / 2.0
            turned = rotate_points(centres, region.rotation)
            offsets = np.round(offsets + centres - turned).astype(np.int64)
        cell = 2 * tol + 1
        # One integer per cell: np.unique on rows is several times slower.
        grid = offsets // cell
        low = grid.min(axis=0)
        width = int(grid[:, 1].max() - low[1]) + 1
        keys, which = np.unique(
            (grid[:, 0] - low[0]) * width + grid[:, 1] - low[1], return_inverse=True
        )
        cells = np.column_stack([keys // width, keys % width]) + low
        # Count each source patch once per offset cell.
        n_src = int(candidates.src_idx.max()) + 1
        pairs = np.unique(which.ravel() * n_src + candidates.src_idx[far])
        support = np.bincount(pairs // n_src, minlength=len(cells))
        return np.column_stack(
            [cells * cell + tol, np.minimum(1.0, support / len(box))]
        )

    def _fit_region_transform(
        self, src: np.ndarray, tgt: np.ndarray, usable: np.ndarray
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Robust (Huber) affine color fit over the usable pixel pairs of a region."""
        src_px = src.reshape(-1, 3)
        tgt_px = tgt.reshape(-1, 3)
        usable = usable.ravel()
        if usable.sum() >= 4:
            src_px, tgt_px = src_px[usable], tgt_px[usable]
        if len(src_px) > _MAX_FIT_PIXELS:
            pick = np.random.RandomState(0).choice(
                len(src_px), _MAX_FIT_PIXELS, replace=False
            )
            src_px, tgt_px = src_px[pick], tgt_px[pick]
        fit = self.verifier.verify(src_px[:, None, :], tgt_px[:, None, :])
        return fit.M, fit.b

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str, image_root: Optional[str] = None) -> None:
        """
        Save the index bundle: ``{path}.index``, ``{path}.meta.json`` and
        ``{path}.engine.json`` (config + target paths and shapes).

        Patches aren't stored; ``load`` re-extracts them from each target's
        ``image_path`` when it's first needed.

        Args:
            path: Bundle path prefix
            image_root: Target images directly in this directory are stored
                by file name only, so the directory can move; pass the same
                ``image_root`` to ``load``. Other paths are stored as given.
        """
        from splicetrail.search.index import _atomic_write, _write_json

        self.index.save(path)
        state = {
            "version": _BUNDLE_VERSION,
            "config": self.config.to_dict(),
            "descriptor": type(self.descriptor).__name__,
            "index_stride": self._index_extractor.stride,
            "targets": [
                [
                    image_id,
                    _relative_to(t.path, image_root),
                    t.shape[0],
                    t.shape[1],
                    t.jpeg_sigma,
                    t.sha256,
                ]
                for image_id, t in self._targets.items()
            ],
        }
        _atomic_write(f"{path}.engine.json", lambda tmp: _write_json(tmp, state))
        if self._rotated is not None:
            self._rotated.save(f"{path}.rotated", image_root=image_root)

    @property
    def index_stride(self) -> int:
        """Step between indexed patches; above 1 only in indexes first made by 0.4.0 or
        earlier, which keep it when loaded and saved again."""
        return self._index_extractor.stride

    @classmethod
    def load(cls, path: str, **config_overrides) -> "ForensicsEngine":
        """
        Load a bundle written by ``save``.

        ``config_overrides`` may change matching settings (thresholds, k, ...);
        settings that shape the index (patch size, stride, entropy, pyramid)
        always come from the bundle so the stored descriptors stay valid.
        Image paths are as stored; a bundle saved with ``image_root`` needs
        ``rebase_images`` with the same directory.
        """
        try:
            with open(f"{path}.engine.json") as f:
                state = json.load(f)
        except FileNotFoundError as e:
            raise IndexStoreError(f"no engine bundle at {path}.engine.json") from e
        if state.get("version") not in _READABLE_BUNDLE_VERSIONS:
            raise IndexStoreError(
                f"unsupported bundle version {state.get('version')!r}"
            )

        frozen = {
            "patch_size",
            "stride",
            "entropy_threshold",
            "pyramid_enabled",
            "pyramid_scales",
            "pyramid_min_size",
            "rotation_invariant",
            "index_type",
            "thorough",
        }
        overrides = {k: v for k, v in config_overrides.items() if k not in frozen}
        # Bundles from before thorough existed aren't thorough, whatever SPLICETRAIL_THOROUGH says.
        state["config"].setdefault("thorough", False)
        engine = cls(Config.from_dict(state["config"], **overrides))
        # Bundles from before the descriptor was recorded used the luminance one.
        saved = state.get("descriptor", "LuminanceDescriptor")
        if saved != type(engine.descriptor).__name__:
            raise IndexStoreError(
                f"bundle was indexed with {saved}, this version uses "
                f"{type(engine.descriptor).__name__} for that config; re-index the images"
            )
        # Up to 0.4.0 the stride thinned the index too; keep such a bundle's step
        # so that its images still reload to the same patches.
        engine._index_extractor.stride = int(
            state.get("index_stride", engine.config.stride)
        )
        if engine._index_extractor.stride > 1:
            logger.warning(
                f"{path} was indexed with stride {engine._index_extractor.stride}, which "
                f"misses most copies; re-index the images"
            )
        index = ANNIndex.load(path)
        if index.dim != engine.descriptor.dim:
            raise IndexStoreError(
                f"index dim {index.dim} doesn't match descriptor dim {engine.descriptor.dim}"
            )
        engine.index = index
        # The index file knows what it is; bundles from before ivfpq existed are flat.
        engine.config.index_type = index.kind
        if "ivf_nprobe" in overrides:
            index.set_nprobe(engine.config.ivf_nprobe)
        for image_id, image_path, h, w, *rest in state["targets"]:
            # Bundles written before JPEG-aware noise have no jpeg_sigma column,
            # and those before version 2 no hash column.
            jpeg_sigma = float(rest[0]) if rest else 0.0
            sha256 = rest[1] if len(rest) > 1 else None
            engine._targets[image_id] = _Target(
                shape=(int(h), int(w)),
                path=image_path,
                jpeg_sigma=jpeg_sigma,
                sha256=sha256,
            )
        if engine._rotated is not None:
            if not os.path.exists(f"{path}.rotated.engine.json"):
                raise IndexStoreError(
                    f"{path} is a thorough index but its rotation index ({path}.rotated.*) "
                    f"is missing; copy it along or re-index with --thorough"
                )
            # The rotation search keeps its own geometry; only thresholds carry over.
            geometry = {"flip_invariant", "query_scales"}
            engine._rotated = cls.load(
                f"{path}.rotated",
                **{k: v for k, v in overrides.items() if k not in geometry},
            )
            engine._rotated._unhashed_warned = engine._unhashed_warned
        return engine

    def _load_target(
        self, image_id: str, skipped: Optional[Dict[str, str]] = None
    ) -> Optional[_Target]:
        """The target with patches in memory, re-extracting them from disk if needed.

        When it can't be loaded, the reason goes into ``skipped`` under its id.
        """
        target = self._targets.get(image_id)
        if target is None or target.levels is not None:
            return target
        with self._load_lock:  # parallel search passes may ask for the same target
            state = _file_state(target.path)  # before reading, so a change shows
            loaded, reason = self._reload_or_reason(image_id)
            if loaded is None and state is not None and reason != "file_missing":
                target.failure = (state, reason)
        if loaded is None and skipped is not None:
            skipped[image_id] = reason
        return loaded

    def _reload_or_reason(self, image_id: str) -> Tuple[Optional[_Target], str]:
        """Reload a target's pixels, or None and why it can't be checked."""
        target = self._targets[image_id]
        if target.levels is not None:
            return target, ""
        try:
            if not target.path:
                raise FileNotFoundError
            with open(target.path, "rb") as f:
                data = f.read()
        except OSError:
            logger.warning(
                f"Can't verify matches against '{image_id}': image file not available"
            )
            return None, "file_missing"
        # The bytes that are hashed are the bytes decoded, so the file can't
        # change in between.
        if target.sha256 is not None:
            if hashlib.sha256(data).hexdigest() != target.sha256:
                logger.warning(
                    f"Skipping target '{image_id}': its image file {target.path} "
                    f"changed since it was indexed (content hash differs); re-index it"
                )
                return None, "hash_mismatch"
        elif image_id not in self._unhashed_warned:
            self._unhashed_warned.add(image_id)
            logger.warning(
                f"Target '{image_id}' was indexed before content hashes were stored, so "
                f"its image file can't be verified by hash, only by patch count; "
                f"re-index it to protect it"
            )
        try:
            with Image.open(io.BytesIO(data)) as decoded:
                pixels = as_rgb(decoded)
            image = self._normalize_image(pixels)
        # PIL raises SyntaxError and struct.error for some truncated files too.
        except (
            OSError,
            ValueError,
            SyntaxError,
            struct.error,
            Image.DecompressionBombError,
        ) as e:
            logger.warning(
                f"Skipping target '{image_id}': can't decode its image file: {e}"
            )
            return None, "unreadable"
        fresh, descriptors = self._describe_target(image)
        if len(descriptors) != self.index.count(image_id):
            why = (
                "its image changed on disk since it was indexed"
                if target.sha256 is None
                else "the version that indexed it read its image differently"
            )
            logger.warning(
                f"Skipping target '{image_id}': {why} (patch count differs); re-index it"
            )
            return None, "patch_count_mismatch"
        fresh.path, fresh.jpeg_sigma = target.path, target.jpeg_sigma
        fresh.sha256 = target.sha256
        self._targets[image_id] = fresh
        return fresh, ""

    # ------------------------------------------------------------------

    def _normalize_image(self, image: np.ndarray) -> np.ndarray:
        """Convert image to float32 in [0, 1] range."""
        if image.ndim != 3 or image.shape[2] != 3:
            raise ImageSizeError(
                f"Expected RGB image (H, W, 3), got shape {image.shape}"
            )

        if image.dtype == np.uint8:
            result = image.astype(np.float32) / 255.0
        else:
            low, max_val = image.min(), image.max()
            if not (np.isfinite(low) and np.isfinite(max_val)):
                raise InvalidImageError("Image contains NaN or infinite values")
            # Scaling by the max would leave negatives below 0, outside the
            # [0, 1] every later stage assumes.
            if low < 0:
                raise InvalidImageError(
                    f"Image has negative values (min {float(low):g}); "
                    f"expected values in [0, 1] or [0, 255]"
                )
            if image.dtype == np.float32 and max_val <= 1.0:
                result = image
            else:
                if max_val == 0:
                    raise InvalidImageError("Image is completely black (all zeros)")
                result = image.astype(np.float32) / max_val

        if np.any(~np.isfinite(result)):
            raise InvalidImageError("Image contains NaN or infinite values")

        return result

    # Public accessors for API and external use
    @property
    def target_ids(self) -> List[str]:
        """List of indexed target image IDs."""
        return list(self._targets)

    @property
    def target_count(self) -> int:
        """Number of indexed targets."""
        return len(self._targets)

    def get_target_shape(self, image_id: str) -> Optional[Tuple[int, int]]:
        """Get (height, width) of indexed target, or None if not found."""
        target = self._targets.get(image_id)
        return target.shape if target else None

    def get_target_path(self, image_id: str) -> Optional[str]:
        """Get file path of indexed target, or None if not found."""
        target = self._targets.get(image_id)
        return target.path if target else None

    def has_target(self, image_id: str) -> bool:
        """Check if target is indexed."""
        return image_id in self._targets

    def rebase_images(self, image_root: str) -> None:
        """
        Resolve target images against ``image_root`` after ``load``: file
        names stored by ``save(..., image_root=...)`` resolve inside it, and an
        absolute path (bundles from before 0.3.0) whose file name exists in
        ``image_root`` is rebased there, so a moved directory keeps its images.
        """
        for target in self._targets.values():
            target.path = _resolve_in(target.path, image_root)
        if self._rotated is not None:
            self._rotated.rebase_images(image_root)

    def target_image_available(self, image_id: str) -> bool:
        """
        False if the target isn't indexed, or if its patches aren't in memory
        and its image file is gone: such a target can never produce a match.
        """
        target = self._targets.get(image_id)
        return target is not None and _image_available(target)

    def targets_snapshot(self) -> List[Tuple[str, Tuple[int, int], bool]]:
        """``(image_id, (height, width), image_available)`` for every target, in index order.

        Safe to call without the caller's lock while another thread indexes
        or removes targets: the one dict copy is atomic under the GIL, and
        each row is read from the captured target record, never looked up
        again, so a target removed meanwhile can't yield a half-filled row.
        """
        return [
            (image_id, target.shape, _image_available(target))
            for image_id, target in list(self._targets.items())
        ]


def _image_available(target: _Target) -> bool:
    """Pixels in memory, or an image file to reload them from."""
    if target.levels is not None:
        return True
    return target.path is not None and os.path.exists(target.path)


def _file_state(path: Optional[str]) -> Optional[Tuple]:
    """Changes whenever the file is written or replaced; None if it isn't there."""
    try:
        s = os.stat(path or "")
    except OSError:
        return None
    return (path, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _known_problem(target: _Target) -> str:
    """Why a target can't be checked, as far as that's known without reading its file."""
    if not _image_available(target):
        return "file_missing"
    if target.levels is None and target.failure is not None:
        state, reason = target.failure
        if state == _file_state(target.path):
            return reason
    return ""


def _relative_to(path: Optional[str], root: Optional[str]) -> Optional[str]:
    """``path``'s file name if it sits directly in ``root``, else ``path``."""
    if path and root:
        if os.path.dirname(os.path.abspath(path)) == os.path.abspath(root):
            return os.path.basename(path)
    return path


def _resolve_in(path: Optional[str], root: Optional[str]) -> Optional[str]:
    """Inverse of ``_relative_to``; also rebases old absolute paths onto ``root``."""
    if not path or not root:
        return path
    if not os.path.isabs(path):
        return os.path.join(root, path)
    rebased = os.path.join(root, os.path.basename(path))
    return rebased if os.path.exists(rebased) else path


def _skipped_list(skipped: Dict[str, str]) -> List[Dict[str, str]]:
    """JSON-friendly form of a skipped-targets map, for ``MatchResult.stats``."""
    return [{"image_id": i, "reason": r} for i, r in skipped.items()]


def _merge_skipped(stats) -> List[Dict[str, str]]:
    """Union of several passes' ``skipped_targets``, one entry per target (first reason)."""
    merged: Dict[str, str] = {}
    for s in stats:
        for entry in s.get("skipped_targets", []):
            merged.setdefault(entry["image_id"], entry["reason"])
    return _skipped_list(merged)


def _resize(image: np.ndarray, scale: float) -> np.ndarray:
    """Float [0, 1] RGB image resized by ``scale`` (area-averaging when shrinking)."""
    h, w = image.shape[:2]
    size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
    resized = Image.fromarray(_to_uint8(image)).resize(
        size, Image.Resampling.BOX if scale < 1 else Image.Resampling.BICUBIC
    )
    return np.asarray(resized).astype(np.float32) / 255.0


def _to_uint8(image: np.ndarray) -> np.ndarray:
    return np.asarray(np.clip(np.round(image * 255.0), 0, 255).astype(np.uint8))


def _drop_duplicate_regions(
    regions: List[CoherentRegion], overlap: float = 0.5
) -> List[CoherentRegion]:
    """Most significant first, keeping one region per copy.

    Several search passes (scales, the rotation search) can each find the same
    copy. Counting it once matters for anything that counts regions: the
    report, provenance links, FDR across searches. A region is a duplicate
    when its source box overlaps a stronger region's on the same target by
    more than ``overlap`` (intersection over union) and their target boxes
    meet; one source found at two places in the target is two copies.
    """
    kept: List[CoherentRegion] = []
    for region in sorted(regions, key=lambda r: (r.log10_nfa, -len(r.matches))):
        duplicate = False
        for other in kept:
            if other.image_id != region.image_id:
                continue
            if (
                _box_iou(region.source_bbox, other.source_bbox) > overlap
                and _box_iou(region.target_bbox, other.target_bbox) > 0
            ):
                duplicate = True
                break
        if not duplicate:
            kept.append(region)
    return kept


def _box_iou(a, b) -> float:
    """Intersection over union of two (x, y, w, h) boxes."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    inter = max(0, min(ax + aw, bx + bw) - max(ax, bx)) * max(
        0, min(ay + ah, by + bh) - max(ay, by)
    )
    return float(inter / (aw * ah + bw * bh - inter))


def _accept_further_copies(
    regions: List[CoherentRegion], slack: float, overlap: float = 0.5
) -> None:
    """Score regions again without the competition from copies already found.

    With copies A, B and C, the pairs A-B and A-C compete, and the ratio test
    takes that for repeating texture. Only B-C faces no competition. Once B-C is
    accepted, A-B and A-C are one finding seen twice, so neither counts against
    the other any more. An offset that leads anywhere else still does, which
    keeps real texture out. Repeats until nothing new is accepted.
    """
    accepted = [r for r in regions if r.significant]
    waiting = [r for r in regions if not r.significant and r.support and r.n_tests]
    while waiting:
        # Known copies as (box, shift to the other copy), both ways round.
        copies = [
            (box, sign * np.asarray(r.offset, dtype=float))
            for r in accepted
            if not r.mirrored
            for box, sign in ((r.source_bbox, 1), (r.target_bbox, -1))
        ]
        added = []
        for r in waiting:
            assert r.support and r.n_tests and r.rivals is not None
            offset = np.asarray(r.offset, dtype=float)
            known = [
                offset + d
                for box, d in copies
                if _box_iou(box, r.target_bbox) > overlap
            ]
            if not r.mirrored:
                known += [
                    d for box, d in copies if _box_iou(box, r.source_bbox) > overlap
                ]
            if not known:
                continue
            distance = np.abs(r.rivals[:, None, :2] - np.array(known)).max(axis=2)
            rate = r.rivals[distance.min(axis=1) > slack, 2].max(initial=0.0)
            k, n, p = r.support
            score = log10_nfa(k, n, max(p, float(rate)), r.n_tests)
            if score < r.max_log10_nfa:
                r.log10_nfa = score
                added.append(r)
        if not added:
            return
        accepted += added
        waiting = [r for r in waiting if not r.significant]


def _connected_parts(rows: np.ndarray, xy: np.ndarray, gap: int) -> List[np.ndarray]:
    """Split ``rows`` (at least one) into groups whose positions ``xy`` link up within about ``gap`` pixels.

    Positions are binned into gap-sized cells and cells touching (8-neighbours)
    are joined, so two patches link when their cells are adjacent: closer than
    one gap always, up to two gaps apart at most.
    """
    cells = xy // gap
    lo = cells.min(axis=0)
    grid = np.zeros(tuple((cells.max(axis=0) - lo + 1)[::-1]), dtype=bool)
    grid[cells[:, 1] - lo[1], cells[:, 0] - lo[0]] = True
    labels, n = ndimage.label(grid, np.ones((3, 3), int))
    if n == 1:
        return [rows]
    which = labels[cells[:, 1] - lo[1], cells[:, 0] - lo[0]]
    order = np.argsort(which, kind="stable")
    bounds = np.cumsum(np.bincount(which)[1:])[:-1]
    return np.split(rows[order], bounds)


def _turns_onto_itself(region, min_turn: float = np.radians(10)) -> bool:
    """A rotated self-match whose turn pivots on a point inside both of its boxes.

    A real copy-move moves the copy somewhere else, so the pivot of the
    rigid transform lies between the two copies. A rotationally symmetric
    object matching itself turned has its pivot at its own centre.
    """
    if region.mirrored or abs(region.rotation) < min_turn:
        return False
    c, s = np.cos(region.rotation), np.sin(region.rotation)
    pivot = np.linalg.solve(
        np.eye(2) - np.array([[c, -s], [s, c]]),
        np.asarray(region.offset, dtype=np.float64),
    )

    def inside(box):
        x, y, w, h = box
        return x <= pivot[0] <= x + w and y <= pivot[1] <= y + h

    return bool(inside(region.source_bbox) and inside(region.target_bbox))


def _halves_touch(region, max_gap: int, max_shift: int = 2) -> bool:
    """Source and target sit side by side on the same rows: two halves of one symmetric object.

    A left-right symmetric object mirrors about a vertical axis, so its halves
    line up row for row (vertical shift within ``max_shift``) and meet at the
    axis. ``max_gap`` is the self-match minimum offset: patches that close to
    the axis can't match across it, which leaves a gap that wide.
    """
    sx, sy, sw, sh = region.source_bbox
    tx, ty, tw, th = region.target_bbox
    gap = max(tx - (sx + sw), sx - (tx + tw))
    return bool(
        gap <= max_gap and abs(ty - sy) <= max_shift and abs(th - sh) <= 2 * max_shift
    )


def _wrap_angle(angle):
    return (angle + np.pi) % (2 * np.pi) - np.pi


def _unclipped(patches: np.ndarray) -> np.ndarray:
    """(N, P) bool: pixels with no channel at 0 or 1 (one 8-bit level of slack either way)."""
    flat = patches.reshape(len(patches), -1, 3)
    return np.asarray(((flat > _CLIP_LOW) & (flat < _CLIP_HIGH)).all(axis=2))


def _pinned_channels(patches: np.ndarray) -> np.ndarray:
    """(N, 2, 3) bool: channels that sit at 0 (row 0) or at 1 (row 1) over the whole patch."""
    flat = patches.reshape(len(patches), -1, 3)
    return np.stack(
        [flat.max(axis=1) <= _CLIP_LOW, flat.min(axis=1) >= _CLIP_HIGH], axis=1
    )


def _usable_pixels(source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """(N, P) bool: pixel pairs with no channel clipped on either side.

    A recolor that saturates breaks the affine model on exactly those pixels; a
    clipped source channel corrupts every predicted target channel, so the
    whole pixel pair goes.

    A channel stuck at the same end over both whole patches (no blue at all, a
    fully saturated sky) is the exception: it's constant on both sides, which
    the model fits, and dropping its pixels would hide the patch altogether.
    """
    pinned = (_pinned_channels(source) & _pinned_channels(target)).any(axis=1)

    def clipped(patches):
        flat = patches.reshape(len(patches), -1, 3)
        return (flat <= _CLIP_LOW) | (flat >= _CLIP_HIGH)

    return np.asarray(
        (~(clipped(source) | clipped(target)) | pinned[:, None, :]).all(axis=2)
    )
