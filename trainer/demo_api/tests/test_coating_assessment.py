from __future__ import annotations

import base64
import hashlib
import io
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from trainer.demo_api import coating_assessment as ca
from trainer.zone_engine import numerical
from trainer.zone_engine.contracts import HeightPng


def _png(raw_um: np.ndarray, blue: np.ndarray) -> bytes:
    """원시 두께(µm)와 B 채널로 TSB 높이맵 PNG를 만든다."""
    code = np.rint(np.asarray(raw_um, dtype=np.float64) / 20000.0 * 65025.0).astype(np.int64)
    pixels = np.stack([code // 255, code % 255, blue, np.full(code.shape, 255)], axis=-1).astype(np.uint8)
    stream = io.BytesIO()
    Image.fromarray(pixels, "RGBA").save(stream, format="PNG")
    return stream.getvalue()


def _zone(raw_um: float, *, count: int = 16, unpainted: int = 0, **kwargs):
    surface = np.full((1, count + unpainted), raw_um)
    surface[0, count:] = 0.0
    return ca.assess_zone(surface, np.ones(surface.shape, bool), **kwargs)


def test_matches_the_engine_height_png_path() -> None:
    rng = np.random.default_rng(20261112)
    raw_um = rng.uniform(0.0, 600.0, (64, 64))
    blue = np.where(rng.random((64, 64)) < 0.2, 0, 255)
    yy, xx = np.mgrid[:64, :64]
    mask = ((yy - 33) ** 2 + (xx - 29) ** 2 < 380) & (rng.random((64, 64)) > 0.1)
    png = _png(raw_um, blue)

    mine = ca.assess_zone(ca.painted_surface_from_png(png), mask, 160.0)

    spec = HeightPng.model_validate({
        "data_base64": base64.b64encode(png).decode("ascii"), "sha256": hashlib.sha256(png).hexdigest(),
        "encoding": "rg16_b8", "basis": "current_round", "width": 64, "height": 64, "origin": "top_left",
        "crop": {"x0": 0, "y0": 0, "width": 64, "height": 64, "atlas_width": 64, "atlas_height": 64}})
    theirs = numerical.assess_zone(numerical.place_crop(numerical.decode_height_png(spec), spec), mask, 160.0)["quality"]

    assert mine is not None and theirs["grade"] is not None and 0.0 < theirs["unpainted_fraction"] < 1.0
    # Decoding and physical statistics stay identical; public range policy is now separate.
    for key in ("painted_mean_um", "painted_pixel_count", "zone_pixel_count", "unpainted_fraction"):
        assert mine[key] == theirs[key], key
    assert mine["normal_band_um"] == [160, 200]
    assert sum(mine["six_band_counts"].values()) == mine["painted_pixel_count"]


def test_correction_follows_the_author_oracle() -> None:
    empty = _zone(10.5, count=1)
    assert (empty["grade"], empty["status"], empty["painted_mean_um"]) == (None, None, None)
    assert empty["reason_code"] == "no_valid_painted_pixels"
    assert (empty["unpainted_fraction"], empty["gate_status"]) == (1.0, "needs_more")
    for raw_um, mean_um, grade in [(170.0, 160.0, "normal"), (250.0, 240.0, "above"), (1700.0, 1600.0, "above")]:
        result = _zone(raw_um, count=1)
        assert (result["painted_mean_um"], result["grade"]) == (mean_um, grade)
    assert _zone(169.9, count=1)["grade"] == "below"


def test_zone_area_partitions_measure_painted_below_the_lower_limit_separately_from_unpainted() -> None:
    # The last pixel is outside the Zone. The two normal-boundary pixels are included.
    surface = np.array([[0.0, 10.5, 11.0, 149.0, 150.0, 195.0, 196.0, 210.0, 220.0]])
    mask = np.array([[True, True, True, True, True, True, True, True, False]])
    result = ca.assess_zone(surface, mask, min_thickness_um=140.0, max_thickness_um=185.0)

    assert result is not None
    assert [result[key] for key in ("unpainted_percent", "underpaint_percent",
                                    "normal_band_percent", "overpaint_percent")] == [25.0] * 4
    assert result["coverage_percent"] == 50.0
    assert result["gate_status"] == "needs_more"


def test_missing_target_uses_160_and_says_so() -> None:
    default = _zone(171.0)
    assert (default["target_thickness_um"], default["target_basis"]) == (160.0, "default_target")
    assert (default["grade"], default["status"], default["painted_mean_um"]) == ("normal", "normal", 161.0)
    assert (default["unpainted_fraction"], default["coverage_percent"], default["gate_status"]) == (0.0, 100.0, "complete")
    assert default["six_band_counts"]["from_1_0t_to_lt_1_5t"] == 16
    assert default["normal_band_um"] == [160.0, 200.0]

    explicit = _zone(171.0, target_um=200.0)
    assert (explicit["target_thickness_um"], explicit["target_basis"]) == (200.0, "session_target")
    assert (explicit["grade"], explicit["status"]) == ("below", "under_app")
    assert (explicit["coverage_percent"], explicit["gate_status"]) == (0.0, "needs_more")
    assert ca.resolve_target(None) == (160.0, "default_target")


def test_gate_uses_completion_percent_while_grade_uses_painted_mean() -> None:
    short = _zone(171.0, count=84, unpainted=16)
    assert (short["grade"], short["completion_percent"], short["gate_status"]) == ("normal", 84.0, "needs_more")
    assert _zone(171.0, count=85, unpainted=15)["gate_status"] == "complete"
    thick = _zone(251.0, count=85, unpainted=15)
    assert (thick["grade"], thick["coverage_percent"], thick["overpaint_percent"]) == ("above", 85.0, 85.0)
    assert thick["gate_status"] == "complete"
    thick_half = _zone(1600.0, count=50, unpainted=50)
    assert (thick_half["completion_percent"], thick_half["gate_status"]) == (50.0, "overpaint_risk")
    # 목표의 절반만 쌓인 면: 채운 면적은 0%, 진행률은 50%
    half = _zone(90.0)
    assert (half["coverage_percent"], half["completion_percent"]) == (0.0, 50.0)


def test_gate_compares_unrounded_progress() -> None:
    short = _zone(145.95)
    assert short["completion_percent"] == pytest.approx(84.96875)
    assert short["gate_status"] == "needs_more"
    reached = _zone(171.0, count=85, unpainted=15)
    assert reached["completion_percent"] == 85.0
    assert reached["gate_status"] == "complete"


def test_old_png_without_blue_channel_is_not_all_unpainted() -> None:
    raw_um = np.full((4, 4), 200.0)
    old = ca.painted_surface_from_png(_png(raw_um, np.zeros((4, 4), int)))
    assert old.shape == (4, 4) and (old > 0).all()

    blue = np.full((4, 4), 255)
    blue[0, :] = 0
    mixed = ca.painted_surface_from_png(_png(raw_um, blue))
    assert (mixed[0] == 0).all() and (mixed[1:] > 0).all()


def test_unreadable_height_png_raises_value_error() -> None:
    gray = io.BytesIO()
    Image.new("L", (4, 4), 9).save(gray, format="PNG")
    jpeg = io.BytesIO()
    Image.new("RGB", (4, 4), (9, 9, 9)).save(jpeg, format="JPEG")
    for raw in (b"not a png", gray.getvalue(), jpeg.getvalue()):
        with pytest.raises(ValueError):
            ca.painted_surface_from_png(raw)


def test_cropping_to_the_zone_box_keeps_the_numbers() -> None:
    rng = np.random.default_rng(7)
    surface = rng.uniform(0.0, 500.0, (9, 13))
    mask = rng.random((9, 13)) > 0.3
    big_surface = rng.uniform(0.0, 500.0, (40, 50))
    big_mask = np.zeros((40, 50), bool)
    big_surface[11:20, 17:30] = surface
    big_mask[11:20, 17:30] = mask
    assert ca.assess_zone(big_surface, big_mask, 160.0) == ca.assess_zone(surface, mask, 160.0)


def test_session_mean_is_weighted_by_painted_area() -> None:
    summary = ca.session_summary([_zone(110.0, count=10), _zone(210.0, count=30), _zone(0.0, count=10)])
    assert summary["painted_mean_um"] == 175.0
    assert summary["grade_counts"] == {"below": 1, "normal": 1, "above": 0, "none": 1}
    assert (summary["zone_count"], summary["painted_pixel_count"], summary["zone_pixel_count"]) == (3, 40, 50)
    assert summary["unpainted_fraction"] == 0.2
    assert sum(summary["six_band_counts"].values()) == 40
    assert (summary["target_thickness_um"], summary["target_basis"]) == (160.0, "default_target")
    assert ca.session_summary([])["painted_mean_um"] is None


def test_adjustments_follow_the_grade_and_need_samples() -> None:
    kind = "quality_rule_candidate"
    below = _zone(100.0, speed_mm_s=[400.0])
    assert below["adjustments"] == [
        {"variable": "speed_mm_s", "direction": "decrease", "priority": 1, "evidence_kind": kind}]
    assert below["adjustment_reason"] is None
    above = _zone(300.0, speed_mm_s=[400.0], distance_mm=[260.0])
    assert above["adjustments"] == [
        {"variable": "speed_mm_s", "direction": "increase", "priority": 1, "evidence_kind": kind},
        {"variable": "distance_mm", "direction": "increase", "priority": 2, "evidence_kind": kind}]
    normal = _zone(171.0, speed_mm_s=[400.0])
    assert (normal["adjustments"], normal["adjustment_reason"]) == ([], "normal_grade_no_corrective_candidate")
    missing = _zone(100.0)
    assert (missing["adjustments"], missing["adjustment_reason"]) == ([], "behavior_evidence_missing")
    assert _zone(0.0, speed_mm_s=[400.0])["adjustment_reason"] == "no_valid_painted_pixels"


def test_display_edges_match_the_public_inclusive_range() -> None:
    assert len(ca.BAND_LABELS) == len(numerical.SIX_BAND_KEYS)
    assert ca.normal_band_um(160.0) == [160.0, 200.0]
    assert ca.band_edges_um(160.0) == [144.0, 160.0, 200.0, 320.0, 400.0]
    for target in (160.0, 200.0, 137.3):
        band = ca.normal_band_um(target)
        assert ca.assess_readings([band[0]], target)["grade"] == "normal"
        assert ca.assess_readings([band[0] - .01], target)["grade"] == "below"
        assert ca.assess_readings([band[1]], target)["grade"] == "normal"
        assert ca.assess_readings([band[1] + .01], target)["grade"] == "above"
        for index, edge in enumerate(ca.band_edges_um(target)):
            at = ca.band_counts(np.array([edge]), target)
            under = ca.band_counts(np.array([np.nextafter(edge, 0)]), target)
            # Upper boundary itself remains in the normal band.
            assert at[numerical.SIX_BAND_KEYS[index if index == 2 else index + 1]] == 1
            assert under[numerical.SIX_BAND_KEYS[index]] == 1


def test_session_target_reads_the_stored_basis() -> None:
    assert ca.session_target(None) is None
    assert ca.session_target(SimpleNamespace(target_thickness_um=160.0, target_basis="default_target")) is None
    assert ca.session_target(SimpleNamespace(target_thickness_um=160.0, target_basis="session_target")) == 160.0
    assert ca.session_target(SimpleNamespace(target_thickness_um=160.0)) == 160.0


def test_trainee_sentences_use_no_internal_words() -> None:
    rows = [ca.zone_row("1", "3", assessment) for assessment in (
        _zone(108.0, count=22, unpainted=3, speed_mm_s=[400.0], distance_mm=[260.0]),
        _zone(181.0), _zone(311.0, count=97, unpainted=3), _zone(0.0))]
    assert set(rows[0]) == {
        "zone_id", "map_num", "status", "grade", "thickness_um", "target_thickness_um", "target_basis",
        "normal_band_um", "unpainted_fraction", "six_band_counts", "coverage_percent", "overpaint_percent",
        "completion_percent", "gate_status", "adjustments", "adjustment_reason"}
    assert (rows[0]["map_num"], rows[0]["zone_id"], rows[0]["thickness_um"]) == (1, "3", 98.0)
    assert (rows[3]["thickness_um"], rows[3]["status"], rows[3]["grade"]) == (None, None, None)

    phrases = [ca.grade_phrase(row) for row in rows]
    assert phrases == ["저도막(칠한 곳 평균 98µm, 미도장 12%)", "정상(칠한 곳 평균 171µm, 미도장 0%)",
                       "과도막(칠한 곳 평균 301µm, 미도장 3%)", "칠한 곳 없음(미도장 100%)"]
    adjustment = ca.adjustment_sentence(rows[0]["adjustments"])
    assert adjustment == "조절 후보: 이동 속도를 낮추는 쪽, 이격거리를 줄이는 쪽(원인 미확정)."
    assert ca.adjustment_sentence([]) is None
    distribution = ca.distribution_sentence(
        dict(zip(numerical.SIX_BAND_KEYS, (10, 10, 50, 20, 5, 5), strict=True)))
    assert distribution == "칠한 면적의 두께 분포: 저도막 20%, 정상 50%, 과도막 30%."
    assert ca.distribution_sentence(rows[3]["six_band_counts"]) is None
    assert ca.basis_label(160.0, "default_target") == "기본 목표 160µm 기준"
    assert ca.basis_label(200.0, "session_target") == "세션 목표 200µm 기준"
    assert ca.OVER_PHRASE == "정상범위 상한 초과"
    assert "기본 160~200µm" in ca.RULE_NOTE and "경계 포함" in ca.RULE_NOTE
    assert ca.GRADE_SHORT_LABELS == {"below": "하한 미만", "normal": "정상", "above": "상한 초과", "none": "미도장"}

    for text in (*phrases, adjustment, distribution, ca.RULE_NOTE, ca.basis_label(160.0, "default_target")):
        assert not any(word in text for word in ("픽셀", "화소", "마스크", "revision"))


def test_mean_next_to_the_target_is_not_written_as_the_target() -> None:
    """평균 159.6을 '160µm'로 적으면 목표 160에 '저도막'이 모순으로 읽힌다. 그때만 소수 한 자리로 적는다."""
    row = ca.zone_row("1", "3", _zone(169.6))
    assert (row["grade"], row["thickness_um"]) == ("below", 159.6)
    assert ca.grade_phrase(row) == "저도막(칠한 곳 평균 159.6µm, 미도장 0%)"
    assert [ca.mean_text(mean, 160.0) for mean in (98.0, 159.4, 160.0, 160.3, 240.2)] == ["98", "159", "160", "160.3", "240"]
    # 159.95 이상은 반올림하면 목표와 같아진다. 행은 내리고, 표기도 목표 아래로 적는다. 정수는 사사오입이다.
    assert [ca.mean_text(mean, 160.0) for mean in (159.96, 159.9, 154.5)] == ["159.9", "159.9", "155"]


def test_below_row_is_floored_so_it_never_reaches_the_target_or_rounds_twice() -> None:
    near = ca.zone_row("1", "3", ca.assess_zone(np.array([[170.0] * 99 + [166.0]]), np.ones((1, 100), bool)))
    assert (near["grade"], near["thickness_um"]) == ("below", 159.9)
    assert ca.grade_phrase(near) == "저도막(칠한 곳 평균 159.9µm, 미도장 0%)"
    thin = ca.zone_row("1", "3", ca.assess_zone(np.array([[171.0] * 95 + [20.0] * 5]), np.ones((1, 100), bool)))
    assert (thin["thickness_um"], ca.mean_text(thin["thickness_um"], 160.0)) == (153.4, "153")


def test_mismatched_or_empty_mask_returns_none() -> None:
    surface = np.full((4, 4), 171.0)
    assert ca.assess_zone(surface, np.ones((4, 5), bool)) is None
    assert ca.assess_zone(surface, np.zeros((4, 4), bool)) is None


def test_behavior_by_zone_collects_sequence_averages() -> None:
    bodies = [
        {"zone_id": "3", "sequence_result": {"avg_speed_mms": 450, "avg_distance_mm": 260.0}},
        {"zone_id": 3, "sequence_result": {"avg_speed_mms": 410.0, "avg_distance_mm": None}},
        {"zone_id": "4", "sequence_result": {"avg_speed_mms": float("nan"), "avg_distance_mm": -1.0}},
        {"zone_id": "-1", "sequence_result": {"avg_speed_mms": 300.0}},
        {"zone_id": "0", "sequence_result": {"avg_speed_mms": 300.0}},
        {"zone_id": "", "sequence_result": {"avg_speed_mms": 300.0}},
        {"zone_id": "5"},
    ]
    samples = ca.behavior_by_zone(bodies)
    assert samples["3"] == {"speed_mm_s": [450.0, 410.0], "distance_mm": [260.0]}
    assert not {"-1", "0", ""} & set(samples)
    assert not any(samples.get(zone, {}).get(name) for zone in ("4", "5") for name in ("speed_mm_s", "distance_mm"))


def test_readings_are_graded_without_the_dead_volume() -> None:
    result = ca.assess_readings([150, 158, 171], 160)
    assert result["grade"] == "below"
    assert result["painted_mean_um"] == pytest.approx(159.667, abs=1e-3)
    assert result["six_band_counts"] == {
        **{key: 0 for key in numerical.SIX_BAND_KEYS},
        "from_0_9t_to_lt_1_0t": 2, "from_1_0t_to_lt_1_5t": 1}
    assert result["point_grades"] == ["below", "below", "normal"]
    # 10 µm를 뺐다면 155로 below가 된다.
    single = ca.assess_readings([165], 160)
    assert single["grade"] == "normal"
    assert single["painted_mean_um"] == pytest.approx(165)


def test_readings_match_the_public_band_rule() -> None:
    values = np.random.default_rng(7).uniform(1, 500, 100)
    assert ca.assess_readings(values, 160)["six_band_counts"] == ca.band_counts(values, 160.0)


def test_readings_carry_adjustment_candidates() -> None:
    result = ca.assess_readings([100, 110, 120], 160, speed_mm_s=[450, 460])
    assert {"variable": "speed_mm_s", "direction": "decrease"}.items() <= result["adjustments"][0].items()
    assert result["adjustments"][0]["evidence_kind"] == "quality_rule_candidate"


def test_readings_reject_an_empty_list() -> None:
    with pytest.raises(ValueError):
        ca.assess_readings([])
