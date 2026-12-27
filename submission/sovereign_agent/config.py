"""Cấu hình mô hình và tham số điều khiển cho SovereignAgent.

Lưu ý quan trọng giữa Vòng 1 và Vòng 2:
- Vòng 1 (.env.team): VNPTAI_MODELS thường có thứ tự v-swift, v-flash, v-pro.
- Vòng 2 (BTC chạy):  VNPTAI_MODELS cố định thứ tự v-flash, v-swift, v-pro
  và self.model_connection.model_id sẽ là vnptai-hackathon-2026/v-flash.
Do đó, ModelRegistry luôn ánh xạ động theo hậu tố tên model, không bao giờ
dựa vào vị trí index trong VNPTAI_MODELS hay hardcode URL/API key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

ModelRole = Literal["pro", "swift", "flash"]
ReasoningLevel = Literal["none", "low", "medium", "xhigh"]

# Giới hạn ngữ cảnh chính thức (token) theo tài liệu LLM API v1.2
MODEL_CONTEXT_LIMITS: dict[str, int] = {
    "v-flash": 128_000,
    "v-swift": 64_000,
    "v-pro": 64_000,
}

# Thứ tự dự phòng khi một model chạm 429 hoặc tràn tải:
# Ưu tiên giữ chất lượng cao (pro -> swift); chỉ dùng flash khi ngữ cảnh > 64K hoặc cả pro & swift đều bị khóa!
FALLBACK_ORDER: dict[ModelRole, tuple[ModelRole, ...]] = {
    "pro": ("pro", "swift", "flash"),
    "swift": ("swift", "pro", "flash"),
    "flash": ("flash", "swift", "pro"),
}


@dataclass(frozen=True)
class ModelRegistry:
    """Ánh xạ 3 vai trò (pro, swift, flash) sang đúng tên model trên gateway."""

    pro: str
    swift: str
    flash: str
    all_models: tuple[str, ...]

    @classmethod
    def from_env(
        cls,
        *,
        env_var: str = "VNPTAI_MODELS",
        fallback_model_id: str | None = None,
    ) -> ModelRegistry:
        """Đọc danh sách model từ biến môi trường VNPTAI_MODELS."""
        raw = os.environ.get(env_var, "")
        names = [item.strip() for item in raw.split(",") if item.strip()]

        if not names and fallback_model_id:
            names = [fallback_model_id.strip()]
        if not names:
            raise ValueError(
                f"Không tìm thấy tên model nào trong biến môi trường {env_var} "
                "và không có fallback_model_id."
            )

        by_suffix: dict[str, str] = {}
        for full_name in names:
            suffix = full_name.rsplit("/", 1)[-1].lower()
            by_suffix[suffix] = full_name

        default = fallback_model_id or names[0]

        def pick(key: str) -> str:
            if key in by_suffix:
                return by_suffix[key]
            for suffix, full_name in by_suffix.items():
                if key in suffix:
                    return full_name
            return default

        return cls(
            pro=pick("v-pro"),
            swift=pick("v-swift"),
            flash=pick("v-flash"),
            all_models=tuple(dict.fromkeys(names)),
        )

    def resolve(self, role: ModelRole) -> str:
        """Lấy tên model đầy đủ theo vai trò ('pro' | 'swift' | 'flash')."""
        return getattr(self, role)

    def role_of(self, model_name: str) -> ModelRole:
        """Suy ngược vai trò từ tên model đầy đủ."""
        suffix = model_name.rsplit("/", 1)[-1].lower()
        if "v-pro" in suffix:
            return "pro"
        if "v-flash" in suffix:
            return "flash"
        return "swift"

    def context_limit(self, model_name: str) -> int:
        """Trả về giới hạn ngữ cảnh (token) của model."""
        suffix = model_name.rsplit("/", 1)[-1].lower()
        return MODEL_CONTEXT_LIMITS.get(suffix, 64_000)


@dataclass(frozen=True)
class HarnessConfig:
    """Tham số vận hành chung của SovereignAgent (ưu tiên độ chính xác tối đa)."""

    # Phiên bản agent ghi vào trajectory.json
    agent_name: str = "sovereign-agent"
    agent_version: str = "0.3.0"

    # Thời gian (mọi task trong kit đều có timeout_sec = 600s)
    task_timeout_sec: float = 600.0
    wrap_up_before_sec: float = 120.0       # Còn 120s sẽ nhắc agent chốt kết quả sớm
    emergency_wrap_up_sec: float = 60.0     # Còn 60s sẽ khóa tool đọc mới, đủ thời gian viết script + chạy + finish
    verify_min_remaining_sec: float = 75.0  # Chỉ chạy 1 vòng tự rà soát ngữ nghĩa khi còn > 75s
    hard_stop_buffer_sec: float = 8.0       # Chỉ dừng gọi LLM mới khi còn <= 8s (để kịp ghi file cuối)
    request_timeout_sec: float = 65.0       # Timeout mặc định mỗi request LLM
    request_timeout_plain_sec: float = 45.0 # Timeout gọn cho bước không suy luận
    request_timeout_reasoning_sec: float = 65.0  # Đủ cho v-pro(low) 56-60s không bị ngắt oan thành 115s
    pacer_spill_wait_threshold_sec: float = 10.0 # Nếu v-pro phải chờ > 10s (khi bật spillover), tự tràn sang v-swift/v-flash
    shell_timeout_sec: int = 90             # Timeout mặc định mỗi lệnh shell

    # Giới hạn số bước vòng lặp ReAct (đủ rộng để không cắt non khi vẫn còn thời gian)
    max_steps_cli: int = 75
    max_steps_gui: int = 75

    # Chiến lược model mặc định (ưu tiên chính xác với v-pro)
    primary_role: ModelRole = "pro"
    vision_role: ModelRole = "pro"          # Đọc ảnh chính bằng v-pro; có thể đối chiếu chéo v-swift
    vision_crosscheck_role: ModelRole = "swift"
    long_context_role: ModelRole = "flash"  # Tự chuyển sang v-flash (128K) khi ngữ cảnh > 48K

    # Mức suy luận cho v-pro theo từng giai đoạn (CLI giữ 'low' gọn để tránh sai quy chế/tính toán)
    reasoning_planning: ReasoningLevel = "low"      # Bước đầu đọc đề/quy chế & lập kế hoạch
    reasoning_execution: ReasoningLevel = "low"     # Giữ suy luận gọn (low) cho CLI để tránh viết sai script/quy chế
    reasoning_verify: ReasoningLevel = "low"        # Bước phân tích tài liệu/sửa lỗi/kiểm chứng cuối

    # Planner nhẹ có điều kiện (chỉ bật cho task CLI phức tạp; không tốn thêm bước cho task đơn giản/GUI)
    planner_enabled: bool = False           # Tạm tắt: b0007 chưa cải thiện điểm và cộng ~10s/task
    planner_min_chars: int = 2200          # Đề dài -> cộng điểm phức tạp
    planner_long_chars: int = 3200         # Đề rất dài -> cộng thêm điểm
    planner_min_score: int = 3             # Bật khi đủ 3 tiêu chí (độ dài + nhiều file/đối chiếu/rà soát/nhiều đầu ra)
    planner_min_remaining_sec: float = 480.0  # Chỉ lập kế hoạch khi còn đủ thời gian (tránh đẩy task sát deadline)
    planner_reasoning: ReasoningLevel = "none"  # Lập kế hoạch cấu trúc nhanh, không tốn reasoning token
    planner_max_tokens: int = 900
    planner_max_plan_chars: int = 1400
    planner_snapshot_chars: int = 2400

    # Tham số sinh mặc định
    max_tokens_reasoning_low: int = 6144    # Đủ rộng cho suy luận gọn + script Python dài (tránh cắt cụt write_file)
    max_tokens_reasoning: int = 8192        # API doc: >= 8192 khi bật suy luận medium/xhigh
    max_tokens_reasoning_retry: int = 16384 # Nâng lên nếu finish_reason='length' & content/tool_call bị cắt cụt
    max_tokens_plain: int = 6144
    temperature_reasoning: float = 1.0      # API doc khuyến nghị 1.0 khi bật suy luận
    temperature_plain: float = 0.2          # Thấp để tăng độ chính xác trích xuất/JSON/code

    # Quản lý ngữ cảnh & kích thước trajectory (tránh xóa nhầm quy chế/tài liệu khi ngữ cảnh còn nhỏ!)
    max_tool_output_chars: int = 10_000     # Cắt gọn stdout/stderr quá dài của tool
    max_trajectory_obs_chars: int = 4_000   # Cắt gọn observation lưu trong trajectory.json
    keep_recent_turns: int = 5              # Giữ nguyên văn 5 lượt gần nhất khi cần nén (tiết kiệm token)
    compact_trigger_chars: int = 50_000     # Bắt đầu nén lịch sử cũ khi ngữ cảnh > ~13K-15K token
    long_context_char_threshold: int = 150_000  # ~40K-45K token -> nén mạnh hoặc chuyển v-flash (128K)

    # Retry khi gặp lỗi 429 / 5xx / timeout
    max_api_retries: int = 4
    rate_limit_max_wait_sec: float = 38.0

    # Circuit breaker theo model: nếu một model (vd v-pro) bị 429/timeout liên tiếp,
    # tạm khóa model đó và đi thẳng model dự phòng để không mất ~20s/bước do thử lại vô ích.
    role_circuit_429_threshold: int = 3          # số lần 429 liên tiếp (trong cửa sổ) để mở circuit
    role_circuit_error_threshold: int = 2        # số lần timeout/5xx liên tiếp để mở circuit
    role_circuit_fail_window_sec: float = 120.0  # cửa sổ đếm lỗi liên tiếp
    role_circuit_block_sec: float = 180.0        # khóa lần đầu 3 phút
    role_circuit_max_block_sec: float = 900.0    # khóa tối đa 15 phút (tái phạm tăng gấp đôi)
