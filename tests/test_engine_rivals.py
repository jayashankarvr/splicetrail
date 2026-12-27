"""Which matches compete with a region for the second score."""

import numpy as np

from splicetrail import Config, ForensicsEngine
from splicetrail.aggregation.heatmap import MatchList
from splicetrail.verification.coherence import make_region, rotate_points


def _matches(engine, src, tgt, scale):
    n = len(src)
    return MatchList(
        engine._footprint(),
        np.asarray(src),
        np.asarray(tgt),
        np.full(n, 0.5),
        np.array(["t"] * n, dtype=object),
        np.asarray(scale, dtype=float),
        np.zeros(n),
    )


def test_the_same_place_on_a_smaller_level_does_not_compete():
    engine = ForensicsEngine()
    src = [(20, 30), (24, 30), (28, 34), (20, 30), (20, 30)]
    # Copied from 40 px to the right; the 4th match finds that place again on the
    # target's half-size level, the 5th another place on it.
    tgt = [(60, 30), (64, 30), (68, 34), (62, 32), (90, 30)]
    matches = _matches(engine, src, tgt, [1, 1, 1, 0.5, 0.5])
    region = make_region((40, 0), [matches[i] for i in range(3)], "t")
    elsewhere = engine._lands_elsewhere(matches, np.arange(5), region)
    assert elsewhere.tolist() == [False] * 4 + [True]


def test_a_turned_copy_does_not_compete_with_itself():
    engine = ForensicsEngine(Config(rotation_invariant=True))
    half = (engine._footprint() - 1) / 2.0
    src = np.array([(20, 20), (60, 20), (20, 60), (60, 60), (40, 40)])
    angle = np.radians(30)
    shift = np.array([50.0, 10.0])
    tgt = np.round(rotate_points(src + half, angle) + shift - half).astype(int)
    tgt[4] += (30, 0)
    matches = _matches(engine, src, tgt, np.ones(5))
    region = make_region((50, 10), [matches[i] for i in range(4)], "t")
    region.rotation = angle
    elsewhere = engine._lands_elsewhere(matches, np.arange(5), region)
    assert elsewhere.tolist() == [False] * 4 + [True]
