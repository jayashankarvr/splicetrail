"""Which matches compete with a region for the second score."""

from types import SimpleNamespace

import numpy as np
import pytest

from splicetrail import Config, ForensicsEngine
from splicetrail.aggregation.heatmap import MatchList
from splicetrail.bench.synthetic import make_recolored_splice
from splicetrail.verification.coherence import (
    CoherentRegion,
    make_region,
    rotate_points,
)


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


def test_a_region_found_on_a_smaller_level_does_not_compete_with_itself():
    engine = ForensicsEngine()
    src = np.array([(20, 30), (24, 30), (28, 34), (20, 30), (20, 30)])
    # Offset (10, 0) on the half-size level is place (60, 60) in the full-size target.
    tgt = [(60, 60), (68, 60), (76, 68), (60, 60), (100, 60)]
    matches = _matches(engine, src, tgt, [0.5, 0.5, 0.5, 1, 1])
    region = make_region((10, 0), [matches[i] for i in range(3)], "t")
    elsewhere = engine._lands_elsewhere(matches, np.arange(5), region)
    assert elsewhere.tolist() == [False] * 4 + [True]


@pytest.mark.parametrize("degrees", [0, 5, 30, 90])
def test_another_place_counts_in_full_when_the_target_is_turned(degrees):
    engine = ForensicsEngine(Config(rotation_invariant=True))
    half = (engine._footprint() - 1) / 2.0
    angle = np.radians(degrees)
    grid = np.arange(20, 60, 4)
    src = np.stack(np.meshgrid(grid, grid), axis=-1).reshape(-1, 2)
    n = len(src)
    places = [
        np.round(rotate_points(src + half, angle) + shift - half).astype(int)
        for shift in ((200.0, 100.0), (320.0, 170.0))
    ]
    both = np.concatenate([src, src])
    matches = _matches(engine, both, np.concatenate(places), np.ones(2 * n))
    region = make_region((200, 100), [matches[i] for i in range(n)], "t")
    region.rotation = angle
    candidates = SimpleNamespace(
        src_idx=np.tile(np.arange(n), 2),
        image_ids=matches.image_ids,
        offsets=np.concatenate(places) - both,
        matches=matches,
    )
    rivals = engine._competing_offsets(
        candidates, np.arange(n), (200, 100), "t", region=region
    )
    assert rivals[:, 2].max() == 1.0


@pytest.mark.parametrize(
    "extra", [{"query_scales": [1.0, 0.5]}, {"flip_invariant": True}]
)
def test_more_searches_raise_the_second_score_too(monkeypatch, extra):
    """Both scores grow by the same factor when one image is searched several times."""
    seen = []
    scale_tests = CoherentRegion.scale_tests

    def spy(region, factor):
        before = region.log10_nfa, region.rival_log10_nfa
        scale_tests(region, factor)
        seen.append((factor, before, (region.log10_nfa, region.rival_log10_nfa)))

    monkeypatch.setattr(CoherentRegion, "scale_tests", spy)
    sample = make_recolored_splice(seed=0)
    engine = ForensicsEngine(Config(**extra))
    engine.index_target(sample.donor, "t")
    result = engine.match(sample.tampered, return_heatmap=False)
    assert result.significant_regions and seen
    for factor, before, after in seen:
        assert factor > 1
        assert np.subtract(after, before) == pytest.approx(np.log10(factor))


def test_thorough_mode_raises_the_second_score_too():
    sample = make_recolored_splice(seed=0)
    engine = ForensicsEngine()
    engine.index_target(sample.donor, "t")
    searches = [engine.match(sample.tampered, return_heatmap=False) for _ in range(2)]
    regions = [r for search in searches for r in search.coherent_regions]
    before = [(r.log10_nfa, r.rival_log10_nfa) for r in regions]
    # Thorough mode puts its plain and its rotated search together with this.
    engine._combine_searches(searches, sample.tampered.shape[:2], False)
    after = [(r.log10_nfa, r.rival_log10_nfa) for r in regions]
    assert regions
    assert np.subtract(after, before) == pytest.approx(np.log10(2))


@pytest.mark.parametrize("turns", [0, 1])
@pytest.mark.parametrize("pastes", [1, 2])
def test_only_a_second_paste_competes_in_a_turned_target(turns, pastes):
    rng = np.random.RandomState(0)
    source, target = rng.randint(0, 255, (2, 128, 128, 3), np.uint8)
    source, target = (_smooth(x) for x in (source, target))
    block = source[40:88, 40:88]
    target[8:56, 8:56] = block
    if pastes == 2:
        target[72:120, 64:112] = block
    engine = ForensicsEngine(Config(rotation_invariant=True))
    engine.index_target(np.ascontiguousarray(np.rot90(target, turns)), "t")
    regions = engine.match(source, return_heatmap=False).significant_regions
    assert regions
    assert regions[0].repeated == (pastes == 2)


def _smooth(image):
    from scipy.ndimage import gaussian_filter

    x = gaussian_filter(image.astype(float), (1.2, 1.2, 0))
    x = (x - x.mean()) / x.std() * 45 + 128
    return np.clip(x, 0, 255).astype(np.uint8)
