"""SovereignAgent — Lớp harness chính kế thừa BaseAgent của Harbor 0.27.0.

Đặc trưng kiến trúc:
- Tuân thủ đầy đủ hợp đồng Harbor 0.27.0 (`MODEL_CONNECTION`, `AgentCapabilities(base_url=True)`).
- Hỗ trợ tự động cả 2 chế độ: CLI/Data/Web (89 task) và GUI Desktop (11 task).
- Điều phối 3 mô hình theo hướng ưu tiên độ chính xác tối đa:
  * V Pro (`reasoning="medium"` ở bước lập kế hoạch & kiểm chứng, `"low"` ở bước thực thi).
  * V Swift (đối chiếu chéo Vision + dự phòng khi V Pro chạm 429).
  * V Flash (tự động hỗ trợ ngữ cảnh siêu dài tới 128K token + dự phòng).
- Quản lý ngữ cảnh chủ động (giữ cặp assistant/tool_calls nguyên vẹn, chỉ giữ ảnh GUI mới nhất).
- Tự kiểm chứng đầu ra trước khi kết thúc và ghi `trajectory.json` chuẩn ATIF-v1.8 sau từng bước.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from .config import HarnessConfig, ModelRegistry, ModelRole, ReasoningLevel
from .llm import GLOBAL_PACER, BudgetExceededError, ContextOverflowError, LLMClient
from .prompts import CLI_SYSTEM_PROMPT, GUI_SYSTEM_PROMPT
from .tools import ToolExecutor, truncate_output
from .trajectory import TrajectoryRecorder, populate_agent_context

logger = logging.getLogger(__name__)


def _detect_gui_task(instruction: str) -> bool:
    text = instruction.lower()
    return "gui.local:8000" in text or "/app/.gui_token" in text or "/v1/screenshot" in text


def _estimate_messages_chars(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        total += len(str(part.get("text", "")))
                    elif part.get("type") == "image_url":
                        # 1 ảnh ~ 1500-2000 token ~ 6000-8000 ký tự ước lượng
                        total += 8000
        if m.get("tool_calls"):
            total += len(str(m["tool_calls"]))
    return total


def _strip_old_images(messages: list[dict[str, Any]], *, keep_latest: int = 1) -> None:
    """Giữ tối đa `keep_latest` tin nhắn chứa ảnh gần nhất, thay ảnh cũ bằng mô tả gọn."""
    img_indices: list[int] = []
    for idx, m in enumerate(messages):
        c = m.get("content")
        if isinstance(c, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in c
        ):
            img_indices.append(idx)

    if len(img_indices) <= keep_latest:
        return

    for idx in img_indices[:-keep_latest]:
        c = messages[idx].get("content")
        if not isinstance(c, list):
            continue
        texts = [
            str(p.get("text", ""))
            for p in c
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        summary = " ".join(t.strip() for t in texts if t.strip())
        messages[idx]["content"] = (
            f"[Ảnh chụp màn hình ở bước trước đã được thu gọn để tiết kiệm ngữ cảnh] {summary}"
        ).strip()


def _compact_history(messages: list[dict[str, Any]], *, keep_recent_turns: int) -> None:
    """Nén gọn nội dung tool output cũ mà vẫn giữ NGUYÊN cấu trúc cặp assistant(tool_calls) <-> tool."""
    # Giữ nguyên message[0] (system) và message[1] (user instruction gốc)
    # Tìm các vị trí bắt đầu lượt assistant
    assistant_indices = [
        i for i in range(2, len(messages)) if messages[i].get("role") == "assistant"
    ]
    if len(assistant_indices) <= keep_recent_turns:
        return

    cutoff = assistant_indices[-keep_recent_turns]
    for i in range(2, cutoff):
        m = messages[i]
        role = m.get("role")
        c = m.get("content")
        if role == "tool" and isinstance(c, str) and len(c) > 500:
            m["content"] = (
                c[:300]
                + f"\n... [kết quả tool cũ đã rút gọn, gốc {len(c)} ký tự] ...\n"
                + c[-140:]
            )
        elif role == "user" and isinstance(c, str) and len(c) > 1000:
            m["content"] = truncate_output(c, 800)


class SovereignAgent(BaseAgent):
    """Harness chính thức của đội cho VNPT AI Hackathon 2026 - Track 2."""

    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name() -> str:
        return "sovereign-agent"

    def version(self) -> str | None:
        return "0.2.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        """Chuẩn bị thư mục /app/output trong container task (không dùng mạng ngoài)."""
        try:
            await environment.exec("mkdir -p /app/output", timeout_sec=15)
        except Exception as exc:
            logger.warning("[SovereignAgent] setup warning: %s", exc)

    async def _initial_workspace_snapshot(self, environment: BaseEnvironment) -> str:
        """Chụp nhanh cây thư mục /app (chỉ đọc) ở đầu task CLI để tiết kiệm 1 lượt LLM."""
        try:
            res = await environment.exec(
                "ls -la /app 2>/dev/null; echo '--- /app/files ---'; "
                "find /app -maxdepth 3 -not -path '*/.*' 2>/dev/null | sort | head -n 120",
                timeout_sec=15,
            )
            return truncate_output(str(res.stdout or "").strip(), 4000)
        except Exception as exc:
            return f"(không lấy được danh sách thư mục ban đầu: {exc})"

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        config = HarnessConfig()
        start_ts = time.monotonic()
        deadline = start_ts + config.task_timeout_sec
        is_gui = _detect_gui_task(instruction)
        max_steps = config.max_steps_gui if is_gui else config.max_steps_cli

        # Đọc thông tin kết nối model động (không bao giờ hardcode URL/key/thứ tự model)
        base_url = self.model_connection.resolved_base_url
        api_key = self.model_connection.api_key
        fallback_model = self.model_connection.model_id
        models = ModelRegistry.from_env(fallback_model_id=fallback_model)

        llm = LLMClient(
            base_url=base_url,
            api_key=api_key,
            models=models,
            config=config,
        )

        work_tmp = Path(tempfile.mkdtemp(prefix="sov_agent_"))
        recorder = TrajectoryRecorder(
            logs_dir=self.logs_dir,
            config=config,
            default_model=models.pro,
        )
        executor = ToolExecutor(
            environment=environment,
            llm=llm,
            trajectory=recorder,
            config=config,
            is_gui_task=is_gui,
            work_tmp_dir=work_tmp,
            deadline=deadline,
        )
        tool_defs = executor.definitions()
        recorder.tool_definitions = tool_defs

        system_prompt = GUI_SYSTEM_PROMPT if is_gui else CLI_SYSTEM_PROMPT
        user_content = f"## ĐỀ BÀI NHIỆM VỤ\n\n{instruction.strip()}"
        if not is_gui:
            snapshot = await self._initial_workspace_snapshot(environment)
            user_content += (
                f"\n\n## HIỆN TRẠNG THƯ MỤC `/app` BAN ĐẦU (chỉ đọc)\n```\n{snapshot}\n```\n\n"
                "Hãy đọc kỹ mọi quy chế/tài liệu liên quan trước, lập kế hoạch rõ ràng, "
                "thực thi bằng công cụ chính xác, kiểm tra lại từng đầu ra rồi gọi `finish`."
            )
        else:
            user_content += (
                "\n\nĐây là **task GUI Desktop**: hãy gọi `gui_screenshot` trước để quan sát màn hình "
                "và chỉ tương tác phần mềm qua `gui_screenshot` / `gui_action`."
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        recorder.add_user_step(user_content)

        wrap_up_warned = False
        no_tool_nudges = 0
        recent_signatures: list[str] = []
        finished_ok = False
        self_verified = False
        stop_reason = "max_steps"
        need_deep_think_next = True  # Bật suy luận ở bước lập kế hoạch, sau đọc tài liệu, hoặc sau lỗi

        GLOBAL_PACER.register_task()
        try:
            for step_idx in range(1, max_steps + 1):
                remaining = deadline - time.monotonic()
                if remaining <= config.hard_stop_buffer_sec:
                    stop_reason = "deadline"
                    logger.warning("[Agent] Hết thời gian tại bước %d (còn %.1fs)", step_idx, remaining)
                    break

                # Nhắc chốt kết quả khi thời gian còn dưới 90 giây
                if not wrap_up_warned and remaining <= config.wrap_up_before_sec:
                    wrap_up_warned = True
                    msg = (
                        f"[CẢNH BÁO THỜI GIAN] Chỉ còn khoảng {int(remaining)} giây! "
                        "Hãy hoàn thiện và ghi ngay mọi tệp đầu ra bắt buộc vào `/app/output/` "
                        "rồi gọi `finish` để kiểm tra. Không để hết giờ mà thiếu file kết quả."
                    )
                    messages.append({"role": "user", "content": msg})
                    recorder.add_system_step(msg)

                # Thu gọn ảnh cũ (chỉ giữ ảnh GUI gần nhất) và nén tool output cũ
                _strip_old_images(messages, keep_latest=1)
                _compact_history(messages, keep_recent_turns=config.keep_recent_turns)

                # Chọn model và mức suy luận: bật reasoning='low' đúng thời điểm quan trọng
                # (bước đầu, sau khi đọc PDF/ảnh/lỗi, hoặc lúc chốt bài), còn bước chạy tool mượt dùng 'none' cho nhanh!
                est_chars = _estimate_messages_chars(messages)
                role: ModelRole = config.primary_role
                reasoning: ReasoningLevel = config.reasoning_execution

                if is_gui:
                    # Task GUI cần suy luận gọn (low, max_tokens=2048) ở mỗi bước để đọc màn hình chính xác và không bấm lặp mù quáng
                    reasoning = "low"
                elif step_idx <= 2 or need_deep_think_next:
                    reasoning = config.reasoning_planning
                    need_deep_think_next = False
                elif wrap_up_warned or step_idx >= max_steps - 3:
                    reasoning = config.reasoning_verify

                if est_chars > config.long_context_char_threshold:
                    # Nếu lịch sử đã rất dài (> ~40K token), nén mạnh hơn; nếu vẫn lớn -> dùng V Flash (128K)
                    _compact_history(messages, keep_recent_turns=3)
                    est_chars = _estimate_messages_chars(messages)
                    if est_chars > config.long_context_char_threshold:
                        logger.info(
                            "[Agent] Ngữ cảnh dài (%d chars) -> chuyển sang v-flash (128K)",
                            est_chars,
                        )
                        role = config.long_context_role
                        reasoning = "low"

                gui_max_tokens = 2048 if is_gui else None

                # Gọi LLM (tự động xử lý ContextOverflowError bằng cách nén sâu hoặc chuyển v-flash)
                try:
                    result = await llm.chat(
                        messages,
                        role=role,
                        reasoning=reasoning,
                        tools=tool_defs,
                        tool_choice="auto",
                        max_tokens=gui_max_tokens,
                        deadline=deadline,
                    )
                except ContextOverflowError:
                    logger.warning("[Agent] Vượt ngữ cảnh -> nén mạnh & chuyển sang v-flash (128K)")
                    _strip_old_images(messages, keep_latest=1)
                    _compact_history(messages, keep_recent_turns=2)
                    result = await llm.chat(
                        messages,
                        role=config.long_context_role,
                        reasoning="low",
                        tools=tool_defs,
                        tool_choice="auto",
                        deadline=deadline,
                    )
                except BudgetExceededError:
                    stop_reason = "budget_exceeded"
                    break

                messages.append(result.raw_message)

                # Trường hợp model trả lời text mà không gọi tool
                if not result.tool_calls:
                    recorder.add_agent_step(result=result, reasoning_effort=reasoning)
                    no_tool_nudges += 1
                    if no_tool_nudges >= 3:
                        stop_reason = "no_tool_calls"
                        break
                    nudge = (
                        "Bạn chưa gọi công cụ nào ở lượt vừa rồi. Nếu đã hoàn thành tất cả các yêu cầu "
                        "và ghi đủ file đầu ra trong `/app/output/`, hãy gọi công cụ `finish` kèm `output_paths` "
                        "để hệ thống xác minh. Nếu chưa xong, hãy tiếp tục gọi công cụ để thực thi bước tiếp theo."
                    )
                    messages.append({"role": "user", "content": nudge})
                    continue

                no_tool_nudges = 0
                step_observations: list[tuple[str | None, str]] = []
                pending_images: list[tuple[str, str, str]] = []
                step_sigs: list[str] = []

                for tc in result.tool_calls:
                    tc_id = tc["id"]
                    tc_name = tc["name"]
                    tc_args = tc["arguments"]
                    step_sigs.append(f"{tc_name}:{tc_args[:160]}")

                    out = await executor.execute(tc_name, tc_args)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": out.text,
                        }
                    )
                    step_observations.append((tc_id, out.text))

                    if out.image_b64:
                        pending_images.append(
                            (
                                out.image_b64,
                                out.image_mime,
                                out.image_caption or "Ảnh chụp màn hình mới nhất",
                            )
                        )
                    if out.finished:
                        # Bắt buộc 1 lượt tự kiểm chứng cuối bằng v-pro (nếu còn > 90s) để bắt lỗi tinh vi trước khi chốt!
                        rem_now = deadline - time.monotonic()
                        if not self_verified and rem_now > 90.0 and step_idx < max_steps - 2:
                            self_verified = True
                            need_deep_think_next = True
                            verify_msg = (
                                out.text
                                + "\n\n[TỰ KIỂM CHỨNG LẦN CUỐI BẰNG V-PRO — BẮT BUỘC]\n"
                                "Khoan dừng! Hãy đối chiếu kỹ TỪNG YÊU CẦU trong đề bài và quy chế với kết quả thực tế ở trên:\n"
                                "1) Đúng tên file đầu ra, đúng tên khóa JSON/cột CSV/sheet Excel, đúng kiểu dữ liệu (số nguyên int vs chuỗi, ngày YYYY-MM-DD vs dd/mm/yyyy)?\n"
                                "2) Có bỏ sót điều khoản ngoại lệ, thứ tự ưu tiên mã lý do, quy tắc làm tròn, ngày chốt, hay mục nào chưa xử lý trên web/mail/GUI không?\n"
                                "3) Có chắc chắn KHÔNG tạo tác động phụ ngoài phạm vi và KHÔNG sửa file gốc không?\n"
                                "-> Nếu phát hiện bất kỳ sai sót nào, hãy sửa NGAY. Nếu kiểm tra xong thấy CHẮC CHẮN 100% đúng hết, hãy gọi lại `finish` để chốt!"
                            )
                            # Cập nhật lại message tool vừa append để model thấy yêu cầu tự kiểm chứng
                            messages[-1]["content"] = verify_msg
                            step_observations[-1] = (tc_id, verify_msg)
                        else:
                            finished_ok = True
                    # Nếu vừa đọc quy chế/ảnh hoặc vừa gặp lỗi -> bật suy luận kỹ ở lượt kế tiếp
                    if tc_name in ("inspect_document", "inspect_image") or (
                        "exit_code=0" not in out.text and tc_name in ("run_shell", "run_harness_python")
                    ) or "[LỖI" in out.text or "[CHƯA THỂ KẾT THÚC" in out.text or "MÀN HÌNH KHÔNG HỀ THAY ĐỔI" in out.text:
                        need_deep_think_next = True

                recorder.add_agent_step(
                    result=result,
                    reasoning_effort=reasoning,
                    observations=step_observations,
                )

                if finished_ok:
                    stop_reason = "finished"
                    break

                # Đính kèm ảnh màn hình GUI mới nhất vào 1 tin nhắn user gọn để model nhìn thấy ở lượt sau
                if pending_images:
                    b64, mime, caption = pending_images[-1]
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                                {
                                    "type": "text",
                                    "text": (
                                        f"{caption}. Hãy quan sát kỹ ảnh trên (dùng lưới tọa độ đỏ để xác định x, y "
                                        "hoặc dùng `gui_screenshot(crop_box=...)` để phóng to nếu cần đọc chữ nhỏ/soi con dấu) "
                                        "và thực hiện bước tiếp theo."
                                    ),
                                },
                            ],
                        }
                    )

                # Chống kẹt vòng lặp: phát hiện nếu lặp nguyên si cùng 1 lời gọi tool 3 lần liên tiếp
                sig = "|".join(step_sigs)
                recent_signatures.append(sig)
                if len(recent_signatures) >= 3 and len(set(recent_signatures[-3:])) == 1:
                    warn = (
                        "[CẢNH BÁO LẶP] Bạn vừa lặp lại đúng cùng một thao tác 3 lần liên tiếp. "
                        "Hãy dừng lại, suy nghĩ cách tiếp cận khác (vd kiểm tra lại tọa độ, cuộn trang, "
                        "hoặc kiểm tra lại đường dẫn/quy chế) thay vì lặp lại y hệt!"
                    )
                    messages.append({"role": "user", "content": warn})
                    recorder.add_system_step(warn)
                    recent_signatures.clear()
                    need_deep_think_next = True

        finally:
            GLOBAL_PACER.unregister_task()
            elapsed = round(time.monotonic() - start_ts, 2)
            usage_summary = llm.total_usage()
            meta = {
                "stop_reason": stop_reason,
                "finished_ok": finished_ok,
                "is_gui_task": is_gui,
                "elapsed_sec": elapsed,
                "usage_total": usage_summary,
                "usage_by_model": {
                    m: {
                        "calls": s.calls,
                        "prompt_tokens": s.prompt_tokens,
                        "completion_tokens": s.completion_tokens,
                        "total_tokens": s.total_tokens,
                    }
                    for m, s in llm.usage_by_model.items()
                },
            }
            recorder.save(extra_root=meta)
            populate_agent_context(context, llm.usage_by_model, metadata=meta)
            await llm.close()
            shutil.rmtree(work_tmp, ignore_errors=True)
