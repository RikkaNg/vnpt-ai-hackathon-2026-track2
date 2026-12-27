"""Ghi trajectory.json chuẩn ATIF-v1.8 của Harbor 0.27.0 sau mỗi bước.

Yêu cầu bắt buộc từ BTC & Harbor:
- Ghi file tại `self.logs_dir / "trajectory.json"` sau từng bước (atomic write).
- Lưu `response_id` của mỗi lượt gọi model cùng nội dung model trả lời và tool calls.
- Không lưu ảnh base64 thô vào trajectory để giữ kích thước gói nộp batch < 200 MB.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from harbor.models.agent.context import AgentContext
from harbor.models.trajectories import (
    Agent as ATIFAgent,
    FinalMetrics,
    Metrics,
    Observation,
    ObservationResult,
    Step,
    ToolCall,
    Trajectory,
)

from .config import HarnessConfig
from .llm import LLMResult, ModelUsageStats

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = max(0, limit - head - 60)
    return (
        text[:head]
        + f"\n... [đã rút gọn {len(text) - head - tail} ký tự] ...\n"
        + (text[-tail:] if tail > 0 else "")
    )


def _safe_parse_args(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
        return {"_value": parsed}
    except Exception:
        return {"_raw": _truncate(str(raw), 1000)}


class TrajectoryRecorder:
    """Quản lý và lưu trữ tăng dần file trajectory.json chuẩn ATIF-v1.8."""

    def __init__(
        self,
        *,
        logs_dir: Path,
        config: HarnessConfig,
        default_model: str,
        tool_definitions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.logs_dir / "trajectory.json"
        self.config = config
        self.session_id = f"sov-{uuid.uuid4().hex[:12]}"
        self.default_model = default_model
        self.tool_definitions = tool_definitions
        self.steps: list[Step] = []
        self._total_prompt = 0
        self._total_completion = 0

    def _next_step_id(self) -> int:
        return len(self.steps) + 1

    def add_user_step(self, message: str) -> None:
        self.steps.append(
            Step(
                step_id=self._next_step_id(),
                timestamp=_utc_now(),
                source="user",
                message=_truncate(message, self.config.max_trajectory_obs_chars),
            )
        )
        self.save()

    def add_system_step(self, message: str) -> None:
        self.steps.append(
            Step(
                step_id=self._next_step_id(),
                timestamp=_utc_now(),
                source="system",
                message=_truncate(message, self.config.max_trajectory_obs_chars),
            )
        )
        self.save()

    def add_agent_step(
        self,
        *,
        result: LLMResult,
        reasoning_effort: str | None = None,
        observations: list[tuple[str | None, str]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Ghi 1 bước suy luận + gọi công cụ + kết quả quan sát từ môi trường."""
        atif_calls: list[ToolCall] | None = None
        if result.tool_calls:
            atif_calls = [
                ToolCall(
                    tool_call_id=str(tc["id"]),
                    function_name=str(tc["name"]),
                    arguments=_safe_parse_args(str(tc.get("arguments", "{}"))),
                )
                for tc in result.tool_calls
            ]

        atif_obs: Observation | None = None
        if observations:
            atif_obs = Observation(
                results=[
                    ObservationResult(
                        source_call_id=call_id,
                        content=_truncate(
                            obs_text, self.config.max_trajectory_obs_chars
                        ),
                    )
                    for call_id, obs_text in observations
                ]
            )

        self._total_prompt += result.prompt_tokens
        self._total_completion += result.completion_tokens

        step_extra: dict[str, Any] = {
            "response_id": result.response_id,
            "finish_reason": result.finish_reason,
        }
        if extra:
            step_extra.update(extra)

        step = Step(
            step_id=self._next_step_id(),
            timestamp=_utc_now(),
            source="agent",
            model_name=result.model,
            reasoning_effort=reasoning_effort if reasoning_effort and reasoning_effort != "none" else None,
            message=result.content or "",
            reasoning_content=(
                _truncate(result.reasoning_content, 8000)
                if result.reasoning_content
                else None
            ),
            tool_calls=atif_calls,
            observation=atif_obs,
            metrics=Metrics(
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
            ),
            llm_call_count=1,
            extra=step_extra,
        )
        self.steps.append(step)
        self.save()

    def build(self, extra_root: dict[str, Any] | None = None) -> Trajectory:
        return Trajectory(
            schema_version="ATIF-v1.8",
            session_id=self.session_id,
            agent=ATIFAgent(
                name=self.config.agent_name,
                version=self.config.agent_version,
                model_name=self.default_model,
                tool_definitions=self.tool_definitions,
            ),
            steps=self.steps,
            final_metrics=FinalMetrics(
                total_prompt_tokens=self._total_prompt,
                total_completion_tokens=self._total_completion,
                total_steps=len(self.steps),
            ),
            extra=extra_root,
        )

    def save(self, extra_root: dict[str, Any] | None = None) -> None:
        if not self.steps:
            return
        try:
            payload = self.build(extra_root=extra_root).to_json_dict(exclude_none=True)
            tmp_path = self.logs_dir / ".trajectory.json.tmp"
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.path)
        except Exception as exc:
            logger.warning("[Trajectory] Không thể lưu trajectory.json: %s", exc)


def populate_agent_context(
    context: AgentContext,
    usage_by_model: dict[str, ModelUsageStats],
    metadata: dict[str, Any] | None = None,
) -> None:
    """Điền thống kê token vào Harbor AgentContext sau khi hoàn thành task."""
    total_in = sum(s.prompt_tokens for s in usage_by_model.values())
    total_out = sum(s.completion_tokens for s in usage_by_model.values())
    context.n_input_tokens = total_in
    context.n_output_tokens = total_out
    if metadata:
        context.metadata = metadata
