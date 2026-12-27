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

import asyncio
import json
import logging
import os
import re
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
from .prompts import CLI_SYSTEM_PROMPT, GUI_SYSTEM_PROMPT, PLANNER_PROMPT
from .tools import READ_ONLY_TOOLS, ToolExecutor, truncate_output
from .trajectory import TrajectoryRecorder, populate_agent_context

logger = logging.getLogger(__name__)


def _detect_gui_task(instruction: str) -> bool:
    text = instruction.lower()
    return "gui.local:8000" in text or "/app/.gui_token" in text or "/v1/screenshot" in text


def _detect_x11_task(instruction: str) -> bool:
    if _detect_gui_task(instruction):
        return False
    text = instruction.lower()
    return "display=:99" in text or "xdotool" in text


def _requires_output_file(instruction: str) -> bool:
    """Đề có yêu cầu tường minh file cụ thể trong /app/output/ hay không."""
    return bool(re.search(r"/app/output/[A-Za-z0-9_.-]+", instruction or ""))


def _emergency_allowed_tool_names(
    *, is_gui: bool, is_x11: bool, requires_output_file: bool
) -> set[str]:
    """Bộ tool tối giản ở mốc khẩn cấp.

    Task X11 chỉ chấm qua ứng dụng (không yêu cầu /app/output/) phải giữ x11_screen để bấm
    'Lưu đáp án', không ép write_file ghi sai chỗ. Task X11 có yêu cầu file output tường minh
    (vd answer.json) vẫn được ghi file song song.
    """
    if is_gui:
        return {"write_file", "finish"}
    if is_x11:
        if requires_output_file:
            return {"x11_screen", "write_file", "run_shell", "run_harness_python", "finish"}
        return {"x11_screen", "finish"}
    return {"write_file", "run_shell", "run_harness_python", "finish"}


_PLANNER_KEYWORD_GROUPS: tuple[tuple[str, ...], ...] = (
    (
        "nhiều thư mục",
        "nhiều tệp",
        "nhiều file",
        "nhiều bản ghi",
        "nhiều dòng",
        "nhiều trang",
        "nhiều sheet",
        "nhiều danh sách",
        "nhiều nguồn",
        "chia_se",
    ),
    ("đối chiếu", "ba bên", "tổng hợp", "so sánh", "chênh lệch", "khớp"),
    ("rà soát", "nhật ký", "sao lưu", "khôi phục", "phân tích", "thống kê", "báo cáo"),
    ("mỗi ", "tất cả", "danh sách", "nhiều trường", "nhiều mục", "từng "),
)


def _should_use_planner(
    instruction: str,
    *,
    config: HarnessConfig,
    is_gui: bool = False,
    is_x11: bool = False,
) -> bool:
    """Planner có điều kiện: chỉ bật cho task CLI đủ phức tạp theo độ dài + nhóm từ khóa."""
    if not config.planner_enabled or is_gui or is_x11:
        return False
    text = (instruction or "").lower()
    score = 0
    if len(text) >= config.planner_min_chars:
        score += 1
    if len(text) >= config.planner_long_chars:
        score += 1
    for group in _PLANNER_KEYWORD_GROUPS:
        if any(kw in text for kw in group):
            score += 1
    return score >= config.planner_min_score


def _parse_planner_plan(raw: str, max_chars: int) -> str:
    """Chuẩn hóa output planner (JSON hoặc text) thành kế hoạch gọn, giới hạn ký tự."""
    text = (raw or "").strip()
    if not text:
        return ""
    cleaned = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    data: Any = None
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(cleaned[start : end + 1])
        except Exception:
            data = None

    plan = ""
    if isinstance(data, dict):
        lines: list[str] = []
        mapping = (
            ("muc_tieu", "Mục tiêu"),
            ("output", "Output"),
            ("quy_tac", "Quy tắc"),
            ("buoc_thuc_hien", "Các bước"),
            ("kiem_chung", "Kiểm chứng"),
        )
        for key, label in mapping:
            val = data.get(key)
            if isinstance(val, list):
                items = [str(item).strip() for item in val if str(item).strip()]
                if items:
                    lines.append(f"- {label}: " + "; ".join(items[:6]))
            elif val is not None and str(val).strip():
                lines.append(f"- {label}: {str(val).strip()}")
        plan = "\n".join(lines)
    if not plan:
        plan = cleaned
    if max_chars > 0 and len(plan) > max_chars:
        plan = plan[: max_chars - 40].rstrip() + "\n... [kế hoạch đã rút gọn]"
    return plan.strip()


async def _plan_task(
    llm: LLMClient,
    *,
    instruction: str,
    snapshot: str,
    config: HarnessConfig,
    deadline: float,
    recorder: TrajectoryRecorder,
) -> tuple[str, bool]:
    """Gọi 1 lượt planner nhẹ (không tool) cho task phức tạp; lỗi thì bỏ qua an toàn."""
    if not _should_use_planner(instruction, config=config):
        return "", False
    if deadline - time.monotonic() <= config.planner_min_remaining_sec:
        return "", False

    snap = truncate_output(snapshot or "(không có)", config.planner_snapshot_chars)
    planner_messages = [
        {"role": "system", "content": PLANNER_PROMPT},
        {
            "role": "user",
            "content": (
                f"## ĐỀ BÀI\n{instruction.strip()}\n\n"
                f"## DANH SÁCH /app BAN ĐẦU\n```\n{snap}\n```"
            ),
        },
    ]
    try:
        result = await llm.chat(
            planner_messages,
            role=config.primary_role,
            reasoning=config.planner_reasoning,
            tools=None,
            max_tokens=config.planner_max_tokens,
            deadline=deadline,
        )
    except Exception as exc:
        logger.warning("[Planner] Bỏ qua lập kế hoạch do lỗi: %s", exc)
        return "", False

    recorder.add_agent_step(
        result=result,
        reasoning_effort=config.planner_reasoning,
        extra={"planner": True},
    )
    plan = _parse_planner_plan(
        result.content or result.reasoning_content or "",
        config.planner_max_plan_chars,
    )
    if plan:
        logger.info("[Planner] Đã lập kế hoạch ban đầu (%d ký tự)", len(plan))
    return plan, bool(plan)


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


def _compact_history(
    messages: list[dict[str, Any]],
    *,
    keep_recent_turns: int,
    protected_call_ids: set[str] | None = None,
    aggressive: bool = False,
) -> None:
    """Nén gọn tool output lớn và code cũ mà KHÔNG làm mất quy chế/tài liệu đã đọc (inspect_document/inspect_image)."""
    assistant_indices = [
        i for i in range(2, len(messages)) if messages[i].get("role") == "assistant"
    ]
    if len(assistant_indices) <= keep_recent_turns:
        return

    protected = protected_call_ids or set()
    cutoff = assistant_indices[-keep_recent_turns]
    tool_limit = 550 if aggressive else 1100

    for i in range(2, cutoff):
        m = messages[i]
        role = m.get("role")
        c = m.get("content")
        if role == "tool" and isinstance(c, str):
            tc_id = str(m.get("tool_call_id") or "")
            # Bảo vệ kết quả đọc quy chế/tài liệu/ảnh (chỉ cắt nếu quá dài hoặc ở chế độ emergency overflow)
            if tc_id in protected:
                max_prot = 2500 if aggressive else 6000
                if len(c) > max_prot:
                    m["content"] = truncate_output(c, max_prot)
                continue
            if len(c) > tool_limit:
                head = int(tool_limit * 0.65)
                tail = max(160, tool_limit - head - 80)
                m["content"] = (
                    c[:head]
                    + f"\n... [kết quả tool cũ đã rút gọn, gốc {len(c)} ký tự] ...\n"
                    + c[-tail:]
                )
        elif role == "user" and isinstance(c, str) and len(c) > 1200:
            m["content"] = truncate_output(c, 900)
        elif role == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                fname = fn.get("name")
                fargs = fn.get("arguments")
                if fname == "update_brief" and isinstance(fargs, str) and len(fargs) > 120:
                    # Nội dung brief đã được ghim trong system prompt -> không gửi lặp lại trong lịch sử
                    fn["arguments"] = '{"content": "[đã ghim trong system prompt]"}'
                elif fname in ("write_file", "run_harness_python", "run_shell", "inspect_image") and isinstance(fargs, str) and len(fargs) > 240:
                    try:
                        parsed = json.loads(fargs)
                        if isinstance(parsed, dict):
                            # Nén tham số dài của tool cũ (chỉ ở lượt cũ ngoài keep_recent_turns);
                            # kết quả tool vẫn còn nên model biết đã làm gì mà không gửi lại toàn bộ code/lệnh.
                            changed = False
                            for k, lim, head in (
                                ("content", 400, 220),
                                ("script", 400, 220),
                                ("command", 240, 140),
                                ("question", 180, 100),
                            ):
                                val = parsed.get(k)
                                if isinstance(val, str) and len(val) > lim:
                                    orig_len = len(val)
                                    parsed[k] = val[:head] + f"\n... [nội dung cũ đã thu gọn, gốc {orig_len} ký tự]"
                                    changed = True
                            if changed:
                                fn["arguments"] = json.dumps(parsed, ensure_ascii=False)
                    except Exception:
                        pass


class SovereignAgent(BaseAgent):
    """Harness chính thức của đội cho VNPT AI Hackathon 2026 - Track 2."""

    MODEL_CONNECTION = Terminus2.MODEL_CONNECTION
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name() -> str:
        return "sovereign-agent"

    def version(self) -> str | None:
        return "0.3.0"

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

    async def _snapshot_source_manifest(self, environment: BaseEnvironment) -> dict[str, str]:
        """Lưu SHA-256 thư mục nguồn chỉ-đọc ở đầu task để finish() chống rớt Integrity Gate."""
        try:
            res = await environment.exec(
                'for d in /app/files /app/du_lieu_cu /app/logs; do '
                '[ -d "$d" ] && find "$d" -type f -exec sha256sum {} +; done | sort',
                timeout_sec=15,
            )
            if res.return_code != 0:
                return {}
            manifest: dict[str, str] = {}
            for line in str(res.stdout or "").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    manifest[parts[1].strip()] = parts[0].strip()
            return manifest
        except Exception:
            return {}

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
        is_x11 = _detect_x11_task(instruction)
        requires_output_file = _requires_output_file(instruction)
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

        # Chụp song song cây /app và SHA-256 thư mục nguồn ở đầu task
        if not is_gui:
            snapshot, source_manifest = await asyncio.gather(
                self._initial_workspace_snapshot(environment),
                self._snapshot_source_manifest(environment),
            )
        else:
            snapshot = ""
            source_manifest = await self._snapshot_source_manifest(environment)

        executor = ToolExecutor(
            environment=environment,
            llm=llm,
            trajectory=recorder,
            config=config,
            is_gui_task=is_gui,
            is_x11_task=is_x11,
            instruction=instruction,
            source_manifest=source_manifest,
            work_tmp_dir=work_tmp,
            deadline=deadline,
        )
        tool_defs = executor.definitions()
        recorder.tool_definitions = tool_defs

        # Bộ tool tối giản dùng khi chạm mốc khẩn cấp <= 60s (khóa đọc thêm; X11 giữ x11_screen để bấm lưu)
        emergency_allowed = _emergency_allowed_tool_names(
            is_gui=is_gui,
            is_x11=is_x11,
            requires_output_file=requires_output_file,
        )
        emergency_tool_defs = [
            td for td in tool_defs if (td.get("function") or {}).get("name") in emergency_allowed
        ]

        system_prompt = GUI_SYSTEM_PROMPT if is_gui else CLI_SYSTEM_PROMPT
        user_content = f"## ĐỀ BÀI NHIỆM VỤ\n\n{instruction.strip()}"
        if not is_gui:
            user_content += (
                f"\n\n## HIỆN TRẠNG THƯ MỤC `/app` BAN ĐẦU (chỉ đọc)\n```\n{snapshot}\n```\n\n"
                "Hãy đọc kỹ mọi quy chế/tài liệu liên quan trước, lập kế hoạch rõ ràng, "
                "thực thi bằng công cụ chính xác, kiểm tra lại từng đầu ra rồi gọi `finish`."
            )
            if is_x11:
                user_content += (
                    "\n\nĐây là **task phần mềm Desktop X11 (`DISPLAY=:99`)**: hãy gọi ngay `x11_screen()` "
                    "để quan sát màn hình có lưới tọa độ đỏ, và gộp chuỗi thao tác vào mảng `actions` của `x11_screen`.\n"
                    "Quy tắc thao tác X11 chính xác:\n"
                    "- Tọa độ click luôn là tọa độ gốc X11 1280x800 (số trên lưới đỏ; ảnh crop có ghi offset). "
                    "Sau khi click chọn dòng/tab, kiểm tra kỹ tên/highlight đang chọn trước khi bấm Duyệt/Từ chối.\n"
                    "- Điền form: click đúng ô đầu tiên rồi gõ tuần tự bằng Tab; mỗi trường chỉ gõ 1 lần. "
                    "Muốn sửa 1 ô: click ô đó, key Control_L+a, BackSpace, type. KHÔNG gửi lại nguyên chuỗi type "
                    "đã chạy (tool sẽ bỏ qua chuỗi lặp y hệt để tránh nối/ghi đè dữ liệu); sau khi bấm 'Lưu đáp án' "
                    "chỉ chụp/kiểm tra form để xác nhận, không điền lại toàn bộ form.\n"
                    "- Dropdown: click để mở, chọn bằng phím Home/Down/Up/Return (hoặc gõ chữ cái đầu) rồi xác nhận "
                    "giá trị hiển thị trước khi bấm nút. Mục đã xử lý không sửa lại được.\n"
                    "- Trước khi xử lý nhiều mục, ghi `update_brief` bảng quyết định (tên/mã -> duyệt hay từ chối + "
                    "mã lý do) và theo dõi đã xử lý đủ mọi mục trong phạm vi, không sót/nhầm người. Gần hết giờ ưu tiên "
                    "hoàn tất các mục còn lại trên app và ghi đúng số liệu thực tế vào `/app/output/answer.json`."
                )
        else:
            user_content += (
                "\n\nĐây là **task GUI Desktop**: hãy gọi `gui_screenshot` trước để quan sát màn hình, "
                "chỉ tương tác phần mềm qua `gui_screenshot` / `gui_action`, và LUÔN gộp nhiều thao tác vào mảng `actions`."
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        recorder.add_user_step(user_content)

        wrap_up_warned = False
        emergency_wrap_up_warned = False
        no_tool_nudges = 0
        recent_signatures: list[str] = []
        protected_call_ids: set[str] = set()
        finished_ok = False
        stop_reason = "max_steps"
        need_deep_think_next = True  # Bật suy luận ở bước lập kế hoạch, sau đọc tài liệu, hoặc sau lỗi
        planner_plan = ""
        planner_used = False

        GLOBAL_PACER.register_task()
        try:
            # Planner nhẹ có điều kiện: chỉ task CLI phức tạp và còn nhiều thời gian.
            # Kế hoạch được ghim vào system prompt (không chiếm lịch sử chat) và có thể điều chỉnh qua update_brief.
            if not is_gui and not is_x11:
                planner_plan, planner_used = await _plan_task(
                    llm,
                    instruction=instruction,
                    snapshot=snapshot,
                    config=config,
                    deadline=deadline,
                    recorder=recorder,
                )

            for step_idx in range(1, max_steps + 1):
                remaining = deadline - time.monotonic()
                if remaining <= config.hard_stop_buffer_sec:
                    stop_reason = "deadline"
                    logger.warning("[Agent] Hết thời gian tại bước %d (còn %.1fs)", step_idx, remaining)
                    break

                # Mốc 1: Nhắc chốt kết quả khi thời gian còn <= 120 giây
                if not wrap_up_warned and remaining <= config.wrap_up_before_sec:
                    wrap_up_warned = True
                    if is_x11 and not requires_output_file:
                        msg = (
                            f"[CẢNH BÁO THỜI GIAN] Chỉ còn khoảng {int(remaining)} giây! "
                            "Hãy dùng `x11_screen` hoàn tất các thao tác còn lại và bấm nút 'Lưu đáp án' "
                            "(hoặc phím Return) trên ứng dụng để lưu kết quả; bài này chỉ chấm qua ứng dụng, "
                            "KHÔNG ghi file vào `/app/output/`. Sau đó gọi `finish` ngay."
                        )
                    elif is_x11:
                        msg = (
                            f"[CẢNH BÁO THỜI GIAN] Chỉ còn khoảng {int(remaining)} giây! "
                            "Hãy dùng `x11_screen` xử lý nốt các mục còn lại trên ứng dụng, đồng thời ghi ngay "
                            "mọi tệp đầu ra bắt buộc vào `/app/output/` đúng định dạng rồi gọi `finish`."
                        )
                    else:
                        msg = (
                            f"[CẢNH BÁO THỜI GIAN] Chỉ còn khoảng {int(remaining)} giây! "
                            "Hãy hoàn thiện và ghi ngay mọi tệp đầu ra bắt buộc vào `/app/output/` "
                            "rồi gọi `finish` để kiểm tra. Không để hết giờ mà thiếu file kết quả."
                        )
                    messages.append({"role": "user", "content": msg})
                    recorder.add_system_step(msg)

                # Mốc 2 (Khẩn cấp): Còn <= 60 giây -> khóa tool đọc/khám phá mới, ép chốt kết quả đúng chỗ ngay!
                if not emergency_wrap_up_warned and remaining <= config.emergency_wrap_up_sec:
                    emergency_wrap_up_warned = True
                    if is_x11 and not requires_output_file:
                        emsg = (
                            f"[KHẨN CẤP - CÒN {int(remaining)} GIÂY] Các công cụ đọc/khám phá mới đã TẠM KHÓA! "
                            "Hãy NGAY LẬP TỨC dùng `x11_screen` điền nốt form và bấm nút 'Lưu đáp án' "
                            "(hoặc phím Return) trên ứng dụng; TUYỆT ĐỐI KHÔNG ghi `/app/output/` vì bài chỉ "
                            "chấm qua ứng dụng. Sau đó gọi `finish` ngay lập tức!"
                        )
                    elif is_x11:
                        emsg = (
                            f"[KHẨN CẤP - CÒN {int(remaining)} GIÂY] Các công cụ đọc/khám phá mới đã TẠM KHÓA! "
                            "Hãy NGAY LẬP TỨC dùng `x11_screen` xử lý nốt mục còn lại, ghi kết quả vào "
                            "`/app/output/` đúng định dạng đề bài rồi gọi `finish` ngay lập tức!"
                        )
                    else:
                        emsg = (
                            f"[KHẨN CẤP - CÒN {int(remaining)} GIÂY] Các công cụ đọc/khám phá mới đã TẠM KHÓA! "
                            "Hãy NGAY LẬP TỨC dùng `write_file` (hoặc script ngắn) ghi toàn bộ kết quả tốt nhất hiện có "
                            "vào `/app/output/` đúng định dạng đề bài rồi gọi `finish` ngay lập tức!"
                        )
                    messages.append({"role": "user", "content": emsg})
                    recorder.add_system_step(emsg)

                # Ghim kế hoạch ban đầu (planner) và bản ghi nhớ (brief) vào system prompt,
                # tránh gửi lặp trong lịch sử chat và không bị nén mất.
                if planner_plan or executor.brief_text:
                    sys_parts = [system_prompt]
                    if planner_plan:
                        sys_parts.append(
                            "## KẾ HOẠCH BAN ĐẦU (PLANNER — gợi ý, điều chỉnh khi dữ liệu thực tế khác)\n"
                            + planner_plan
                        )
                    if executor.brief_text:
                        sys_parts.append(
                            "## BỘ NHỚ GHIM (BRIEF — KHÔNG BAO GIỜ BỊ NÉN)\n"
                            + executor.brief_text
                        )
                    messages[0]["content"] = "\n\n".join(sys_parts)

                # Thu gọn ảnh cũ (chỉ giữ ảnh GUI/X11 gần nhất); CHỈ nén lịch sử khi ngữ cảnh thực sự lớn (> 85K chars)
                # để không bao giờ xóa mất quy chế / tài liệu vừa đọc ở các bước trước!
                _strip_old_images(messages, keep_latest=1)
                est_chars = _estimate_messages_chars(messages)
                if est_chars > config.compact_trigger_chars:
                    _compact_history(
                        messages,
                        keep_recent_turns=config.keep_recent_turns,
                        protected_call_ids=protected_call_ids,
                        aggressive=False,
                    )
                    est_chars = _estimate_messages_chars(messages)

                # Chọn model và mức suy luận: linh hoạt cho cả CLI, GUI và X11 để không bị kẹt Pacer
                role: ModelRole = config.primary_role
                reasoning: ReasoningLevel = config.reasoning_execution

                if emergency_wrap_up_warned:
                    reasoning = "none"
                elif is_gui or is_x11:
                    if step_idx <= 3 or need_deep_think_next or wrap_up_warned:
                        reasoning = "low"
                        need_deep_think_next = False
                    else:
                        reasoning = "none"
                elif step_idx <= 2 or need_deep_think_next:
                    reasoning = config.reasoning_planning
                    need_deep_think_next = False
                elif wrap_up_warned or step_idx >= max_steps - 3:
                    reasoning = config.reasoning_verify

                if est_chars > config.long_context_char_threshold:
                    # Nếu lịch sử đã rất dài (> ~40K token), nén mạnh hơn; nếu vẫn lớn -> dùng V Flash (128K)
                    _compact_history(
                        messages,
                        keep_recent_turns=4,
                        protected_call_ids=protected_call_ids,
                        aggressive=True,
                    )
                    est_chars = _estimate_messages_chars(messages)
                    if est_chars > config.long_context_char_threshold:
                        logger.info(
                            "[Agent] Ngữ cảnh dài (%d chars) -> chuyển sang v-flash (128K)",
                            est_chars,
                        )
                        role = config.long_context_role
                        reasoning = "none" if emergency_wrap_up_warned else "low"

                active_tools = emergency_tool_defs if emergency_wrap_up_warned else tool_defs
                gui_max_tokens = (3072 if reasoning != "none" else 2048) if is_gui else None
                # Giữ v-pro cho cả CLI lẫn GUI/X11 ở bước đọc chứng từ/quyết định/thao tác (đặc biệt Vòng 2 pro 280K TPM).
                # GUI/X11 chỉ được tràn sang v-swift/v-flash khi v-pro phải chờ > ngưỡng (10s) hoặc gặp lỗi/retry;
                # không tràn ngay như trước. CLI thường giữ chặt v-pro, chỉ tràn khi khẩn cấp/retry.
                proactive_spill = emergency_wrap_up_warned or is_gui or is_x11

                # Gọi LLM (tự động xử lý ContextOverflowError bằng cách nén sâu hoặc chuyển v-flash)
                try:
                    result = await llm.chat(
                        messages,
                        role=role,
                        reasoning=reasoning,
                        tools=active_tools,
                        tool_choice="auto",
                        max_tokens=gui_max_tokens,
                        deadline=deadline,
                        allow_proactive_spill=proactive_spill,
                    )
                except ContextOverflowError:
                    logger.warning("[Agent] Vượt ngữ cảnh -> nén mạnh & chuyển sang v-flash (128K)")
                    _strip_old_images(messages, keep_latest=1)
                    _compact_history(
                        messages,
                        keep_recent_turns=3,
                        protected_call_ids=protected_call_ids,
                        aggressive=True,
                    )
                    result = await llm.chat(
                        messages,
                        role=config.long_context_role,
                        reasoning="none" if emergency_wrap_up_warned else "low",
                        tools=active_tools,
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

                # Thực thi song song thật các chuỗi tool chỉ-đọc (inspect_document/inspect_image/read_file)
                # và giữ tuần tự cho các tool thay đổi trạng thái (run_shell/write_file/gui_action/x11_screen/finish)
                executed_pairs: list[tuple[dict[str, Any], Any]] = []
                idx_tc = 0
                tcs = result.tool_calls
                while idx_tc < len(tcs):
                    if tcs[idx_tc]["name"] in READ_ONLY_TOOLS:
                        end_tc = idx_tc + 1
                        while end_tc < len(tcs) and tcs[end_tc]["name"] in READ_ONLY_TOOLS:
                            end_tc += 1
                        ro_batch = tcs[idx_tc:end_tc]
                        if len(ro_batch) > 1:
                            ro_outs = await asyncio.gather(
                                *(executor.execute(tc["name"], tc["arguments"]) for tc in ro_batch)
                            )
                        else:
                            ro_outs = [await executor.execute(ro_batch[0]["name"], ro_batch[0]["arguments"])]
                        executed_pairs.extend(zip(ro_batch, ro_outs))
                        idx_tc = end_tc
                    else:
                        tc = tcs[idx_tc]
                        out = await executor.execute(tc["name"], tc["arguments"])
                        executed_pairs.append((tc, out))
                        idx_tc += 1

                for tc, out in executed_pairs:
                    tc_id = tc["id"]
                    tc_name = tc["name"]
                    tc_args = tc["arguments"]
                    step_sigs.append(f"{tc_name}:{tc_args[:160]}")
                    # Ghim bảo vệ inspect_document (quy chế/bảng biểu) và bảng Map-Reduce batch_inspect_visual;
                    # tránh ghim 30+ inspect_image lẻ làm phình prompt lên 55K token
                    if tc_name in ("inspect_document", "batch_inspect_visual"):
                        protected_call_ids.add(tc_id)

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
                        finished_ok = True
                    # Nếu vừa đọc quy chế/ảnh, gặp lỗi, rà soát finish phát hiện sai, hoặc màn hình đứng yên -> bật suy luận ở lượt kế tiếp
                    if (
                        tc_name in ("inspect_document", "inspect_image", "batch_inspect_visual")
                        or ("exit_code=0" not in out.text and tc_name in ("run_shell", "run_harness_python"))
                        or "[LỖI" in out.text
                        or "[CHƯA THỂ KẾT THÚC" in out.text
                        or "[RÀ SOÁT CHẤT LƯỢNG" in out.text
                        or "MÀN HÌNH KHÔNG HỀ THAY ĐỔI" in out.text
                    ):
                        need_deep_think_next = True

                recorder.add_agent_step(
                    result=result,
                    reasoning_effort=reasoning,
                    observations=step_observations,
                )

                # update_brief đã ghim nguyên văn vào system prompt ở lượt kế tiếp; thay tham số dài
                # trong lịch sử chat bằng marker gọn để không gửi trùng nội dung brief mỗi request.
                # (Trajectory đã ghi từ result.tool_calls nên vẫn giữ đầy đủ nội dung gốc.)
                for tc in result.tool_calls:
                    if tc.get("name") != "update_brief":
                        continue
                    tc_id = tc.get("id")
                    ok_brief = any(
                        cid == tc_id and "Đã cập nhật bộ nhớ ghim" in txt
                        for cid, txt in step_observations
                    )
                    if ok_brief:
                        for raw_tc in result.raw_message.get("tool_calls") or []:
                            if raw_tc.get("id") == tc_id:
                                fn_raw = raw_tc.get("function") or {}
                                fn_raw["arguments"] = '{"content": "[đã ghim trong system prompt]"}'

                if finished_ok:
                    stop_reason = "finished"
                    break

                # Đính kèm ảnh màn hình GUI/X11 mới nhất vào 1 tin nhắn user gọn để model nhìn thấy ở lượt sau
                if pending_images:
                    b64, mime, caption = pending_images[-1]
                    zoom_hint = "x11_screen(crop_box=...)" if is_x11 else "gui_screenshot(crop_box=...)"
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                                {
                                    "type": "text",
                                    "text": (
                                        f"{caption}. Hãy quan sát kỹ ảnh trên (dùng lưới tọa độ đỏ để xác định x, y "
                                        f"hoặc dùng `{zoom_hint}` để phóng to nếu cần đọc chữ nhỏ/soi con dấu) "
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
                "planner_used": planner_used,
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
