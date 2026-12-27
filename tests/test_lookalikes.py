"""Unrelated images that look alike must not be reported as matching.

The benchmark sets elsewhere hold few such pairs, which is how unrelated text
pages could match at 10^-20 without any test failing. Twenty pairs per family
run here. The families marked xfail are the known failures; the marks are
strict, so whatever fixes them has to take the mark out.
"""

import numpy as np
import pytest

from splicetrail.bench import calibration, runner
from splicetrail.bench.datasets import load
from splicetrail.bench.lookalikes import (
    COPY_SIZE,
    FAMILIES,
    NO_COPIES,
    make_lookalike,
)

PAIRS = 20
COPIES = 5


def _records(family, copy, count):
    return calibration.score_samples(
        [make_lookalike(family, i, copy) for i in range(count)]
    )


@pytest.mark.parametrize(
    "family",
    [
        pytest.param(
            "text",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="the same letters recur on every page: 20 of 20 pairs alarm",
            ),
        ),
        pytest.param(
            "blurred",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="neighbouring patches repeat each other: 20 of 20 pairs alarm",
            ),
        ),
        "smooth",
        "lattice",
    ],
)
def test_unrelated_pairs_raise_no_alarm(family):
    records = _records(family, copy=False, count=PAIRS)
    alarms = [
        i for i, r in enumerate(records) if any(region.strong for region in r.regions)
    ]
    assert alarms == []


# Not here: smooth, where only 3 of 20 copies are found with an NFA below 10^-3.
@pytest.mark.parametrize("family", ["text", "blurred"])
def test_true_copies_are_still_found(family):
    """Rejecting the content altogether would pass the test above."""
    records = _records(family, copy=True, count=COPIES)
    missed = [
        i
        for i, r in enumerate(records)
        if not any(g.strong and g.on_splice and g.right_source for g in r.regions)
    ]
    assert missed == []


class TestGenerator:
    @pytest.mark.parametrize("family", sorted(FAMILIES))
    def test_pairs_depend_only_on_their_arguments(self, family):
        first = make_lookalike(family, 3, copy=False)
        again = make_lookalike(family, 3, copy=False)
        other = make_lookalike(family, 4, copy=False)
        assert np.array_equal(first.donor, again.donor)
        assert np.array_equal(first.tampered, again.tampered)
        assert not np.array_equal(first.donor, other.donor)
        assert not np.array_equal(first.donor, first.tampered)
        assert first.label == 0 and not first.mask.any()

    def test_copy_is_the_donor_block(self):
        sample = make_lookalike("blurred", 0, copy=True)  # the family without noise
        sx, sy, w, h = sample.params["donor_region"]
        dx, dy = sample.params["bbox"][:2]
        assert (w, h) == COPY_SIZE and sample.mask.sum() == w * h
        assert np.array_equal(
            sample.tampered[dy : dy + h, dx : dx + w],
            sample.donor[sy : sy + h, sx : sx + w],
        )

    def test_no_copies_where_a_block_fits_everywhere(self):
        with pytest.raises(ValueError, match="no true copies"):
            make_lookalike("same_lattice", 0, copy=True)
        samples = load("lookalikes", n=1, negatives=1)
        assert len(samples) == 2 * len(FAMILIES) - len(NO_COPIES)

    def test_jpeg_error_is_allowed_for_on_both_sides(self):
        source, donor = calibration._jpeg_sigmas(
            make_lookalike("text", 0, copy=False, jpeg_quality=80)
        )
        assert source == donor > 0


def test_a_region_must_point_at_the_place_the_copy_came_from():
    sample = make_lookalike("text", 0, copy=True)
    (right,) = calibration.score_samples([sample])
    assert any(g.on_splice and g.right_source for g in right.regions)
    x, y, w, h = sample.params["donor_region"]
    sample.params["donor_region"] = (x + 30, y, w, h)
    (wrong,) = calibration.score_samples([sample])
    assert any(g.on_splice for g in wrong.regions)
    assert not any(g.strong and g.right_source for g in wrong.regions)


def test_right_source_holds_for_matches_on_the_shrunk_donor():
    """Smooth pair 17 is found only on the donor shrunk to 0.75."""
    (record,) = calibration.score_samples([make_lookalike("smooth", 17, copy=True)])
    assert any(g.strong and g.on_splice and g.right_source for g in record.regions)


def test_family_table_counts_only_strong_regions():
    R, S = calibration.RegionRecord, calibration.SampleRecord
    records = [
        S(label=0, regions=[R(-2.0, False)]),  # a candidate, not an alarm
        S(label=0, regions=[R(-5.0, False), R(-4.0, False)]),
        S(label=1, regions=[R(-9.0, True)]),
        S(label=1, regions=[R(-9.0, False)]),  # found something, but not the copy
        S(label=1, regions=[R(-9.0, True, right_source=False)]),
        S(label=0),
    ]
    families = ["text"] * 5 + ["same_lattice"]

    class Sample:
        def __init__(self, family):
            self.params = {"family": family}

    text, lattice = calibration.family_table([Sample(f) for f in families], records)
    assert (text["alarms"], text["unrelated"]) == (1, 2)
    assert (text["found"], text["copies"]) == (1, 3)
    assert text["worst_log10_nfa"] == -5.0
    assert (lattice["alarms"], lattice["copies"]) == (0, 0)
    table = calibration.format_family_table([text, lattice])
    assert "1 of 2" in table and "0 of 1" in table


def test_runner_reports_each_family(monkeypatch, capsys):
    monkeypatch.setattr(
        runner, "load", lambda name, **kw: load(name, families=["lattice"], **kw)
    )
    report = runner.main(
        ["--dataset", "lookalikes", "--n", "1", "--negatives", "1", "--no-baselines"]
    )
    assert [row["family"] for row in report["families"]] == ["lattice"]
    assert "Per family" in capsys.readouterr().out


def test_runner_has_no_copy_move_lookalikes(capsys):
    with pytest.raises(SystemExit) as error:
        runner.main(["--dataset", "lookalikes", "--task", "copymove"])
    assert error.value.code == 2
    assert "no copy-move variant" in capsys.readouterr().err
