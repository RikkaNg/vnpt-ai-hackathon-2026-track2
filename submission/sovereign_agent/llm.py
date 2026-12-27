"""Wrapper AsyncOpenAI + GlobalRatePacer cho 3 mô hình VNPT AI (V Pro, V Swift, V Flash).

Tính năng chính:
- GlobalRatePacer (cửa sổ trượt 60s dùng chung giữa các task chạy song song trong cùng tiến trình):
  * Tự điều tiết số request/phút và token/phút để tránh bão 429 ở Vòng 1 (20 req/phút, 200K tok/phút,
    tỉ lệ 6:5:4 cho Flash/Swift/Pro -> ~53.3K/phút cho V Pro).
  * Tự động mở rộng giới hạn khi chạy đơn lẻ 1 task/container ở Vòng 2 (30 req/phút, 300K tok/phút).
  * Chủ động điều phối tràn tải sang V Swift cho bước thực thi cơ học khi V Pro sát ngưỡng phút,
    không gây bắn 429 liên tiếp.
- Tự chuyển đổi tham số suy luận đúng chuẩn từng model (`reasoning_effort` vs `chat_template_kwargs`).
- Tự xử lý khi phần suy luận ăn hết `max_tokens`, lỗi 429/5xx/timeout theo `deadline`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import openai
from openai import AsyncOpenAI

from .config import (
    FALLBACK_ORDER,
    HarnessConfig,
    ModelRegistry,
    ModelRole,
    ReasoningLevel,
)

logger = logging.getLogger(__name__)


class ContextOverflowError(RuntimeError):
    """Ném ra khi gateway báo đầu vào vượt giới hạn ngữ cảnh (400)."""


class BudgetExceededError(RuntimeError):
    """Ném ra khi thời gian còn lại trước deadline không đủ gọi thêm LLM."""


@dataclass
class LLMResult:
    """Kết quả chuẩn hóa của 1 lượt gọi chat/completions."""

    response_id: str
    model: str
    content: str | None
    reasoning_content: str | None
    tool_calls: list[dict[str, Any]]
    finish_reason: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    raw_message: dict[str, Any]


@dataclass
class ModelUsageStats:
    """Thống kê số lượt gọi và token tiêu thụ của 1 model."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class GlobalRatePacer:
    """Bộ điều tiết tốc độ (Request + Token Pacer) dùng chung toàn tiến trình Harbor."""

    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._loop_id: int | None = None
        self._active_tasks: int = 0
        self._req_times: deque[float] = deque()
        # Lưu [reservation_id, timestamp, model_role, tokens] trong cửa sổ trượt 60s
        # (đặt trước est_tokens ngay lúc acquire để các coroutine song song không bắn vượt trần cùng lúc)
        self._tok_events: deque[list[Any]] = deque()
        self._res_seq: int = 0
        self._last_req_ts: float = 0.0
        self._global_cooldown_until: float = 0.0
        self._role_cooldown_until: dict[str, float] = {}
        # Circuit breaker theo từng model (429/timeout kéo dài -> tạm khóa, đi thẳng model dự phòng)
        self._role_circuit_until: dict[str, float] = {}
        self._role_circuit_open_count: dict[str, int] = {}
        self._role_circuit_tripped: dict[str, bool] = {}
        self._role_fail_streak: dict[str, int] = {}
        self._role_last_fail_ts: dict[str, float] = {}

    def _get_lock(self) -> asyncio.Lock:
        cur_loop = id(asyncio.get_running_loop())
        if self._lock is None or self._loop_id != cur_loop:
            self._lock = asyncio.Lock()
            self._loop_id = cur_loop
        return self._lock

    def register_task(self) -> None:
        self._active_tasks += 1

    def unregister_task(self) -> None:
        self._active_tasks = max(0, self._active_tasks - 1)

    def _prune(self, now: float) -> None:
        cutoff = now - 62.0
        while self._req_times and self._req_times[0] < cutoff:
            self._req_times.popleft()
        while self._tok_events and self._tok_events[0][1] < cutoff:
            self._tok_events.popleft()

    def _limits(self) -> tuple[int, int, dict[str, int], float]:
        """Trả về (max_rpm, max_tpm_total, max_tpm_by_role, min_spacing_sec)."""
        if self._active_tasks <= 1:
            # Vòng 2 (1 task/container): 30 req/phút, 300K tok/phút dùng chung
            return (
                28,
                285_000,
                {"pro": 280_000, "swift": 280_000, "flash": 280_000},
                0.5,
            )
        # Vòng 1 (nhiều task dùng chung API key đội): 20 req/phút, 200K tok/phút dùng chung.
        # Nới trần riêng cho v-pro gần bằng trần tổng (185K/190K) để ưu tiên giữ v-pro cho GUI/X11,
        # tránh tràn sang v-swift/v-flash gây bấm lệch; tổng 190K + cooldown 429 vẫn bảo vệ gateway.
        return (
            19,
            190_000,
            {"pro": 185_000, "swift": 140_000, "flash": 160_000},
            1.5,
        )

    def _tokens_in_window(self, role: str | None = None) -> int:
        if role is None:
            return sum(int(ev[3]) for ev in self._tok_events)
        return sum(int(ev[3]) for ev in self._tok_events if ev[2] == role)

    async def acquire(
        self,
        *,
        preferred_role: ModelRole,
        est_tokens: int,
        allow_spillover: bool,
        spill_if_wait_gt: float | None = None,
        allow_circuit_spill: bool = True,
        deadline: float | None,
    ) -> tuple[ModelRole, int]:
        """Chờ nhịp an toàn & đặt trước est_tokens trong cửa sổ 60s; trả về (role, reservation_id)."""
        lock = self._get_lock()
        while True:
            wait_sec = 0.0
            chosen_role: ModelRole = preferred_role

            async with lock:
                now = time.monotonic()
                self._prune(now)
                max_rpm, max_tpm, role_caps, min_spacing = self._limits()

                # 1. Tôn trọng cooldown chung sau 429 (nếu có)
                if now < self._global_cooldown_until:
                    wait_sec = self._global_cooldown_until - now
                # 2. Đảm bảo giãn cách tối thiểu giữa 2 request liên tiếp
                elif self._last_req_ts > 0 and (now - self._last_req_ts) < min_spacing:
                    wait_sec = min_spacing - (now - self._last_req_ts)
                # 3. Kiểm soát tổng số request trong cửa sổ 60s
                elif len(self._req_times) >= max_rpm:
                    wait_sec = max(0.5, (self._req_times[0] + 62.0) - now)
                # 4. Kiểm soát tổng token trong cửa sổ 60s (đã gồm cả token đang in-flight)
                elif self._tokens_in_window() + est_tokens > max_tpm and self._tok_events:
                    wait_sec = max(1.0, (self._tok_events[0][1] + 62.0) - now)
                else:
                    # 5. Kiểm tra trần token riêng từng model, cooldown & circuit breaker từng model
                    def _role_ready(cand: ModelRole) -> bool:
                        if now < self._role_cooldown_until.get(cand, 0.0):
                            return False
                        if now < self._role_circuit_until.get(cand, 0.0):
                            return False
                        used_r = self._tokens_in_window(cand)
                        return used_r + est_tokens <= role_caps.get(cand, max_tpm) or used_r == 0

                    def _role_wait(cand: ModelRole) -> float:
                        w_list: list[float] = []
                        cd = max(
                            self._role_cooldown_until.get(cand, 0.0),
                            self._role_circuit_until.get(cand, 0.0),
                        ) - now
                        if cd > 0:
                            w_list.append(cd)
                        role_ev = [ev[1] for ev in self._tok_events if ev[2] == cand]
                        if role_ev and self._tokens_in_window(cand) + est_tokens > role_caps.get(cand, max_tpm):
                            w_list.append(max(1.0, (role_ev[0] + 62.0) - now))
                        return max(w_list) if w_list else 0.0

                    picked: ModelRole | None = None
                    pref_circuit_open = (
                        allow_circuit_spill
                        and now < self._role_circuit_until.get(preferred_role, 0.0)
                    )
                    if _role_ready(preferred_role):
                        picked = preferred_role
                    else:
                        pref_wait = _role_wait(preferred_role)
                        can_spill_now = (
                            pref_circuit_open
                            or allow_spillover
                            or (
                                spill_if_wait_gt is not None
                                and pref_wait > spill_if_wait_gt
                            )
                        )
                        if can_spill_now:
                            for cand in FALLBACK_ORDER[preferred_role]:
                                if cand != preferred_role and _role_ready(cand):
                                    picked = cand
                                    break

                    if picked is not None:
                        chosen_role = picked
                        self._req_times.append(now)
                        self._last_req_ts = now
                        self._res_seq += 1
                        res_id = self._res_seq
                        self._tok_events.append([res_id, now, chosen_role, max(500, est_tokens)])
                        return chosen_role, res_id

                    # Mọi ứng viên được phép đều đang sát trần hoặc cooldown -> chờ thời điểm sớm nhất mở khóa
                    candidates = (
                        list(FALLBACK_ORDER[preferred_role])
                        if (
                            pref_circuit_open
                            or allow_spillover
                            or spill_if_wait_gt is not None
                        )
                        else [preferred_role]
                    )
                    waits = [w for c in candidates if (w := _role_wait(c)) > 0]
                    wait_sec = min(waits) if waits else 3.0

            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 8.0:
                    raise BudgetExceededError(
                        f"Chỉ còn {rem:.1f}s trước deadline, không thể chờ pacer."
                    )
                # Nếu thời gian còn ít (< 35s) và cần chờ lâu -> cho phép chạy ngay model dự phòng để kịp ghi output cuối!
                if wait_sec >= rem - 10.0:
                    async with lock:
                        now = time.monotonic()
                        self._req_times.append(now)
                        self._last_req_ts = now
                        self._res_seq += 1
                        res_id = self._res_seq
                        fallback_r: ModelRole = "flash" if preferred_role == "swift" else "swift"
                        self._tok_events.append([res_id, now, fallback_r, max(500, est_tokens)])
                    return fallback_r, res_id

            await asyncio.sleep(min(wait_sec, 10.0))

    async def finalize_usage(self, res_id: int, role: ModelRole, actual_tokens: int) -> None:
        """Cập nhật số token thực tế thay cho ước lượng đặt trước (hoặc trả lại slot nếu call lỗi = 0)."""
        async with self._get_lock():
            now = time.monotonic()
            self._prune(now)
            for ev in self._tok_events:
                if ev[0] == res_id:
                    ev[3] = max(0, actual_tokens)
                    return
            if actual_tokens > 0:
                self._tok_events.append([res_id, now, role, actual_tokens])

    async def record_usage(self, role: ModelRole, tokens: int) -> None:
        if tokens <= 0:
            return
        async with self._get_lock():
            now = time.monotonic()
            self._prune(now)
            self._res_seq += 1
            self._tok_events.append([self._res_seq, now, role, tokens])

    def _record_circuit_failure_locked(
        self,
        role: ModelRole,
        now: float,
        *,
        threshold: int,
        window_sec: float,
        block_sec: float,
        max_block_sec: float,
    ) -> None:
        """Ghi nhận lỗi model và mở/tái mở circuit breaker khi vượt ngưỡng."""
        if now - self._role_last_fail_ts.get(role, 0.0) > window_sec:
            self._role_fail_streak[role] = 0
        self._role_fail_streak[role] = self._role_fail_streak.get(role, 0) + 1
        self._role_last_fail_ts[role] = now

        tripped = self._role_circuit_tripped.get(role, False)
        circuit_until = self._role_circuit_until.get(role, 0.0)
        reopen_count: int | None = None
        if tripped:
            # Circuit đang mở -> lỗi đến từ request in-flight cũ, không cần tăng cấp.
            if now < circuit_until:
                return
            # Đã hết thời gian khóa (half-open) nhưng thử lại vẫn lỗi -> mở lại, tăng gấp đôi thời gian khóa.
            reopen_count = self._role_circuit_open_count.get(role, 0) + 1
        elif self._role_fail_streak[role] >= threshold:
            reopen_count = 0

        if reopen_count is None:
            return

        self._role_circuit_tripped[role] = True
        self._role_circuit_open_count[role] = reopen_count
        duration = min(block_sec * (2 ** min(reopen_count, 3)), max_block_sec)
        self._role_circuit_until[role] = max(circuit_until, now + duration)
        logger.warning(
            "[LLM] Circuit breaker: tạm khóa %s trong %.0fs (lỗi liên tiếp=%d, lần mở=%d)",
            role,
            duration,
            self._role_fail_streak[role],
            reopen_count + 1,
        )

    async def report_rate_limit(
        self,
        role: ModelRole,
        *,
        is_global: bool = False,
        circuit_threshold: int = 3,
        circuit_window_sec: float = 120.0,
        circuit_block_sec: float = 180.0,
        circuit_max_block_sec: float = 900.0,
    ) -> None:
        async with self._get_lock():
            now = time.monotonic()
            # Khóa nhẹ model vừa bị 429 trong 20s để các lượt khác không bắn bồi thêm
            self._role_cooldown_until[role] = max(
                self._role_cooldown_until.get(role, 0.0), now + 20.0
            )
            if is_global:
                self._global_cooldown_until = max(
                    self._global_cooldown_until, now + 15.0
                )
            self._record_circuit_failure_locked(
                role,
                now,
                threshold=circuit_threshold,
                window_sec=circuit_window_sec,
                block_sec=circuit_block_sec,
                max_block_sec=circuit_max_block_sec,
            )

    async def report_role_error(
        self,
        role: ModelRole,
        *,
        circuit_threshold: int = 2,
        circuit_window_sec: float = 120.0,
        circuit_block_sec: float = 180.0,
        circuit_max_block_sec: float = 900.0,
    ) -> None:
        """Ghi nhận lỗi timeout/5xx để mở circuit breaker nếu lặp lại liên tiếp."""
        async with self._get_lock():
            now = time.monotonic()
            self._record_circuit_failure_locked(
                role,
                now,
                threshold=circuit_threshold,
                window_sec=circuit_window_sec,
                block_sec=circuit_block_sec,
                max_block_sec=circuit_max_block_sec,
            )

    async def report_success(self, role: ModelRole) -> None:
        """Model gọi thành công -> xóa lỗi liên tiếp và đóng circuit breaker của model đó."""
        async with self._get_lock():
            self._role_fail_streak[role] = 0
            self._role_circuit_tripped[role] = False
            self._role_circuit_open_count[role] = 0
            self._role_circuit_until.pop(role, None)


# Thể hiện dùng chung duy nhất cho toàn bộ các task chạy song song trong 1 tiến trình
GLOBAL_PACER = GlobalRatePacer()


def _estimate_prompt_tokens(messages: list[dict[str, Any]]) -> int:
    chars = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        chars += len(str(part.get("text", "")))
                    elif part.get("type") == "image_url":
                        chars += 6000
        if m.get("tool_calls"):
            chars += len(str(m["tool_calls"]))
    return max(500, chars // 3 + 600)


class LLMClient:
    """Client bất đồng bộ gọi gateway VNPT AI qua chuẩn OpenAI Chat Completions."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        models: ModelRegistry,
        config: HarnessConfig,
        pacer: GlobalRatePacer = GLOBAL_PACER,
    ) -> None:
        self.models = models
        self.config = config
        self.pacer = pacer
        # Đặt max_retries=0 để harness & pacer chủ động kiểm soát tốc độ và deadline
        self._client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=config.request_timeout_sec,
            max_retries=0,
        )
        self.usage_by_model: dict[str, ModelUsageStats] = {}

    async def close(self) -> None:
        await self._client.close()

    def _remaining_sec(self, deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return deadline - time.monotonic()

    def _build_request_kwargs(
        self,
        *,
        model_name: str,
        messages: list[dict[str, Any]],
        reasoning: ReasoningLevel,
        tools: list[dict[str, Any]] | None,
        tool_choice: str | dict[str, Any] | None,
        max_tokens: int | None,
        temperature: float | None,
        timeout_sec: float,
    ) -> dict[str, Any]:
        role = self.models.role_of(model_name)
        is_thinking = reasoning != "none"

        if max_tokens is not None:
            resolved_max_tokens = max_tokens
        elif reasoning == "low":
            resolved_max_tokens = self.config.max_tokens_reasoning_low
        elif is_thinking:
            resolved_max_tokens = self.config.max_tokens_reasoning
        else:
            resolved_max_tokens = self.config.max_tokens_plain

        resolved_temp = (
            temperature
            if temperature is not None
            else (
                self.config.temperature_reasoning
                if is_thinking
                else self.config.temperature_plain
            )
        )

        kwargs: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "max_tokens": resolved_max_tokens,
            "temperature": resolved_temp,
            "stream": False,
            "timeout": timeout_sec,
        }

        if is_thinking:
            if role == "pro":
                kwargs["reasoning_effort"] = reasoning
            else:
                kwargs["extra_body"] = {
                    "chat_template_kwargs": {"enable_thinking": True}
                }

        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice

        return kwargs

    def _parse_response(self, response: Any, fallback_model: str) -> LLMResult:
        choice = response.choices[0]
        msg = choice.message
        content = msg.content
        reasoning_content = getattr(msg, "reasoning_content", None)

        tool_calls: list[dict[str, Any]] = []
        raw_tool_calls: list[dict[str, Any]] = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                tool_calls.append(
                    {
                        "id": tc.id,
                        "name": tc.function.name,
                        "arguments": tc.function.arguments or "{}",
                    }
                )
                raw_tool_calls.append(
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                    }
                )

        raw_message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
        }
        if raw_tool_calls:
            raw_message["tool_calls"] = raw_tool_calls

        usage = response.usage
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        total_tokens = int(
            getattr(usage, "total_tokens", prompt_tokens + completion_tokens) or 0
        )

        model_used = getattr(response, "model", None) or fallback_model
        stats = self.usage_by_model.setdefault(model_used, ModelUsageStats())
        stats.calls += 1
        stats.prompt_tokens += prompt_tokens
        stats.completion_tokens += completion_tokens
        stats.total_tokens += total_tokens

        return LLMResult(
            response_id=str(getattr(response, "id", "") or ""),
            model=model_used,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            finish_reason=str(choice.finish_reason or ""),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            raw_message=raw_message,
        )

    @staticmethod
    def _is_context_error(err: Exception) -> bool:
        text = str(err).lower()
        keywords = (
            "context",
            "maximum",
            "too long",
            "token",
            "length",
            "exceed",
        )
        return any(k in text for k in keywords)

    @staticmethod
    def _is_ai_guard_error(err: Exception) -> bool:
        text = str(err).lower()
        return "ai guard" in text or "unsafe content" in text or "(pii)" in text

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        role: ModelRole = "pro",
        reasoning: ReasoningLevel = "low",
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        deadline: float | None = None,
        allow_fallback: bool = True,
        allow_proactive_spill: bool = False,
    ) -> LLMResult:
        """Gọi gateway qua GlobalRatePacer với cơ chế chống 429 và dự phòng đa mô hình."""
        est_tokens = _estimate_prompt_tokens(messages)
        current_reasoning = reasoning
        current_max_tokens = max_tokens
        consecutive_429 = 0
        last_error: Exception | None = None
        preferred_role: ModelRole = role

        for attempt in range(self.config.max_api_retries + 2):
            rem = self._remaining_sec(deadline)
            if rem is not None and rem <= self.config.hard_stop_buffer_sec:
                raise BudgetExceededError(
                    f"Chỉ còn {rem:.1f}s trước deadline, dừng gọi LLM."
                )

            # Retry (attempt > 0) được tràn ngay sang model dự phòng.
            # Còn proactive spill chỉ xảy ra khi v-pro phải chờ vượt ngưỡng (mặc định 10s),
            # KHÔNG tràn ngay lúc v-pro đang sẵn sàng — nhờ vậy giữ v-pro cho bước đọc/quyết định.
            allow_spill = allow_fallback and attempt > 0
            spill_gt = (
                self.config.pacer_spill_wait_threshold_sec
                if (allow_fallback and allow_proactive_spill)
                else None
            )
            active_role, res_id = await self.pacer.acquire(
                preferred_role=preferred_role,
                est_tokens=est_tokens,
                allow_spillover=allow_spill,
                spill_if_wait_gt=spill_gt,
                allow_circuit_spill=allow_fallback,
                deadline=deadline,
            )
            model_name = self.models.resolve(active_role)

            rem = self._remaining_sec(deadline)
            if rem is not None and rem <= self.config.hard_stop_buffer_sec:
                await self.pacer.finalize_usage(res_id, active_role, 0)
                raise BudgetExceededError(
                    f"Chỉ còn {rem:.1f}s trước deadline sau khi chờ pacer."
                )

            # Nếu bị tràn tải sang swift/flash -> tắt thinking cho nhanh & ổn định
            eff_reasoning = current_reasoning
            if active_role != "pro" and eff_reasoning == "low":
                eff_reasoning = "none"

            req_timeout = (
                self.config.request_timeout_plain_sec
                if eff_reasoning == "none"
                else self.config.request_timeout_reasoning_sec
            )
            if rem is not None:
                req_timeout = max(10.0, min(req_timeout, rem - 5.0))

            kwargs = self._build_request_kwargs(
                model_name=model_name,
                messages=messages,
                reasoning=eff_reasoning,
                tools=tools,
                tool_choice=tool_choice,
                max_tokens=current_max_tokens,
                temperature=temperature,
                timeout_sec=req_timeout,
            )

            try:
                response = await self._client.chat.completions.create(**kwargs)
                result = self._parse_response(response, model_name)
                await self.pacer.finalize_usage(res_id, active_role, result.total_tokens)
                await self.pacer.report_success(active_role)

                def _has_truncated_tool_call(tcs: list[dict[str, Any]]) -> bool:
                    for tc in tcs:
                        fn = tc.get("name")
                        raw_a = tc.get("arguments") or ""
                        try:
                            parsed = json.loads(raw_a)
                            if not isinstance(parsed, dict):
                                return True
                        except Exception:
                            return True
                        if fn == "write_file" and (not parsed.get("path") or parsed.get("content") is None):
                            return True
                        if fn == "run_harness_python" and not parsed.get("script"):
                            return True
                        if fn == "run_shell" and not parsed.get("command"):
                            return True
                    return False

                if (
                    result.finish_reason == "length"
                    and (
                        (not (result.content or "").strip() and not result.tool_calls)
                        or _has_truncated_tool_call(result.tool_calls)
                    )
                    and attempt < self.config.max_api_retries
                ):
                    logger.warning(
                        "[LLM] %s chạm finish_reason='length' (max_tokens=%s) làm cụt nội dung/tool_call -> nâng giới hạn và gọi lại",
                        model_name,
                        kwargs["max_tokens"],
                    )
                    current_max_tokens = self.config.max_tokens_reasoning_retry
                    if current_reasoning == "xhigh":
                        current_reasoning = "medium"
                    elif current_reasoning == "medium":
                        current_reasoning = "low"
                    continue

                return result

            except openai.BadRequestError as err:
                await self.pacer.finalize_usage(res_id, active_role, 0)
                if self._is_context_error(err):
                    raise ContextOverflowError(str(err)) from err
                if self._is_ai_guard_error(err) and allow_fallback and attempt < 2:
                    logger.warning(
                        "[LLM] AI Guard chặn trên %s -> thử chuyển model khác (lần %d)",
                        model_name,
                        attempt + 1,
                    )
                    preferred_role = "flash" if active_role != "flash" else "swift"
                    await asyncio.sleep(0.5)
                    continue
                raise

            except openai.RateLimitError as err:
                await self.pacer.finalize_usage(res_id, active_role, 0)
                last_error = err
                consecutive_429 += 1
                logger.warning(
                    "[LLM] 429 RateLimit trên %s (lần %d)",
                    model_name,
                    consecutive_429,
                )
                # Báo pacer khóa nhẹ model vừa chạm 429; nếu 2 lần liên tiếp thì đặt cooldown chung 15s.
                # Nếu cùng model bị 429 lặp lại qua nhiều bước -> mở circuit breaker để đi thẳng model dự phòng.
                await self.pacer.report_rate_limit(
                    active_role,
                    is_global=(consecutive_429 >= 2),
                    circuit_threshold=self.config.role_circuit_429_threshold,
                    circuit_window_sec=self.config.role_circuit_fail_window_sec,
                    circuit_block_sec=self.config.role_circuit_block_sec,
                    circuit_max_block_sec=self.config.role_circuit_max_block_sec,
                )
                if consecutive_429 >= 2:
                    wait = min(15.0 + random.uniform(1.0, 4.0), self.config.rate_limit_max_wait_sec)
                    rem = self._remaining_sec(deadline)
                    if rem is not None and wait >= rem - self.config.hard_stop_buffer_sec:
                        raise BudgetExceededError("Hết thời gian chờ 429.") from err
                    await asyncio.sleep(wait)
                else:
                    await asyncio.sleep(1.5)

            except (
                openai.APITimeoutError,
                openai.APIConnectionError,
                openai.InternalServerError,
                openai.APIStatusError,
            ) as err:
                await self.pacer.finalize_usage(res_id, active_role, 0)
                last_error = err
                status = getattr(err, "status_code", None)
                logger.warning(
                    "[LLM] Lỗi %s (HTTP %s) trên %s: %s",
                    type(err).__name__,
                    status,
                    model_name,
                    str(err)[:200],
                )
                if status is not None and 400 <= status < 500 and status != 429:
                    raise

                # Timeout/5xx lặp lại trên cùng model -> mở circuit breaker để tránh mất 60s+ mỗi lần thử lại
                await self.pacer.report_role_error(
                    active_role,
                    circuit_threshold=self.config.role_circuit_error_threshold,
                    circuit_window_sec=self.config.role_circuit_fail_window_sec,
                    circuit_block_sec=self.config.role_circuit_block_sec,
                    circuit_max_block_sec=self.config.role_circuit_max_block_sec,
                )

                # Nếu timeout / lỗi server -> đổi model dự phòng ngay
                if allow_fallback:
                    if active_role == "pro":
                        preferred_role = "swift"
                    elif active_role == "swift":
                        preferred_role = "flash"

                wait = min(2.0 * (attempt + 1) + random.uniform(0.2, 1.0), 12.0)
                rem = self._remaining_sec(deadline)
                if rem is not None and wait >= rem - self.config.hard_stop_buffer_sec:
                    raise BudgetExceededError(
                        "Không đủ thời gian retry lỗi server."
                    ) from err
                await asyncio.sleep(wait)

        assert last_error is not None
        raise last_error

    def total_usage(self) -> dict[str, int]:
        """Tổng hợp toàn bộ token và số lần gọi qua cả 3 model."""
        return {
            "calls": sum(s.calls for s in self.usage_by_model.values()),
            "prompt_tokens": sum(
                s.prompt_tokens for s in self.usage_by_model.values()
            ),
            "completion_tokens": sum(
                s.completion_tokens for s in self.usage_by_model.values()
            ),
            "total_tokens": sum(s.total_tokens for s in self.usage_by_model.values()),
        }
