"""Copies the search used to miss without saying so."""

import io

import numpy as np
import pytest
from PIL import Image
from scipy import ndimage

from splicetrail.engine import _accept_further_copies
from splicetrail import Config, ForensicsEngine
from splicetrail.aggregation.heatmap import Match
from splicetrail.verification.coherence import CoherentRegion, find_rigid_regions


def _texture(seed, size, smooth=1.0):
    """Photo-like colour texture: smoothed noise plus a little sensor noise."""
    rng = np.random.RandomState(seed)
    grey = ndimage.gaussian_filter(rng.randn(size, size), smooth)
    grey /= grey.std()
    tint = ndimage.gaussian_filter(rng.randn(size, size, 3), (12, 12, 0))
    tint /= tint.std()
    image = 128 + 32 * grey[..., None] + 14 * tint + rng.randn(size, size, 3)
    return np.clip(np.round(image), 3, 252).astype(np.uint8)


def _jpeg(image, quality):
    buffer = io.BytesIO()
    Image.fromarray(image).save(buffer, "JPEG", quality=quality)
    return np.array(Image.open(buffer))


def _found(result):
    return {r.image_id for r in result.significant_regions}


def _turned_matches(image_id, seed, n=30, angle=0.4):
    """Matches that all agree on one rotation about the origin plus a shift."""
    rng = np.random.RandomState(seed)
    c, s = np.cos(angle), np.sin(angle)
    out = []
    for x, y in rng.randint(0, 60, (n, 2)):
        target = (int(round(c * x - s * y)) + 100, int(round(s * x + c * y)) + 50)
        out.append(Match((int(x), int(y)), target, 5, 0.5, image_id, rotation=angle))
    return out


def test_one_target_cant_use_up_the_region_budget_of_the_next():
    matches = _turned_matches("first", 0) + _turned_matches("second", 1)
    regions = find_rigid_regions(matches, max_regions=1)
    assert {r.image_id for r in regions} == {"first", "second"}


N_VERSIONS = 40


@pytest.fixture(scope="module")
def searched():
    donor, tampered = _texture(1, 80), _texture(2, 80)
    tampered[20:56, 30:66] = donor[30:66, 12:48]
    engine = ForensicsEngine(Config(pyramid_enabled=False))
    for i in range(N_VERSIONS):
        engine.index_target(_jpeg(donor, 60 + i % 36), f"v{i}")
    engine.index_target(_texture(3, 80), "unrelated")
    return engine, tampered


class TestManyVersions:
    def test_every_version_found(self, searched):
        engine, tampered = searched
        result = engine.match(tampered, return_heatmap=False)
        assert _found(result) == {f"v{i}" for i in range(N_VERSIONS)}
        nfas = [r.log10_nfa for r in result.coherent_regions]
        assert nfas == sorted(nfas)

    def test_target_ids_limits_the_search_itself(self, searched):
        engine, tampered = searched
        alone = ForensicsEngine(Config(pyramid_enabled=False))
        alone.index_target(_jpeg(_texture(1, 80), 60), "v0")
        expected = alone.match(tampered, return_heatmap=False).coherent_regions[0]

        result = engine.match(tampered, target_ids=["v0"], return_heatmap=False)
        assert _found(result) == {"v0"}
        got = result.coherent_regions[0].log10_nfa
        assert got == pytest.approx(expected.log10_nfa, abs=abs(expected.log10_nfa) / 5)

    def test_unknown_target_id_finds_nothing(self, searched):
        engine, tampered = searched
        assert not engine.match(tampered, target_ids=["nope"]).coherent_regions


@pytest.mark.parametrize("copies", [2, 3, 4])
@pytest.mark.parametrize("flip", [False, True])
def test_every_copy_of_a_cloned_patch_is_reported(copies, flip):
    image = _texture(5, 200)
    places = [(8, 10), (90, 20), (150, 140), (30, 130)][:copies]
    patch = _texture(6, 40)
    for x, y in places:
        image[y : y + 40, x : x + 40] = patch

    config = Config(flip_invariant=flip)
    result = ForensicsEngine(config).match_self(image)
    mask = result.localization.mask
    for x, y in places:
        assert mask[y : y + 40, x : x + 40].mean() > 0.8
    assert len(result.significant_regions) == copies * (copies - 1) // 2
    assert result.stats["significant_regions"] == len(result.significant_regions)


def test_repeating_texture_is_still_not_a_copy():
    tile = _texture(7, 20)
    noise = np.random.RandomState(0).normal(0, 3, (160, 160, 3))
    image = np.clip(np.tile(tile, (8, 8, 1)) + noise, 3, 252).astype(np.uint8)
    assert not ForensicsEngine().match_self(image).significant_regions


def test_two_places_in_the_donor_are_two_regions():
    donor, tampered = _texture(1, 140), _texture(2, 100)
    piece = _texture(3, 40)
    donor[10:50, 10:50] = donor[90:130, 80:120] = tampered[30:70, 20:60] = piece
    engine = ForensicsEngine(Config(flip_invariant=True, pyramid_enabled=False))
    engine.index_target(donor, "donor")
    assert len(engine.match(tampered).significant_regions) == 2


class TestStride:
    def test_copy_found_at_any_shift(self):
        donor = _texture(1, 100)
        engine = ForensicsEngine(Config(stride=2))
        engine.index_target(donor, "donor")
        for dx, dy in [(0, 0), (1, 0), (0, 1), (1, 1)]:
            tampered = _texture(2, 100)
            tampered[20 + dy : 60 + dy, 30 + dx : 70 + dx] = donor[40:80, 10:50]
            result = engine.match(tampered, return_heatmap=False)
            assert _found(result) == {"donor"}, (dx, dy)

    def test_targets_are_indexed_at_every_pixel(self):
        counts = {
            ForensicsEngine(Config(stride=s)).index_target(_texture(1, 60), "t")
            for s in (1, 2, 3)
        }
        assert len(counts) == 1

    def test_saved_index_reloads(self, tmp_path):
        donor, tampered = _texture(1, 100), _texture(2, 100)
        tampered[21:61, 30:70] = donor[40:80, 10:50]
        path = tmp_path / "donor.png"
        Image.fromarray(donor).save(path)
        engine = ForensicsEngine(Config(stride=2))
        engine.index_target(donor, "donor", image_path=str(path))
        engine.save(str(tmp_path / "idx"))
        loaded = ForensicsEngine.load(str(tmp_path / "idx"))
        assert _found(loaded.match(tampered, return_heatmap=False)) == {"donor"}

    def test_older_thinned_index_still_reloads(self, tmp_path, caplog):
        # Written by 0.4.0 and earlier: no index_stride, the index thinned too.
        import json

        donor, tampered = _texture(1, 100), _texture(2, 100)
        tampered[20:60, 30:70] = donor[40:80, 10:50]  # an even shift
        path = tmp_path / "donor.png"
        Image.fromarray(donor).save(path)
        engine = ForensicsEngine(Config(stride=2))
        engine._index_extractor.stride = 2
        engine.index_target(donor, "donor", image_path=str(path))
        engine.save(str(tmp_path / "idx"))
        state = json.loads((tmp_path / "idx.engine.json").read_text())
        del state["index_stride"]
        (tmp_path / "idx.engine.json").write_text(json.dumps(state))

        loaded = ForensicsEngine.load(str(tmp_path / "idx"))
        assert "re-index" in caplog.text
        assert _found(loaded.match(tampered, return_heatmap=False)) == {"donor"}


class TestSaturatedChannels:
    @pytest.mark.parametrize("level", [0, 255])
    @pytest.mark.parametrize("channel", [0, 1, 2])
    def test_copy_found_when_a_channel_is_stuck(self, channel, level):
        donor, tampered = _texture(1, 100), _texture(2, 100)
        donor[..., channel] = level
        tampered[20:60, 30:70] = donor[40:80, 10:50]
        engine = ForensicsEngine()
        engine.index_target(donor, "donor")
        assert _found(engine.match(tampered, return_heatmap=False)) == {"donor"}

    def test_recoloured_copy_found(self):
        donor, tampered = _texture(1, 100), _texture(2, 100)
        donor[..., 2] = 0
        piece = donor[40:80, 10:50] * np.array([0.85, 1.1, 1.0])
        tampered[20:60, 30:70] = np.clip(piece, 0, 255).astype(np.uint8)
        engine = ForensicsEngine()
        engine.index_target(donor, "donor")
        assert _found(engine.match(tampered, return_heatmap=False)) == {"donor"}

    def test_unrelated_images_without_blue_dont_match(self):
        for seed in range(3):
            a, b = _texture(20 + seed, 120), _texture(30 + seed, 120)
            a[..., 2] = b[..., 2] = 0
            engine = ForensicsEngine()
            engine.index_target(a, "a")
            assert not _found(engine.match(b, return_heatmap=False))


def _pair(source, target, rivals, found=False):
    """A copy-move region between two 60 px boxes; ``rivals`` are (dx, dy, rate)."""
    offset = (target[0] - source[0], target[1] - source[1])
    region = CoherentRegion(
        offset, [], (*source, 60, 60), (*target, 60, 60), 1.0, log10_nfa=5.0
    )
    region.support, region.n_tests = (40.0, 50.0, 1e-4), 1000.0
    region.rivals = np.array(rivals, dtype=float).reshape(-1, 3)
    if found:
        region.log10_nfa = -50.0
    return region


def test_copies_found_already_dont_compete():
    a, b, c = (0, 0), (200, 0), (0, 200)
    regions = [
        _pair(b, c, [], found=True),
        _pair(a, b, [(0, 200, 0.9)]),
        _pair(a, c, [(200, 0, 0.9)]),
    ]
    _accept_further_copies(regions, slack=7)
    assert all(r.significant for r in regions)


def test_texture_around_a_copy_isnt_let_in_with_it():
    # The copied area is itself repeating texture, so its patches also agree on
    # offsets that lead to no known copy. Touching a real copy proves nothing.
    a, b, texture = (0, 0), (200, 0), (90, 0)
    regions = [
        _pair(a, b, [], found=True),
        _pair(a, texture, [(200, 0, 0.9), (0, 90, 0.9)]),
        _pair(texture, b, [(-90, 90, 0.9)]),
    ]
    _accept_further_copies(regions, slack=7)
    assert [r.significant for r in regions] == [True, False, False]


class TestUncheckableTargets:
    """Targets that can't be checked mustn't take the places of those that can."""

    @pytest.mark.parametrize("fault", ["missing", "changed"])
    def test_they_do_not_hide_the_others(self, tmp_path, fault):
        donor, tampered = _texture(1, 100), _texture(2, 100)
        tampered[20:60, 30:70] = donor[40:80, 10:50]
        engine = ForensicsEngine()
        for i in range(30):
            # The first 27 are the closest to the copy, so they come up first.
            image = donor if i < 27 else _jpeg(donor, 85)
            path = tmp_path / f"{i}.png"
            Image.fromarray(image).save(path)
            engine.index_target(image, str(i), image_path=str(path))
        engine.save(str(tmp_path / "idx"))
        for i in range(27):
            path = tmp_path / f"{i}.png"
            if fault == "missing":
                path.unlink()
            else:
                Image.fromarray(donor[::-1]).save(path)
        loaded = ForensicsEngine.load(str(tmp_path / "idx"))
        result = loaded.match(tampered, return_heatmap=False)
        assert _found(result) == {"27", "28", "29"}
        skipped = {s["image_id"] for s in result.stats["skipped_targets"]}
        assert skipped == {str(i) for i in range(27)}

    def test_nothing_left_to_check(self, tmp_path):
        path = tmp_path / "a.png"
        Image.fromarray(_texture(1, 60)).save(path)
        engine = ForensicsEngine()
        engine.index_target(_texture(1, 60), "a", image_path=str(path))
        engine.save(str(tmp_path / "idx"))
        path.unlink()
        loaded = ForensicsEngine.load(str(tmp_path / "idx"))
        result = loaded.match(_texture(1, 60))
        assert not result.coherent_regions
        assert [s["image_id"] for s in result.stats["skipped_targets"]] == ["a"]

    def test_a_changed_file_is_read_once_until_it_changes_again(self, tmp_path):
        donor, tampered = _texture(1, 100), _texture(2, 100)
        tampered[20:60, 30:70] = donor[40:80, 10:50]
        path = tmp_path / "a.png"
        Image.fromarray(donor).save(path)
        original = path.read_bytes()
        engine = ForensicsEngine()
        engine.index_target(donor, "a", image_path=str(path))
        engine.save(str(tmp_path / "idx"))
        Image.fromarray(donor[::-1]).save(path)
        loaded = ForensicsEngine.load(str(tmp_path / "idx"))
        reads, reload = [], loaded._reload_or_reason
        loaded._reload_or_reason = lambda i: reads.append(i) or reload(i)
        for _ in range(3):
            stats = loaded.match(tampered, return_heatmap=False).stats
            assert stats["skipped_targets"] == [
                {"image_id": "a", "reason": "hash_mismatch"}
            ]
        assert reads == ["a"]
        path.write_bytes(original)
        assert _found(loaded.match(tampered, return_heatmap=False)) == {"a"}


def test_many_versions_take_few_rounds():
    donor, tampered = _texture(1, 50), _texture(2, 50)
    tampered[10:35, 20:45] = donor[20:45, 5:30]
    engine = ForensicsEngine()
    for i in range(100):
        engine.index_target(donor, str(i))
    searches, search = [], engine.index.search
    engine.index.search = lambda *a, **k: searches.append(1) or search(*a, **k)
    result = engine.match(tampered, return_heatmap=False)
    assert len(_found(result)) == 100
    assert len(searches) <= 5


def test_every_piece_is_reported_for_every_version():
    # A round finds more regions the more hits it asks for; none may be cut off.
    donor, tampered = _texture(1, 60), _texture(2, 60)
    for x, y in [(4, 4), (4, 36), (36, 4), (36, 36)]:
        tampered[y : y + 20, x : x + 20] = donor[40 - y : 60 - y, 40 - x : 60 - x]
    engine = ForensicsEngine()
    for i in range(60):
        engine.index_target(donor, str(i))
    regions = engine.match(tampered, return_heatmap=False).significant_regions
    assert len(regions) == 240


def test_message_when_only_the_reading_of_a_file_changed(tmp_path, caplog):
    donor = _texture(1, 80)
    path = tmp_path / "a.png"
    Image.fromarray(donor).save(path)
    engine = ForensicsEngine()
    # Same file, other pixels: what a version that scales it differently does.
    engine.index_target(donor[:, :70], "a", image_path=str(path))
    engine.save(str(tmp_path / "idx"))
    loaded = ForensicsEngine.load(str(tmp_path / "idx"))
    stats = loaded.match(donor, return_heatmap=False).stats
    assert stats["skipped_targets"][0]["reason"] == "patch_count_mismatch"
    assert "read its image differently" in caplog.text
    assert "changed on disk" not in caplog.text
