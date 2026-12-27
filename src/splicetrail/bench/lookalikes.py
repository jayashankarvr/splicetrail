"""Pairs that look alike without sharing a copied region.

The NFA assumes that patches of unrelated images match independently, at one
rate for the whole image. Text, blurred and smooth areas and repeating patterns
break that: one chance match brings its neighbours along. The other benchmark
sets hold few such pairs, so their zero false alarms say nothing about them.

Text, blurred and smooth pairs come with true copies of the same content. A
change that silences the unrelated pairs by rejecting the content loses those.
"""

from __future__ import annotations

import zlib
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy.ndimage import gaussian_filter

from splicetrail.bench._glyphs import HEIGHT, load_glyphs
from splicetrail.bench.synthetic import SpliceSample, _jpeg_roundtrip, _textured_image

SIZE = 128
# (width, height) of the block copied in the positives: a few words over two or
# three lines on the text pages.
COPY_SIZE = (72, 48)
# Sensor noise in grey levels, drawn separately for the two images.
NOISE = 1.5
# Blurring in an editor takes the noise out with the detail, so these get none.
NOISELESS = ("blurred",)


def _text(rng: np.random.RandomState) -> np.ndarray:
    """A page of random words: the font, size and line spacing are always the same."""
    glyphs = load_glyphs()
    page = np.zeros((SIZE, SIZE), dtype=np.uint8)
    letters = "abcdefghijklmnopqrstuvwxyz"
    for y in range(rng.randint(2, 8), SIZE - HEIGHT, 19):
        x = int(rng.randint(2, 10))
        while True:
            word = [glyphs[c] for c in rng.choice(list(letters), rng.randint(3, 8))]
            ink = np.concatenate(word, axis=1)
            if x + ink.shape[1] > SIZE:
                break
            page[y : y + HEIGHT, x : x + ink.shape[1]] = ink
            x += ink.shape[1] + 4
    return np.repeat(255.0 - page[:, :, None], 3, axis=2)


def _blurred(rng: np.random.RandomState) -> np.ndarray:
    """A textured image blurred by 3 px in an editor."""
    image = _textured_image(rng, SIZE, SIZE).astype(np.float64)
    return _stretch(gaussian_filter(image, (3, 3, 0)))


def _smooth(rng: np.random.RandomState) -> np.ndarray:
    """Slow shading, like sky, skin or a wall."""
    return _stretch(gaussian_filter(rng.rand(SIZE, SIZE, 3), (6, 6, 0)))


def _stretch(image: np.ndarray) -> np.ndarray:
    lo, hi = image.min(), image.max()
    return np.asarray(50 + 155 * (image - lo) / (hi - lo))


def _weave(rng: np.random.RandomState, period: float, angle: float) -> np.ndarray:
    y, x = np.mgrid[:SIZE, :SIZE].astype(float)
    u = np.cos(angle) * x + np.sin(angle) * y + rng.uniform(0, period)
    v = -np.sin(angle) * x + np.cos(angle) * y + rng.uniform(0, period)
    wave = np.sin(2 * np.pi * u / period) * np.sin(2 * np.pi * v / period)
    return np.asarray((120 + 45 * wave)[:, :, None] * rng.uniform(0.8, 1.0, 3))


def _pair_of(make: Callable) -> Callable:
    return lambda rng: (make(rng), make(rng))


def _lattice(rng: np.random.RandomState) -> Tuple[np.ndarray, np.ndarray]:
    """Two weaves whose periods differ by 5 to 15%: alike, but not the same."""
    period, angle = rng.uniform(7, 13), rng.uniform(0, 0.3)
    other = period * rng.uniform(1.05, 1.15)
    return _weave(rng, period, angle), _weave(rng, other, angle)


def _same_lattice(rng: np.random.RandomState) -> Tuple[np.ndarray, np.ndarray]:
    """One weave photographed twice, shifted. The pixels really do agree."""
    period, angle = rng.uniform(7, 13), rng.uniform(0, 0.3)
    return _weave(rng, period, angle), _weave(rng, period, angle)


# family -> two unrelated images of its kind
FAMILIES: Dict[str, Callable] = {
    "text": _pair_of(_text),
    "blurred": _pair_of(_blurred),
    "smooth": _pair_of(_smooth),
    "lattice": _lattice,
    "same_lattice": _same_lattice,
}
# A block cut from a weave fits the same weave in many places, so there is no
# single right answer to score a copy against.
NO_COPIES = ("lattice", "same_lattice")


def _finish(
    rng: np.random.RandomState, image: np.ndarray, noise: float, quality: Optional[int]
) -> np.ndarray:
    noisy = image + rng.normal(0, 1, image.shape) * noise
    out = np.clip(np.round(noisy), 0, 255).astype(np.uint8)
    return out if quality is None else _jpeg_roundtrip(out, quality)


def make_lookalike(
    family: str, index: int, copy: bool, seed: int = 0, jpeg_quality=None
) -> SpliceSample:
    """One pair of ``family``: unrelated, or with a block really copied across.

    The images depend only on the arguments, so adding a family or asking for
    more pairs leaves the existing ones as they were.
    """
    if copy and family in NO_COPIES:
        raise ValueError(f"the {family} family has no true copies")
    rng = np.random.RandomState([zlib.crc32(family.encode()), seed, index, int(copy)])
    donor, host = FAMILIES[family](rng)
    mask = np.zeros((SIZE, SIZE), dtype=bool)
    params = {
        "source": "lookalikes",
        "family": family,
        "index": index,
        "jpeg_quality": jpeg_quality,
        "donor_jpeg_quality": jpeg_quality,
    }
    if copy:
        w, h = COPY_SIZE
        sx, dx = (int(v) for v in rng.randint(0, SIZE - w + 1, 2))
        sy, dy = (int(v) for v in rng.randint(0, SIZE - h + 1, 2))
        host = host.copy()
        host[dy : dy + h, dx : dx + w] = donor[sy : sy + h, sx : sx + w]
        mask[dy : dy + h, dx : dx + w] = True
        params["donor_region"] = (sx, sy, w, h)
        params["bbox"] = (dx, dy, w, h)
    else:
        params["negative"] = True
    noise = 0.0 if family in NOISELESS else NOISE
    return SpliceSample(
        donor=_finish(rng, donor, noise, jpeg_quality),
        tampered=_finish(rng, host, noise, jpeg_quality),
        mask=mask,
        params=params,
        label=int(copy),
    )


def lookalikes(
    n: int,
    negatives: int = 0,
    seed: int = 0,
    jpeg_quality: Optional[int] = None,
    families: Optional[Sequence[str]] = None,
) -> List[SpliceSample]:
    """``n`` true copies and ``negatives`` unrelated pairs per family (see NO_COPIES)."""
    samples = []
    for family in families or FAMILIES:
        copies = 0 if family in NO_COPIES else n
        for copy, count in ((True, copies), (False, negatives)):
            samples += [
                make_lookalike(family, i, copy, seed, jpeg_quality)
                for i in range(count)
            ]
    return samples
