"""v2.5 telemetry storage and sequence analysis, sharing one immutable sequence key.

Telemetry stores the TSB body; analyze-sequence additionally evaluates guidance,
order/direction and coating progress. The same body may be sent to both paths.
Conflicting content and late new sequence IDs return 409 before engine mutations.
Analysis outcomes persist so retries never advance smoothing or coating twice.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Final, Iterator, Literal, Protocol

from anyio import to_thread
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from trainer.demo_api import coating_assessment
from trainer.demo_api.coating_progress import CROP_PLACEMENT_VERSION
from trainer.demo_api.monitor import MonitorRecorder
from trainer.demo_api.anomaly_stream import AnomalyBroadcaster
from trainer.demo_api.sequence_analysis import SequenceDecision, gate_sequence_decision
from trainer.demo_api.sequence_store import NON_CONTENT_FIELDS, SequenceStore
from trainer.demo_api.telemetry_contracts import (
    AnalyzeSequenceData,
    AnalyzeSequenceRequest,
    AnalyzeSequenceResponse,
    CoatingFeedback,
    CoatingProgress,
    EngineFeedback,
    GuideItem,
    RecommendedZone,
    SequenceDataAck,
    SequenceGuide,
    TelemetrySequenceData,
    TelemetrySequenceRequest,
    TelemetrySequenceResponse,
)

logger = logging.getLogger(__name__)

TELEMETRY_SEQUENCE_PATH: Final[str] = "/api/v1/telemetry/sequence"
ANALYZE_SEQUENCE_PATH: Final[str] = "/api/v1/copilot/analyze-sequence"

_SUCCESS_MESSAGE: Final[str] = "Sequence evaluated"
_UNKNOWN_FIELD_CAP: Final[int] = 50
_COATING_PENDING: Final[str] = "coating_engine_pending_integration"
_SEQUENCE_UNAVAILABLE: Final[str] = "sequence_reference_unavailable"
# MonitorEvent.session_id 는 문자열이다. 귀속되지 않은 시퀀스도 모니터에서 보여야 한다.
_UNATTRIBUTED: Final[str] = "(unattributed)"


class GuidanceEngine(Protocol):
    def evaluate(self, request: AnalyzeSequenceRequest) -> SequenceGuide: ...


class SequenceEngine(Protocol):
    def evaluate(self, request: AnalyzeSequenceRequest, store: SequenceStore) -> SequenceDecision: ...


class CoatingProgressEvaluator(Protocol):
    def evaluate(self, request: AnalyzeSequenceRequest) -> CoatingProgress: ...


def _unavailable_guide() -> SequenceGuide:
    item = GuideItem(
        status=None,
        message=None,
        available=False,
        reason="reference_unavailable",
    )
    return SequenceGuide(speed=item, distance=item.model_copy())


def _unavailable_progress(zone_id: str) -> CoatingProgress:
    return CoatingProgress(
        zone_id=zone_id,
        available=False,
        status=None,
        recommendation=None,
        completion_percent=None,
        coverage_percent=None,
        overpaint_percent=None,
        next_zone_id=None,
        message=None,
        reason="coating_reference_unavailable",
    )


_FEEDBACK_ROW_KEYS: Final = (
    "zone_id", "map_num", "status", "grade", "thickness_um", "target_thickness_um", "target_basis",
    "normal_band_um", "unpainted_fraction", "six_band_counts", "adjustments",
)


# 2026-11-12 책임자 결정 3: 엇갈리면 PR #8 조절 후보를 앞세운다. 바꾸려면 "expert_guidance"로.
ADVICE_PRIORITY: Final[Literal["coating_adjustment", "expert_guidance"]] = "coating_adjustment"

# (조절 후보 변수, 방향) -> 엇갈리는 guide 상태. 같은 방향(decrease와 fast/far)은 엇갈림이 아니다.
_CONFLICTING_GUIDE: Final = {
    ("speed_mm_s", "decrease"): ("slow", "ok"),
    ("speed_mm_s", "increase"): ("fast", "ok"),
    ("distance_mm", "decrease"): ("near", "ok"),
    ("distance_mm", "increase"): ("far", "ok"),
}
_GUIDE_FIELD: Final = {"speed_mm_s": "speed", "distance_mm": "distance"}


def _reconcile_advice(
    guide: SequenceGuide, row: dict[str, Any] | None, priority: str | None = None,
) -> tuple[SequenceGuide, dict[str, Any] | None]:
    """조절 후보와 엇갈리는 guide 항목(또는 priority가 expert_guidance면 그 후보)을 뺀다. 입력은 고치지 않는다."""
    priority = priority or ADVICE_PRIORITY  # 호출 때 읽어 상수를 바꾸면 바로 반영된다
    if row is None:
        return guide, row
    clashing = [
        item for item in row["adjustments"]
        if (g := getattr(guide, _GUIDE_FIELD[item["variable"]])).available
        and g.status in _CONFLICTING_GUIDE[(item["variable"], item["direction"])]
    ]
    if not clashing:
        return guide, row
    if priority == "expert_guidance":
        return guide, {**row, "adjustments": [a for a in row["adjustments"] if a not in clashing]}
    withheld = GuideItem(status=None, message=None, available=False, reason="coating_adjustment_priority")
    return guide.model_copy(update={_GUIDE_FIELD[item["variable"]]: withheld for item in clashing}), row


def _coating_feedback(progress: CoatingProgress, row: dict[str, Any] | None) -> CoatingFeedback:
    """엔진이 건넨 평가 행(`coating_assessment.zone_row`)을 그대로 옮긴다. 여기서 다시 계산하지 않는다."""
    if row is None:
        return CoatingFeedback(
            analysis_status="not_available", reason_code=progress.reason or "coating_assessment_unavailable")
    graded = row["grade"] is not None
    message = f"{row['zone_id']}구역: {coating_assessment.grade_phrase(row)}"
    adjustment = coating_assessment.adjustment_sentence(row["adjustments"])
    return CoatingFeedback(
        analysis_status="available" if graded else "not_available",
        reason_code=None if graded else "no_valid_painted_pixels",
        **{key: row[key] for key in _FEEDBACK_ROW_KEYS},
        message=f"{message} {adjustment}" if adjustment else message,
        algorithm_version=coating_assessment.ASSESSMENT_VERSION,
    )


_ALERT_ROW_KEYS: Final = (
    "zone_id", "map_num", "status", "grade", "thickness_um", "target_thickness_um", "target_basis",
)


def coating_alerts(
    row: dict[str, Any], *, next_zone_id: str | None = None, overpaint_percent: float | None = None,
) -> list[dict[str, Any]]:
    """평가 행 → 도막 등급 알림(과도막은 지금 Zone, 저도막은 방금 떠난 Zone). 한 Zone에 세션당 종류별 1회다."""
    alerts: list[dict[str, Any]] = []

    def add(zone_row: dict[str, Any], anomaly_type: str, reason_code: str, message: str) -> None:
        basis = coating_assessment.basis_label(zone_row["target_thickness_um"], zone_row["target_basis"])
        alerts.append({
            "anomaly_type": anomaly_type,
            # 시퀀스가 아니라 Zone으로 중복을 막는다. 발행 이력은 세션 시작 때 지워진다.
            "dedupe_key": f"zone:{zone_row['map_num']}:{zone_row['zone_id']}",
            "payload": {"reason_code": reason_code, "message": f"{basis}: {message}",
                        **{key: zone_row[key] for key in _ALERT_ROW_KEYS}},
        })

    if row["grade"] == "above":
        gate_status = row.get("gate_status")
        area = row.get("overpaint_percent") if overpaint_percent is None else overpaint_percent
        if gate_status == "complete":
            action = "추가 분사 중지."
            if next_zone_id is not None:
                action += f" {next_zone_id}구역으로 이동하세요."
        elif area is not None and 0 < area < coating_assessment.OVERPAINT_PAUSE_PERCENT:
            action = "국부 과도막 확인 후 부족한 구간만 보완하세요."
        elif gate_status == "overpaint_risk":
            action = "잠시 분사를 멈추고 도막 분포를 확인한 뒤 부족한 구간만 보완하세요."
        else:
            action = "잠시 분사를 멈추고 도막 분포를 확인하세요."
        add(row, "coating_over_app", "zone_grade_above",
            f"{row['zone_id']}구역 칠한 곳 평균 {row['thickness_um']:.0f}µm(상한 초과·과도막). {action}")
    left = row.get("left_zone")
    if left is not None and left["grade"] == "below":
        action = ("훈련 후 도막 분포를 확인하세요." if left.get("gate_status") == "complete"
                  else "돌아가 도막 분포 확인 후 보완하세요.")
        add(left, "coating_under_app", "zone_grade_below",
            f"방금 떠난 {left['zone_id']}구역 칠한 곳 평균 "
            f"{coating_assessment.mean_text(left['thickness_um'], left['target_thickness_um'])}µm(하한 미만·저도막). "
            + action)
    return alerts


def _recommended_zone(
    query: AnalyzeSequenceRequest, decision: SequenceDecision | None, progress: CoatingProgress,
) -> RecommendedZone | None:
    if query.process_type == "spray":
        if (progress.available and progress.zone_id == query.zone_id
                and progress.status == "complete" and progress.recommendation == "move_next_zone"
                and progress.next_zone_id is not None):
            return RecommendedZone(zone_id=progress.next_zone_id, map_num=progress.next_map_num)
    elif query.process_type == "blasting":
        zone = getattr(decision, "recommended_zone_id", None)
        if zone is not None:
            return RecommendedZone(zone_id=zone, map_num=getattr(decision, "recommended_map_num", None))
    return None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# 시퀀스 내용이 아니라 분석 파라미터인 필드. 해시에서 뺀다 — 같은 시퀀스를 두 경로로
# 보낼 때 한쪽에만 붙는 값 때문에 중복 판정이 깨지면 안 된다. 목록은 저장소 모듈이 정본이다.
_NON_CONTENT_FIELDS: Final[frozenset[str]] = NON_CONTENT_FIELDS


def _body_sha256(query: TelemetrySequenceRequest) -> str:
    """시퀀스 **내용**의 해시. 같은 시퀀스를 두 경로로 보내면 같은 값이 나온다."""
    content = {
        key: value
        for key, value in query.model_dump(mode="json").items()
        if key not in _NON_CONTENT_FIELDS
    }
    canonical = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _unknown_fields(query: TelemetrySequenceRequest) -> list[str]:
    """프레임 하위의 미지 키를 JSON path로 모은다. 120FPS 세션이므로 상한을 둔다."""
    found: list[str] = []
    for index, frame in enumerate(query.sequence_info):
        for key in (frame.model_extra or {}):
            found.append(f"sequence_info[{index}].{key}")
            if len(found) >= _UNKNOWN_FIELD_CAP:
                return found
    return found





def create_telemetry_router(
    *,
    store: SequenceStore | None = None,
    recorder: MonitorRecorder | None = None,
    guidance_engine: GuidanceEngine | None = None,
    sequence_engine: SequenceEngine | None = None,
    broadcaster: AnomalyBroadcaster | None = None,
    coating_progress_engine: CoatingProgressEvaluator | None = None,
    session_store: Any = None,
) -> APIRouter:
    """``recorder``를 주면 호출당 입력 1건 + 출력 1건을 `/api/monitor/*`에 남긴다.

    최상위 검증 실패(422)는 Pydantic이 핸들러 전에 거부하므로 기록되지 않는다 —
    옛 시뮬레이터 라우터는 직접 검증해서 422도 남긴다. 그 차이를 알고 쓴다.
    """
    router = APIRouter()
    sequences = store if store is not None else SequenceStore()
    # Fixed stripes bound memory while serializing same-session state transitions.
    session_locks = [threading.Lock() for _ in range(64)]

    def _handle_sync(query: TelemetrySequenceRequest, *, analyze: bool) -> JSONResponse:
        started = time.monotonic()
        monitor_session = query.session_id or _UNATTRIBUTED
        if recorder is not None:
            # 처리 전에 남긴다 — 이후 단계가 실패해도 무엇이 들어왔는지는 남는다.
            _ = recorder.record(monitor_session, "runtime", "input", query.model_dump(mode="json"))
        frames_received = len(query.sequence_info)
        stored_body = json.dumps(query.model_dump(mode="json"), ensure_ascii=False)
        body_sha256 = _body_sha256(query)
        ack_record = sequences.record(
                session_key=query.session_id,
                sequence_id=query.sequence_id,
                body_sha256=body_sha256,
                frames=frames_received,
                received_at=_now(),
                body=stored_body,
                enforce_order=True,
            )

        def reject(reason: str) -> JSONResponse:
            payload = {"status": "ERROR", "code": 409, "message": reason, "data": None}
            if recorder is not None:
                recorder.record(monitor_session, "runtime", "output", payload)
            return JSONResponse(status_code=409, content=payload)

        if ack_record.conflict:
            return reject("sequence_body_conflict: sequence_id already has different content")
        if ack_record.out_of_order:
            return reject("sequence_out_of_order: submit new sequences in increasing sequence_id order")

        common_data: dict[str, Any] = dict(
                request_id=f"sequence-{query.sequence_id}",
                session_id=query.session_id,
                user_id=query.user_id,
                scenario_id=query.scenario_id,
                sequence_id=query.sequence_id,
                generated_at=_now(),
                latency_ms=int((time.monotonic() - started) * 1000),
                sequence_data_ack=SequenceDataAck(
                    stored=ack_record.stored,
                    duplicate=ack_record.duplicate,
                    frames_received=frames_received,
                    frames_accepted=frames_received if ack_record.stored else 0,
                ),
                coating_feedback=EngineFeedback(analysis_status="not_available", reason_code=_COATING_PENDING),
                sequence_feedback=EngineFeedback(analysis_status="not_available", reason_code=_SEQUENCE_UNAVAILABLE),
                text_guide=None,
        )
        if analyze:
            assert isinstance(query, AnalyzeSequenceRequest)
            session = session_store.get_session(query.session_id) if session_store is not None else None
            target = coating_assessment.session_target(session)
            limits = coating_assessment.session_limits(session)
            band = coating_assessment.resolve_band(target, **limits)
            previous_version = coating_assessment.PRE_PROGRESS_ADVANCE_VERSION
            version = coating_assessment.ASSESSMENT_VERSION if query.process_type == "spray" else previous_version
            inputs = [list(band), query.resolved_mode_id, query.process_type, body_sha256]
            analysis_key = json.dumps([version, CROP_PLACEMENT_VERSION, *inputs])
            cached = sequences.load_analysis(
                session_key=query.session_id, sequence_id=query.sequence_id, analysis_key=analysis_key,
            )
            if cached is None and sequences.latest_sequence_id(query.session_id) != query.sequence_id:
                # Historical retries keep their original recorded result. Replaying
                # them through today's decoder would rewind live session state.
                for prior_inputs in ([previous_version, CROP_PLACEMENT_VERSION, *inputs],
                                     [previous_version, *inputs]):
                    cached = sequences.load_analysis(session_key=query.session_id, sequence_id=query.sequence_id,
                                                     analysis_key=json.dumps(prior_inputs))
                    if cached is not None:
                        break
                if cached is None:
                    return reject("sequence_analysis_out_of_order: analyze each sequence before submitting a later sequence")
            if cached is None:
                guide = guidance_engine.evaluate(query) if guidance_engine is not None else _unavailable_guide()
                decision = sequence_engine.evaluate(query, sequences) if sequence_engine is not None else None
                # 목표를 생략하고 시작한 세션은 None이 넘어가 기본 목표로 판정된다.
                if coating_progress_engine is None:
                    coating_progress = _unavailable_progress(query.zone_id)
                elif callable(getattr(coating_progress_engine, "evaluate_replay", None)):
                    def prior_requests() -> Iterator[AnalyzeSequenceRequest]:
                        # The engine consumes this only after restart/LRU eviction.
                        for body in sequences.session_bodies_through(query.session_id, query.sequence_id):
                            if body.get("sequence_id") != query.sequence_id:
                                yield AnalyzeSequenceRequest.model_validate(body)
                    coating_progress = coating_progress_engine.evaluate_replay(
                        query, prior_requests(), target_thickness_um=target,
                        **limits,
                    )
                else:
                    coating_progress = coating_progress_engine.evaluate(query)
                if decision is not None:
                    decision = gate_sequence_decision(query, decision, coating_progress)
                speed_distance = guide.model_dump(mode="json", exclude={"speed": {"message"}, "distance": {"message"}})
                direction = getattr(decision, "direction_feedback", None)
                recommended_zone = _recommended_zone(query, decision, coating_progress)
                guide, feedback_row = _reconcile_advice(guide, coating_progress.assessment)
                cached = {
                    "guide": guide.model_dump(mode="json"),
                    "speed_distance_feedback": speed_distance,
                    "direction_feedback": asdict(direction) if direction is not None else None,
                    "recommended_zone": recommended_zone.model_dump(mode="json") if recommended_zone is not None else None,
                    "coating_progress": coating_progress.model_dump(mode="json"),
                    "coating_feedback": _coating_feedback(coating_progress, feedback_row).model_dump(mode="json"),
                    "sequence_feedback": (decision.feedback.model_dump(mode="json") if decision else
                                          common_data["sequence_feedback"].model_dump(mode="json")),
                    "text_guide": decision.text_guide if decision else None,
                }
                sequences.save_analysis(
                    session_key=query.session_id, sequence_id=query.sequence_id,
                    analysis_key=analysis_key, result=cached,
                )
                if decision is not None and decision.anomaly_type is not None and broadcaster is not None:
                    broadcaster.publish(
                        session_id=query.session_id,
                        sequence_id=query.sequence_id,
                        anomaly_type=decision.anomaly_type,
                        payload={
                            "reason_code": decision.feedback.reason_code,
                            "message": decision.text_guide,
                        },
                    )
                if broadcaster is not None and coating_progress.assessment is not None:
                    for alert in coating_alerts(
                        coating_progress.assessment, next_zone_id=coating_progress.next_zone_id,
                        overpaint_percent=coating_progress.overpaint_percent,
                    ):
                        broadcaster.publish(session_id=query.session_id, sequence_id=query.sequence_id, **alert)
            common_data["coating_feedback"] = cached["coating_feedback"]
            common_data["sequence_feedback"] = cached["sequence_feedback"]
            common_data["text_guide"] = cached["text_guide"]
            envelope = AnalyzeSequenceResponse(
                status="SUCCESS",
                code=200,
                message=_SUCCESS_MESSAGE,
                data=AnalyzeSequenceData(
                    **common_data,
                    guide=cached["guide"],
                    coating_progress=cached["coating_progress"],
                    speed_distance_feedback=cached.get("speed_distance_feedback"),
                    direction_feedback=cached.get("direction_feedback"),
                    recommended_zone=cached.get("recommended_zone"),
                ),
            )
        else:
            envelope = TelemetrySequenceResponse(
                status="SUCCESS",
                code=200,
                message=_SUCCESS_MESSAGE,
                data=TelemetrySequenceData(**common_data),
            )
        unknown = _unknown_fields(query)
        if unknown:
            # 응답에는 싣지 않는다(계약 §7.3의 12키). 120FPS 세션이므로 요청당 1건만 남긴다.
            logger.warning(
                "telemetry sequence unknown frame fields sequence=%s count=%d sample=%s",
                query.sequence_id,
                len(unknown),
                ",".join(unknown[:5]),
            )
        assert envelope.data is not None
        envelope.data.latency_ms = int((time.monotonic() - started) * 1000)
        payload = envelope.model_dump(mode="json")
        if recorder is not None:
            # 저장(상태 전이)이 위에서 끝난 뒤에 출력을 발행한다 — 순서를 뒤집으면
            # 구독자가 갱신 전 상태를 읽고 두 번째 신호를 받지 못한다(AGENTS.md).
            _ = recorder.record(monitor_session, "runtime", "output", payload)
        logger.info(
            "telemetry sequence session=%s sequence=%s frames=%d stored=%s duplicate=%s conflict=%s",
            query.session_id,
            query.sequence_id,
            frames_received,
            ack_record.stored,
            ack_record.duplicate,
            ack_record.conflict,
        )
        return JSONResponse(status_code=200, content=payload)

    async def _handle(query: TelemetrySequenceRequest, *, analyze: bool) -> JSONResponse:
        def work() -> JSONResponse:
            with session_locks[hash(query.session_id) % len(session_locks)]:
                return _handle_sync(query, analyze=analyze)
        return await to_thread.run_sync(work)

    @router.post(
        TELEMETRY_SEQUENCE_PATH,
        response_model=TelemetrySequenceResponse,
        tags=["2. 시퀀스 수집·피드백"],
        summary="2-1. 현재 시퀀스 텔레메트리 저장",
        description=(
            "트리거를 눌렀다가 놓을 때까지의 데이터를 하나의 시퀀스로 저장합니다.\n\n"
            "`cur_sequence_heatmap`을 함께 보내면 이미지에 담긴 각 픽셀값은 해당 시점의 전체 누적 두께로 처리합니다."
        ),
    )
    async def telemetry_sequence(query: TelemetrySequenceRequest) -> JSONResponse:
        return await _handle(query, analyze=False)

    @router.post(
        ANALYZE_SEQUENCE_PATH,
        response_model=AnalyzeSequenceResponse,
        tags=["2. 시퀀스 수집·피드백"],
        summary="2-2. 시퀀스 분석 및 속도·이격거리·현재 Zone 도막 가이드",
        description=(
            "현재 시퀀스를 전문가 기준과 비교해 실시간 피드백을 반환합니다.\n\n"
            "**분석 기준**\n\n"
            "학습 모드는 `scenario_id`, 스프레이·블라스팅 공정은 `sequence_setting.tool_type`으로 구분합니다. "
            "응답에는 속도 `speed`(`slow`, `ok`, `fast`)와 이격거리 `distance`(`near`, `ok`, `far`), "
            "Zone 작업 순서와 도포 방향 판정이 담깁니다. 이상 판정은 같은 세션의 SSE 채널에도 한 번만 전송합니다.\n\n"
            "**스프레이 도막**\n\n"
            "`cur_sequence_heatmap`의 픽셀값은 해당 시점 피도면의 전체 누적 두께입니다. "
            "서버는 현재 시퀀스가 칠한 영역을 잘라낸 이미지의 최신 두께값으로 해당 영역의 기존 값을 갱신합니다.\n\n"
            "- `coating_progress`는 추가 도장, 다음 Zone 이동 또는 과도장에 따른 중단 여부를 안내합니다.\n"
            "- `coating_feedback`은 도막 등급, 두께 분포, 조절 후보를 제공합니다. "
            "`coating_feedback.adjustments`와 `guide`가 같은 변수에 대해 서로 다른 조절 방향을 제안하면, "
            "해당 `guide` 항목은 `available=false`, `reason=coating_adjustment_priority`로 반환합니다.\n"
            f"- `text_guide`는 행동을 한 줄로 안내합니다. 미완료 구역의 일시 중지 문구는 "
            f"공식 구역 면적 중 과도막이 {coating_assessment.OVERPAINT_PAUSE_PERCENT:g}% 이상일 때 표시합니다. "
            "진행률, 미도장·저도막 면적은 `coating_progress`에서 가져옵니다. "
            "구역 이동은 구조화된 진행 판정으로, 작업자에게 보여 줄 행동 문장은 `text_guide`로 표시하세요.\n\n"
            "**화면 표시용 판정**\n\n"
            "- `speed_distance_feedback`의 `speed.status`와 `distance.status`는 도막 조절 후보와 충돌해도 "
            "전문가 기준 비교값을 제공합니다. 화면의 속도·이격거리 상태는 이 값을, 작업자 행동 문구는 `guide`와 `text_guide`를 사용하세요. "
            "HTTP 200 및 `SUCCESS` 응답에서도 자료가 부족할 수 있으므로 `speed`와 `distance` 각각의 `available`을 확인하세요.\n"
            "- `direction_feedback.status`는 `ok`(적정), `deviation`(이탈), `unavailable`(미판정)입니다. "
            "`observed_direction`과 `expected_direction`은 실제·기준 방향이며 "
            "`sequence_feedback.reason_code`에 순서 이탈이 표시될 때도 확인할 수 있습니다. "
            "UV 궤적이 부족하거나 서로 다른 면에 걸치면 `direction_trace_unavailable`입니다.\n"
            "- `recommended_zone`에서 권장 구역 번호(`zone_id`)와 면 번호(`map_num`)를 확인하세요. "
            "스프레이는 현재 구역이 완료된 뒤의 이동 권장 구역이며, 블라스팅은 전문가 순서 기준의 다음 구역입니다. "
            "권장 구역이 없으면 객체가 `null`입니다. 면을 확인할 수 없으면 `map_num`만 `null`입니다. "
            "예: `{\"zone_id\":\"2\",\"map_num\":1}`.\n\n"
            "**속도·이격거리 미판정 및 안내 보류**\n\n"
            "| `reason` | 의미 |\n"
            "|---|---|\n"
            "| `coating_adjustment_priority` | 도막 조절 후보를 우선해 `guide`의 해당 행동 안내를 보류했습니다. 비교 결과는 `speed_distance_feedback`에 남습니다. |\n"
            "| `reference_unavailable` | 해당 공정·학습모드의 전문가 프로필이나 요청 구역의 기준을 사용할 수 없습니다. |\n"
            "| `reference_context_unavailable` | 요청에서 전문가 기준을 조회할 공정 또는 학습모드를 식별할 수 없습니다. |\n"
            "| `reference_invalid` | 등록된 전문가 기준의 파일 또는 속도·거리 통계가 유효하지 않습니다. |\n"
            "| `metric_unavailable` | 비교할 시퀀스 평균이나 프레임 측정값이 없습니다. |\n"
            "| `invalid_units` | 같은 값을 두 단위로 보내거나 지원하지 않는 단위를 지정했습니다. |\n\n"
            "- **속도 비교 기준 없음** — `data.speed_distance_feedback.speed`와 `data.guide.speed` 모두 "
            "`available=false`, `status=null`, `reason=reference_unavailable`입니다. `data.guide.speed.message`는 `null`입니다. "
            "이격거리도 같은 경로의 `distance` 항목에서 확인합니다.\n"
            "- **속도 행동 안내 보류** — `data.guide.speed`가 `available=false`, `status=null`, `message=null`, "
            "`reason=coating_adjustment_priority`여도 `data.speed_distance_feedback.speed`에는 "
            "`available=true`, `status=slow`, `reason=null`처럼 비교 결과가 남을 수 있습니다.\n"
            "- **도막 진행 판정 기준 없음** — 도막 평가에 사용할 프로필이나 구역 자료가 없으면 "
            "`data.coating_progress.reason`과 `data.coating_feedback.reason_code`에도 `reference_unavailable`이 올 수 있습니다. "
            "속도·이격거리 비교와는 별개로 도막 결과의 `available` 또는 `analysis_status`를 확인합니다.\n\n"
            "이전 버전에 저장된 분석 결과를 다시 반환할 때는 `speed_distance_feedback`, `direction_feedback`, "
            "`recommended_zone`이 저장되어 있지 않아 객체 전체가 `null`일 수 있습니다."
        ),
    )
    async def analyze_sequence(query: AnalyzeSequenceRequest) -> JSONResponse:
        return await _handle(query, analyze=True)

    return router
