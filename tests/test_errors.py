"""Tests for error handling and edge cases."""

import numpy as np
import pytest

from splicetrail import ForensicsEngine, Config


class TestConfigValidation:
    def test_invalid_patch_size(self):
        with pytest.raises(ValueError, match="patch_size must be between 3 and 16"):
            Config(patch_size=17)
        with pytest.raises(ValueError, match="patch_size must be between 3 and 16"):
            Config(patch_size=2)

    def test_invalid_stride(self):
        with pytest.raises(ValueError, match="stride must be >= 1"):
            Config(stride=0)

    def test_invalid_probability(self):
        with pytest.raises(ValueError, match="min_probability must be 0-1"):
            Config(min_probability=1.5)

    def test_invalid_noise_sigma(self):
        with pytest.raises(ValueError, match="noise_sigma must be > 0"):
            Config(noise_sigma=0)

    def test_unreachable_entropy_threshold_rejected(self):
        # The old README example (3.0 bits on 3x3) silently dropped every patch.
        with pytest.raises(ValueError, match="nothing would pass"):
            Config(patch_size=3, entropy_threshold=3.0)
        Config(patch_size=3, entropy_threshold=2.0)

    def test_invalid_max_nfa(self):
        with pytest.raises(ValueError, match="max_nfa"):
            Config(max_nfa=0)

    # Every numeric field. NaN passes any comparison-based range check, and
    # infinity passes minimum-only ones.
    NUMERIC_FIELDS = [
        "patch_size",
        "stride",
        "entropy_threshold",
        "k_neighbors",
        "distance_threshold",
        "min_probability",
        "noise_sigma",
        "smoothing_sigma",
        "coherence_offset_tolerance",
        "coherence_min_cluster",
        "max_nfa",
        "ivf_nprobe",
        "ivf_train_size",
        "pyramid_min_size",
        "max_targets",
    ]

    def test_numeric_fields_list_is_complete(self):
        import dataclasses

        numeric = {
            f.name
            for f in dataclasses.fields(Config)
            if isinstance(getattr(Config(), f.name), (int, float))
            and not isinstance(getattr(Config(), f.name), bool)
        } | {
            "entropy_threshold",
            "max_targets",
        }  # None by default
        assert numeric == set(self.NUMERIC_FIELDS)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    @pytest.mark.parametrize("name", NUMERIC_FIELDS)
    def test_non_finite_rejected(self, name, value):
        with pytest.raises(ValueError, match=f"{name} must be a finite number"):
            Config(**{name: value})

    @pytest.mark.parametrize("name", ["query_scales", "pyramid_scales"])
    @pytest.mark.parametrize("value", [float("nan"), float("inf")])
    def test_non_finite_scale_rejected(self, name, value):
        with pytest.raises(ValueError, match=f"{name} must be a finite number"):
            Config(**{name: [1.0, value]})
        with pytest.raises(ValueError, match=f"{name} must be a finite number"):
            Config(**{name: (1.0, value)})

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "NaN", "Infinity"])
    def test_non_finite_env_rejected(self, monkeypatch, raw):
        monkeypatch.setenv("SPLICETRAIL_NOISE_SIGMA", raw)
        with pytest.raises(ValueError, match="SPLICETRAIL_NOISE_SIGMA.*finite"):
            Config()

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("SPLICETRAIL_PATCH_SIZE", "6")
        monkeypatch.setenv("SPLICETRAIL_ENTROPY_THRESHOLD", "1.5")
        config = Config()
        assert config.patch_size == 6 and config.entropy_threshold == 1.5

    def test_config_dict_roundtrip(self):
        config = Config(patch_size=4, max_nfa=0.1)
        assert Config.from_dict(config.to_dict()) == config

    def test_valid_config(self):
        config = Config(patch_size=4, stride=2, min_probability=0.7)
        assert config.patch_size == 4
        assert config.stride == 2


class TestImageValidation:
    def test_grayscale_rejected(self):
        engine = ForensicsEngine()
        grayscale = np.random.rand(50, 50).astype(np.float32)

        with pytest.raises(ValueError, match="Expected RGB image"):
            engine.index_target(grayscale, "test")

    def test_rgba_rejected(self):
        engine = ForensicsEngine()
        rgba = np.random.rand(50, 50, 4).astype(np.float32)

        with pytest.raises(ValueError, match="Expected RGB image"):
            engine.index_target(rgba, "test")

    def test_nan_image_rejected(self):
        engine = ForensicsEngine()
        image = np.random.rand(50, 50, 3).astype(np.float32)
        image[10, 10, 0] = np.nan

        with pytest.raises(ValueError, match="NaN or infinite"):
            engine.index_target(image, "test")

    def test_inf_image_rejected(self):
        engine = ForensicsEngine()
        image = np.random.rand(50, 50, 3).astype(np.float32)
        image[10, 10, 0] = np.inf

        with pytest.raises(ValueError, match="NaN or infinite"):
            engine.index_target(image, "test")

    @pytest.mark.parametrize("dtype", [np.float32, np.float64])
    def test_negative_values_rejected(self, dtype):
        # Shifted into [-1, 0]: max <= 1 used to pass float32 through as-is.
        image = (np.random.rand(50, 50, 3) - 1.0).astype(dtype)
        with pytest.raises(
            ValueError, match=r"expected values in \[0, 1\] or \[0, 255\]"
        ):
            ForensicsEngine().index_target(image, "test")
        with pytest.raises(ValueError, match="expected values in"):
            ForensicsEngine().match(image)

    @pytest.mark.parametrize("dtype", [np.float32, np.float64])
    def test_valid_float_ranges_still_accepted(self, dtype):
        engine = ForensicsEngine()
        for scale in (1.0, 255.0):
            image = (np.random.RandomState(0).rand(40, 40, 3) * scale).astype(dtype)
            out = engine._normalize_image(image)
            assert 0 <= out.min() and out.max() <= 1 + 1e-6

    def test_all_black_rejected(self):
        engine = ForensicsEngine()
        image = np.zeros((50, 50, 3), dtype=np.float64)

        with pytest.raises(ValueError, match="completely black"):
            engine.index_target(image, "test")


class TestEdgeCases:
    def test_empty_index_search(self):
        engine = ForensicsEngine()
        source = np.random.rand(20, 20, 3).astype(np.float32)

        result = engine.match(source)

        assert result.stats["total_matches"] == 0
        assert result.best_match is None

    def test_very_small_source(self):
        engine = ForensicsEngine(Config(patch_size=3, entropy_threshold=None))
        target = np.random.rand(50, 50, 3).astype(np.float32)
        source = np.random.rand(3, 3, 3).astype(np.float32)  # Minimum size

        engine.index_target(target, "target")
        result = engine.match(source)

        assert result.stats["source_patches"] == 1  # Exactly one patch

    def test_source_smaller_than_patch(self):
        engine = ForensicsEngine(Config(patch_size=5, entropy_threshold=None))
        target = np.random.rand(50, 50, 3).astype(np.float32)
        source = np.random.rand(3, 3, 3).astype(np.float32)  # Too small for 5x5

        engine.index_target(target, "target")
        result = engine.match(source)

        assert result.stats["source_patches"] == 0
