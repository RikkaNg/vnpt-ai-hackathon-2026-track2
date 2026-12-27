"""Bộ công cụ đa năng cho SovereignAgent (chạy offline hoàn toàn cho Vòng 1 & Vòng 2).

Thiết kế cốt lõi:
- Container task (`track2-env-base`) không có openpyxl, pymupdf, pillow, python-docx và
  ở Vòng 2 không có mạng ngoài. Vì vậy, mọi thao tác phân tích PDF/Excel/DOCX/Ảnh đều
  tải file qua `environment.download_file` về `/tmp` của harness, xử lý bằng thư viện
  đóng sẵn trong harness, rồi đưa kết quả lại qua `environment.upload_file` nếu cần.
- Với task GUI (`gui.local:8000`): tuyệt đối tuân thủ thể lệ chỉ tương tác qua màn hình
  (`GET /v1/screenshot` và `POST /v1/action`), kèm vẽ lưới tọa độ 1280x720 + zoom vùng.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance

from .config import HarnessConfig
from .llm import LLMClient
from .trajectory import TrajectoryRecorder

logger = logging.getLogger(__name__)

# Đường dẫn chỉ đọc trong container task — tuyệt đối không được ghi đè để tránh rớt gate
PROTECTED_PREFIXES = (
    "/app/files/",
    "/app/du_lieu_cu/",
    "/app/logs/",
    "/tests/",
)

# Tên tệp quy chế / chính sách luôn cần đọc đủ 100% (không bỏ sót điều khoản ngoại lệ ở trang cuối)
POLICY_NAME_HINTS = (
    "quy_che",
    "chinh_sach",
    "phu_luc",
    "dieu_chinh",
    "huong_dan",
    "quy_dinh",
)

TRAP_KEYWORDS = (
    "ngoại lệ",
    "ngoai le",
    "phụ lục",
    "phu luc",
    "ưu tiên",
    "uu tien",
    "lưu ý",
    "luu y",
    "điều chỉnh",
    "dieu chinh",
)

# Nhóm tool chỉ đọc an toàn để agent.py thực thi song song bằng asyncio.gather()
READ_ONLY_TOOLS = frozenset({"read_file", "inspect_document", "inspect_image"})

EXCEL_ERRORS = ("#REF!", "#NAME?", "#VALUE!", "#N/A", "#DIV/0!", "#NUM!", "#NULL!", "Err:")


def truncate_output(text: str, limit: int) -> str:
    """Cắt gọn văn bản dài nhưng giữ cả phần đầu và phần cuối (tránh mất traceback)."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.65)
    tail = max(0, limit - head - 80)
    omitted = len(text) - head - tail
    return (
        text[:head]
        + f"\n\n... [ĐÃ RÚT GỌN {omitted} KÝ TỰ Ở GIỮA] ...\n\n"
        + (text[-tail:] if tail > 0 else "")
    )


def _encode_image_b64(img: Image.Image, *, max_side: int = 1600, fmt: str = "PNG") -> tuple[str, str]:
    """Thu nhỏ hợp lý nếu ảnh quá lớn và mã hóa base64 kèm mime type.

    QUAN TRỌNG (fix lỗi Pillow 13.0.0): luôn gọi img.copy() để chuyển mọi ImageFile
    thành plain Image.Image trong RAM, tránh Pillow gọi os.path.abspath(self.filename)
    gây FileNotFoundError trong môi trường đa tác vụ!
    """
    img = img.copy()
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    if fmt.upper() == "JPEG":
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(buf, format="JPEG", quality=88, optimize=True)
        mime = "image/jpeg"
    else:
        img.save(buf, format="PNG", optimize=True)
        mime = "image/png"
    return base64.b64encode(buf.getvalue()).decode("ascii"), mime


def _draw_coordinate_grid(
    img: Image.Image,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    step: int = 100,
) -> Image.Image:
    """Vẽ lưới tọa độ nhẹ (theo hệ tọa độ gốc 1280x720) để model click chính xác."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size

    # Tính dải tọa độ gốc hiển thị trong ảnh
    orig_w = int(round(w / scale_x))
    orig_h = int(round(h / scale_y))
    start_x = ((origin_x + step - 1) // step) * step
    start_y = ((origin_y + step - 1) // step) * step

    line_color = (220, 38, 38, 95)
    bg_label = (15, 23, 42, 185)
    txt_color = (255, 255, 255, 240)

    for gx in range(start_x, origin_x + orig_w, step):
        px = int(round((gx - origin_x) * scale_x))
        if 0 <= px < w:
            draw.line([(px, 0), (px, h)], fill=line_color, width=1)
            label = str(gx)
            draw.rectangle([px + 1, 1, px + 30, 14], fill=bg_label)
            draw.text((px + 3, 2), label, fill=txt_color)

    for gy in range(start_y, origin_y + orig_h, step):
        py = int(round((gy - origin_y) * scale_y))
        if 0 <= py < h:
            draw.line([(0, py), (w, py)], fill=line_color, width=1)
            label = str(gy)
            draw.rectangle([1, py + 1, 30, py + 14], fill=bg_label)
            draw.text((3, py + 2), label, fill=txt_color)

    return Image.alpha_composite(base, overlay).convert("RGB")


@dataclass
class ToolOutput:
    """Kết quả thực thi 1 tool call."""

    text: str
    image_b64: str | None = None
    image_mime: str = "image/png"
    image_caption: str | None = None
    finished: bool = False


class ToolExecutor:
    """Quản lý định nghĩa và thực thi toàn bộ công cụ cho SovereignAgent."""

    def __init__(
        self,
        *,
        environment: Any,
        llm: LLMClient,
        trajectory: TrajectoryRecorder,
        config: HarnessConfig,
        is_gui_task: bool,
        is_x11_task: bool = False,
        instruction: str = "",
        source_manifest: dict[str, str] | None = None,
        work_tmp_dir: Path,
        deadline: float,
    ) -> None:
        self.env = environment
        self.llm = llm
        self.trajectory = trajectory
        self.config = config
        self.is_gui_task = is_gui_task
        self.is_x11_task = is_x11_task
        self.instruction = instruction
        self.source_manifest = source_manifest or {}
        self.tmp_dir = work_tmp_dir
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.deadline = deadline
        self._dl_counter = 0
        self._last_gui_png_hash: str | None = None
        self._last_x11_png_hash: str | None = None
        self._semantic_reviewed: bool = False
        self.brief_text: str = ""
        # Cache kết quả OCR/vision trong phạm vi 1 task để tránh gọi lại model tốn token.
        # Đồng thời lưu bản .md vào /tmp/_ocr_cache/ trong container để đọc lại bằng read_file/grep.
        self._ocr_cache: dict[str, str] = {}
        self._ocr_md_path: dict[str, str] = {}
        self._uploaded_ocr_md: set[str] = set()
        self._pdf_page_render_cache: dict[tuple[str, int, int], bytes] = {}

    def definitions(self) -> list[dict[str, Any]]:
        """Trả về danh sách OpenAI tool schemas phù hợp với loại task (CLI hoặc GUI)."""
        # Với task GUI: chỉ cấp đúng 4 công cụ màn hình + ghi/kiểm tra output để vừa nhanh vừa tuân thủ tuyệt đối thể lệ
        if self.is_gui_task:
            return [
                {
                    "type": "function",
                    "function": {
                        "name": "gui_screenshot",
                        "description": (
                            "Chụp màn hình desktop 1280x720 có lưới tọa độ đỏ. "
                            "Dùng crop_box=[x1,y1,x2,y2] (pixel gốc) để zoom 2x đọc chữ nhỏ/PDF/con dấu."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "grid": {"type": "boolean", "description": "Vẽ lưới tọa độ (mặc định true)."},
                                "crop_box": {
                                    "type": "array",
                                    "items": {"type": "integer"},
                                    "description": "Phóng to 2x vùng [x1, y1, x2, y2] theo pixel gốc (0..1280, 0..720).",
                                },
                                "wait_before_sec": {
                                    "type": "number",
                                    "description": "Chờ vài giây trước khi chụp.",
                                },
                            },
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "gui_action",
                        "description": (
                            "Gửi chuỗi thao tác nối tiếp (`actions`, 1-8 phần tử) tới GUI rồi tự chụp lại ảnh có lưới tọa độ. "
                            "LUÔN gộp thao tác liên hoàn vào 1 lần gọi. Loại: "
                            "click/double_click {x,y}; type {text}; key {keys:['Page_Down']|['Control_L','a']}; "
                            "scroll {x,y,dy}; drag {x1,y1,x2,y2}; wait {ms}."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "actions": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                    "description": "Mảng 1-8 thao tác nối tiếp.",
                                },
                                "wait_after_sec": {
                                    "type": "number",
                                    "description": "Giây chờ trước khi chụp lại (mặc định 0.6).",
                                },
                            },
                            "required": ["actions"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "description": "Ghi file kết quả báo cáo (vd /app/output/answer.json) bằng UTF-8 chuẩn.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Đường dẫn trong /app/output/..."},
                                "content": {"type": "string", "description": "Toàn bộ nội dung file."},
                            },
                            "required": ["path", "content"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "update_brief",
                        "description": (
                            "Ghim bản ghi nhớ gọn (quy chế, ngoại lệ, MA_LY_DO, tiến độ) vào system prompt, không bị nén mất."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string", "description": "Nội dung ghi nhớ ngắn gọn (<= 3000 ký tự)."},
                            },
                            "required": ["content"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "finish",
                        "description": "Xác minh các file trong output_paths rồi hoàn thành nhiệm vụ.",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "summary": {"type": "string", "description": "Tóm tắt ngắn gọn kết quả đã làm."},
                                "output_paths": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Danh sách file đầu ra trong /app/output/ cần kiểm tra.",
                                },
                            },
                            "required": ["summary"],
                        },
                    },
                },
            ]

        tools: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "run_shell",
                    "description": (
                        "Chạy lệnh bash trong container task (python3 stdlib, curl, jq, pdftotext, pdftoppm, libreoffice, awk, sed). "
                        "KHÔNG sửa/xóa file trong /app/files/, /app/du_lieu_cu/, /app/logs/."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": "Lệnh bash cần chạy."},
                            "timeout_sec": {
                                "type": "integer",
                                "description": "Thời gian tối đa (giây), mặc định 90.",
                            },
                        },
                        "required": ["command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Đọc nội dung file văn bản trong container task kèm số dòng.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn tuyệt đối trong container."},
                            "start_line": {"type": "integer", "description": "Dòng bắt đầu (từ 1)."},
                            "end_line": {"type": "integer", "description": "Dòng kết thúc (mặc định 250)."},
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": (
                        "Ghi sạch file văn bản (JSON, CSV, Python script, TXT...) vào container task "
                        "không bị lỗi escape dấu nháy hay tiếng Việt UTF-8. Không ghi đè file trong /app/files/."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn tuyệt đối cần ghi (vd /app/output/answer.json hoặc /tmp/script.py)."},
                            "content": {"type": "string", "description": "Toàn bộ nội dung file."},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_document",
                    "description": (
                        "Đọc .pdf (text + tự OCR trang scan, cache kết quả), .xlsx (mọi sheet, công thức + giá trị), .docx. "
                        "`query='từ1|từ2'` lọc nhanh 0-token cho tài liệu dài. Quy chế/chính sách: đọc hết, không dùng query."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn file trong container task."},
                            "pages": {
                                "type": "string",
                                "description": "PDF: trang cần đọc, vd '1-5' hoặc '1,3,4' (mặc định 15 trang đầu).",
                            },
                            "query": {
                                "type": "string",
                                "description": "Lọc nhanh 0-token theo từ khóa cách nhau '|' (vd 'An Phát|tổng cộng').",
                            },
                            "ocr_scanned": {
                                "type": "boolean",
                                "description": "Tự OCR trang scan bằng Vision (mặc định true).",
                            },
                        },
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "inspect_image",
                    "description": (
                        "Vision đọc ảnh (.png/.jpg) hoặc trang PDF (`page`, mặc định 1): hóa đơn, phiếu thu, con dấu, chữ ký. "
                        "crop_box=[x1,y1,x2,y2] (0..1000) để phóng to vùng nhỏ. "
                        "crosscheck=true (2 model) CHỈ cho chữ viết tay/mờ/số tiền quan trọng; fast=true để lọc nhanh hàng loạt. "
                        "Kết quả tự cache tại /tmp/_ocr_cache/*.md."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn ảnh hoặc PDF trong container."},
                            "question": {"type": "string", "description": "Câu hỏi/cần đọc gì từ ảnh."},
                            "page": {
                                "type": "integer",
                                "description": "Số trang PDF (1-indexed, mặc định 1).",
                            },
                            "crop_box": {
                                "type": "array",
                                "items": {"type": "number"},
                                "description": "Cắt vùng [x1,y1,x2,y2] theo tỉ lệ 0..1000.",
                            },
                            "crosscheck": {
                                "type": "boolean",
                                "description": "Đối chiếu chéo 2 model; chỉ bật cho chữ viết tay/mờ/số tiền quan trọng.",
                            },
                            "fast": {
                                "type": "boolean",
                                "description": "OCR/lọc nhanh hàng loạt bằng v-swift (triage).",
                            },
                            "enhance": {
                                "type": "boolean",
                                "description": "Tăng nét/tương phản (tự bật khi crop).",
                            },
                        },
                        "required": ["path", "question"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_harness_python",
                    "description": (
                        "Chạy Python 3.12 trên harness (openpyxl, pymupdf, python-docx, PIL, bs4, lxml) với file tải về ở `in/...`, "
                        "ghi kết quả vào `out/...` rồi upload theo upload_map. Hợp cho Excel/DOCX/PDF/XML."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "script": {
                                "type": "string",
                                "description": (
                                    "Code Python; file tải về nằm ở `in/app/...` (vd `in/app/files/data.xlsx`), "
                                    "ghi kết quả vào `out/...`."
                                ),
                            },
                            "download_paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Đường dẫn tuyệt đối trong container cần tải về `in/...`.",
                            },
                            "upload_map": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "{'out/file': '/app/output/file'} để upload kết quả.",
                            },
                            "recalc_excel": {
                                "type": "boolean",
                                "description": "Tính lại/kiểm tra công thức .xlsx bằng LibreOffice.",
                            },
                        },
                        "required": ["script"],
                    },
                },
            },
        ]

        if self.is_x11_task:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": "x11_screen",
                        "description": (
                            "Chạy chuỗi thao tác xdotool (`actions`) trên Desktop X11 rồi tự chụp màn hình có lưới tọa độ; "
                            "crop_box=[x1,y1,x2,y2] để zoom 2x. Action: click/double_click {x,y}; key {key:'Page_Down'|'ctrl+a'}; "
                            "type {text}; scroll {x,y,dy}; wait {ms}."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "actions": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                    "description": "Chuỗi 1-8 thao tác xdotool trước khi chụp (tùy chọn).",
                                },
                                "crop_box": {
                                    "type": "array",
                                    "items": {"type": "integer"},
                                    "description": "Zoom 2x vùng [x1,y1,x2,y2] theo pixel gốc X11.",
                                },
                                "grid": {
                                    "type": "boolean",
                                    "description": "Vẽ lưới tọa độ đỏ (mặc định true).",
                                },
                                "wait_after_sec": {
                                    "type": "number",
                                    "description": "Giây chờ trước khi chụp (mặc định 0.5).",
                                },
                            },
                        },
                    },
                }
            )

        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "update_brief",
                    "description": (
                        "Ghim tóm tắt quy chế, ngoại lệ, MA_LY_DO, danh sách mục đã làm/còn lại vào system prompt (không bị nén mất)."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string", "description": "Nội dung bản ghi nhớ gọn (<= 3000 ký tự)."},
                        },
                        "required": ["content"],
                    },
                },
            }
        )

        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "finish",
                    "description": (
                        "Báo hoàn thành; hệ thống tự kiểm tra file trong output_paths (tồn tại, JSON/CSV/XLSX hợp lệ, không lỗi công thức) rồi mới chấp nhận."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string", "description": "Tóm tắt ngắn gọn kết quả đã làm."},
                            "output_paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Đường dẫn file đầu ra trong /app/output/ cần kiểm tra.",
                            },
                        },
                        "required": ["summary"],
                    },
                },
            }
        )
        return tools

    async def execute(self, name: str, raw_args: str) -> ToolOutput:
        """Phân phối thực thi tool và bắt mọi lỗi gọn gàng để không làm sập agent."""
        try:
            args = json.loads(raw_args) if raw_args else {}
            if not isinstance(args, dict):
                return ToolOutput(text=f"[LỖI THAM SỐ] arguments phải là JSON object, nhận được: {type(args).__name__}")
        except json.JSONDecodeError as exc:
            return ToolOutput(text=f"[LỖI JSON ARGUMENTS] Không parse được JSON cho tool {name}: {exc}\nRaw: {raw_args[:500]}")

        try:
            if name == "run_shell":
                return await self._tool_run_shell(args)
            if name == "read_file":
                return await self._tool_read_file(args)
            if name == "write_file":
                return await self._tool_write_file(args)
            if name == "inspect_document":
                return await self._tool_inspect_document(args)
            if name == "inspect_image":
                return await self._tool_inspect_image(args)
            if name == "run_harness_python":
                return await self._tool_run_harness_python(args)
            if name == "gui_screenshot" and self.is_gui_task:
                return await self._tool_gui_screenshot(args)
            if name == "gui_action" and self.is_gui_task:
                return await self._tool_gui_action(args)
            if name == "x11_screen" and self.is_x11_task:
                return await self._tool_x11_screen(args)
            if name == "update_brief":
                content = str(args.get("content", "")).strip()
                if not content:
                    return ToolOutput(text="[LỖI] Thiếu content cho update_brief.")
                self.brief_text = truncate_output(content, 3500)
                return ToolOutput(text=f"Đã cập nhật bộ nhớ ghim (brief: {len(self.brief_text)} ký tự).")
            if name == "finish":
                return await self._tool_finish(args)
            return ToolOutput(text=f"[LỖI] Tool không tồn tại hoặc không được bật: {name}")
        except Exception as exc:
            logger.exception("[Tool:%s] Exception", name)
            return ToolOutput(text=f"[LỖI THỰC THI {name}] {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _local_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    async def _save_ocr_cache(
        self, cache_key: str, text: str, md_name: str, header: str
    ) -> str:
        """Lưu kết quả OCR vào cache RAM + file .md trong container (tối ưu token lần sau).

        Trả về đường dẫn .md nếu ghi thành công, hoặc "" nếu không ghi được (RAM cache vẫn dùng).
        """
        self._ocr_cache[cache_key] = text
        md_path = f"/tmp/_ocr_cache/{md_name}"
        if md_path not in self._uploaded_ocr_md:
            try:
                local_md = self.tmp_dir / f"ocr_{md_name}"
                local_md.write_text(f"<!-- {header} -->\n\n{text}\n", encoding="utf-8")
                await self._exec("mkdir -p /tmp/_ocr_cache", timeout_sec=10)
                await self.env.upload_file(local_md, md_path)
                self._uploaded_ocr_md.add(md_path)
            except Exception as exc:
                logger.warning("[OCR cache] Không ghi được %s: %s", md_path, exc)
                return ""
        self._ocr_md_path[cache_key] = md_path
        return md_path

    async def _download_to_tmp(self, container_path: str) -> Path:
        # Tự chuẩn hóa đường dẫn tương đối (vd 'files/a.png' -> '/app/files/a.png')
        cpath = container_path.strip()
        if not cpath.startswith("/"):
            cpath = "/app/" + cpath.lstrip("./")
        self._dl_counter += 1
        safe_name = Path(cpath).name or f"file_{self._dl_counter}"
        local_dir = self.tmp_dir / f"dl_{self._dl_counter}"
        local_dir.mkdir(parents=True, exist_ok=True)
        local_path = local_dir / safe_name
        await self.env.download_file(cpath, local_path)
        return local_path

    async def _exec(self, command: str, timeout_sec: int | None = None) -> tuple[int, str, str]:
        t = int(timeout_sec or self.config.shell_timeout_sec)
        rem = self.deadline - time.monotonic()
        if rem > 10:
            t = max(5, min(t, int(rem - 5)))
        res = await self.env.exec(command, timeout_sec=t)
        return int(res.return_code), str(res.stdout or ""), str(res.stderr or "")

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------

    async def _tool_run_shell(self, args: dict[str, Any]) -> ToolOutput:
        cmd = str(args.get("command", "")).strip()
        if not cmd:
            return ToolOutput(text="[LỖI] Thiếu tham số command.")
        timeout = int(args.get("timeout_sec", self.config.shell_timeout_sec))
        rc, out, err = await self._exec(cmd, timeout_sec=timeout)
        parts = [f"exit_code={rc}"]
        if out.strip():
            parts.append("STDOUT:\n" + out)
        if err.strip():
            parts.append("STDERR:\n" + err)
        if not out.strip() and not err.strip():
            parts.append("(không có output)")
        return ToolOutput(text=truncate_output("\n".join(parts), self.config.max_tool_output_chars))

    async def _tool_read_file(self, args: dict[str, Any]) -> ToolOutput:
        path = str(args.get("path", "")).strip()
        if not path:
            return ToolOutput(text="[LỖI] Thiếu tham số path.")
        start_line = max(1, int(args.get("start_line", 1)))
        end_line = max(start_line, int(args.get("end_line", start_line + 249)))
        local = await self._download_to_tmp(path)
        raw = local.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        chunk = lines[start_line - 1 : end_line]
        numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(chunk, start=start_line))
        header = f"File: {path} (tổng {total} dòng, hiển thị {start_line}..{min(end_line, total)})\n"
        return ToolOutput(text=truncate_output(header + numbered, self.config.max_tool_output_chars))

    async def _tool_write_file(self, args: dict[str, Any]) -> ToolOutput:
        path = str(args.get("path", "")).strip()
        content = args.get("content")
        if not path or content is None:
            return ToolOutput(text="[LỖI] Cần cả path và content.")
        if any(path.startswith(pref) for pref in PROTECTED_PREFIXES):
            return ToolOutput(
                text=f"[BỊ CHẶN AN TOÀN] Không được ghi đè file nguồn trong {path}! "
                "Hãy ghi vào /app/output/ hoặc /tmp/ để không bị rớt gate."
            )
        parent = str(Path(path).parent)
        await self._exec(f"mkdir -p {shlex.quote(parent)}")
        self._dl_counter += 1
        local = self.tmp_dir / f"write_{self._dl_counter}.tmp"
        local.write_text(str(content), encoding="utf-8")
        await self.env.upload_file(local, path)
        return ToolOutput(text=f"Đã ghi thành công {path} ({len(str(content).encode('utf-8'))} bytes).")

    async def _tool_inspect_document(self, args: dict[str, Any]) -> ToolOutput:
        path = str(args.get("path", "")).strip()
        if not path:
            return ToolOutput(text="[LỖI] Thiếu tham số path.")
        query = str(args.get("query") or "").strip() or None
        local = await self._download_to_tmp(path)
        ext = local.suffix.lower()

        if ext == ".pdf":
            return await self._inspect_pdf(
                local,
                orig_path=path,
                pages_spec=args.get("pages"),
                query=query,
                ocr_scanned=bool(args.get("ocr_scanned", True)),
            )
        if ext in (".xlsx", ".xlsm"):
            return self._inspect_xlsx(local, orig_path=path, query=query)
        if ext == ".docx":
            return self._inspect_docx(local, orig_path=path, query=query)
        # Fallback: đọc như file text
        raw = local.read_bytes()
        text = raw.decode("utf-8-sig", errors="replace")
        if query:
            terms = [t.strip().lower() for t in query.split("|") if t.strip()]
            lines = text.splitlines()
            matched = [f"{i+1}: {ln}" for i, ln in enumerate(lines) if any(tm in ln.lower() for tm in terms)]
            return ToolOutput(
                text=truncate_output(
                    f"File {path} (lọc query={query!r}, khớp {len(matched)}/{len(lines)} dòng):\n"
                    + ("\n".join(matched[:200]) or "(không có dòng khớp)"),
                    self.config.max_tool_output_chars,
                )
            )
        return ToolOutput(text=truncate_output(f"File {path}:\n{text}", self.config.max_tool_output_chars))

    async def _inspect_pdf(
        self,
        local: Path,
        *,
        orig_path: str,
        pages_spec: str | None,
        query: str | None = None,
        ocr_scanned: bool,
    ) -> ToolOutput:
        import pymupdf as fitz

        doc = fitz.open(local)
        total_pages = len(doc)
        file_hash = self._local_sha256(local)
        is_policy = any(h in local.name.lower() for h in POLICY_NAME_HINTS)

        # Chế độ tìm nhanh 0-token (Selective Early-Stop) cho PDF tra cứu dài
        if query and not pages_spec and (not is_policy or total_pages > 6):
            terms = [t.strip().lower() for t in query.split("|") if t.strip()]
            matched_pages: list[tuple[int, str, int]] = []
            trap_pages: list[int] = []
            scanned_nos: list[int] = []
            cached_scanned: list[int] = []
            last_page_imgs = len(doc[total_pages - 1].get_images()) if total_pages > 0 else 0

            for pno in range(1, total_pages + 1):
                page = doc[pno - 1]
                txt = (page.get_text("text") or "").strip()
                n_imgs = len(page.get_images())
                if len(txt) < 40:
                    # Trang scan: nếu đã OCR trước đó thì tìm trực tiếp trên cache, 0 token!
                    cached = self._ocr_cache.get(f"pdf:{file_hash}:p{pno}:dpi140:fast")
                    if cached is not None:
                        cached_scanned.append(pno)
                        low_c = cached.lower()
                        if any(tk in low_c for tk in TRAP_KEYWORDS):
                            trap_pages.append(pno)
                        if any(tm in low_c for tm in terms):
                            matched_pages.append((pno, cached, 0))
                    else:
                        scanned_nos.append(pno)
                    continue
                low = txt.lower()
                if any(tk in low for tk in TRAP_KEYWORDS):
                    trap_pages.append(pno)
                if any(tm in low for tm in terms):
                    matched_pages.append((pno, txt, n_imgs))

            doc.close()
            out_q = [
                f"PDF (TÌM NHANH 0-TOKEN): {orig_path} | Tổng {total_pages} trang | query={query!r} | Khớp {len(matched_pages)} trang: {[p for p, _, _ in matched_pages]}"
            ]
            if trap_pages:
                out_q.append(f"[LƯU Ý QUY TẮC/NGOẠI LỆ] Các trang có từ khóa ngoại lệ/phụ lục/ưu tiên: {trap_pages}")
            if cached_scanned:
                out_q.append(f"[CACHE OCR] Đã dùng kết quả OCR lưu sẵn cho trang scan: {cached_scanned}")
            if scanned_nos:
                out_q.append(f"[TRANG ẢNH/SCAN] Các trang chưa có cache OCR: {scanned_nos} (dùng pages=... hoặc inspect_image để đọc nếu cần)")
            if last_page_imgs:
                out_q.append(f"[TRANG CUỐI {total_pages}] Có {last_page_imgs} ảnh nhúng (kiểm tra con dấu/chữ ký bằng inspect_image(path, page={total_pages}) nếu đề yêu cầu).")

            if not matched_pages:
                out_q.append("(Không có trang text/cache nào khớp query; hãy gọi lại inspect_document không kèm query hoặc đổi từ khóa.)")
            else:
                per_p_budget = max(900, (self.config.max_tool_output_chars - 800) // min(len(matched_pages), 8))
                for pno, txt, n_imgs in matched_pages[:8]:
                    note = f" [có {n_imgs} ảnh nhúng]" if n_imgs else ""
                    if pno in cached_scanned:
                        note += " [CACHE OCR]"
                    out_q.append(f"\n--- TRANG {pno}/{total_pages}{note} ---\n{truncate_output(txt, per_p_budget)}")
                if len(matched_pages) > 8:
                    out_q.append(f"\n... (còn {len(matched_pages) - 8} trang khớp nữa: {[p for p, _, _ in matched_pages[8:]]})")
            return ToolOutput(text=truncate_output("\n".join(out_q), self.config.max_tool_output_chars))

        selected: list[int] = []
        if pages_spec:
            for part in str(pages_spec).split(","):
                part = part.strip()
                if "-" in part:
                    a, b = part.split("-", 1)
                    selected.extend(range(max(1, int(a)), min(total_pages, int(b)) + 1))
                elif part.isdigit():
                    p = int(part)
                    if 1 <= p <= total_pages:
                        selected.append(p)
            selected = sorted(set(selected))
        else:
            selected = list(range(1, min(total_pages, 15) + 1))

        out_parts = [f"PDF: {orig_path} (tổng {total_pages} trang, đang đọc trang: {selected})"]
        last_page_imgs = len(doc[total_pages - 1].get_images()) if total_pages > 0 else 0
        scanned_pages: list[tuple[int, str, Image.Image]] = []
        page_entries: dict[int, str] = {}

        # Giới hạn tự OCR tối đa 2 trang scan/lần khi không chỉ định pages (tránh đốt 90+ lượt OCR ở task có 25 file PDF scan;
        # agent vẫn có thể gọi pages='3-6' cho file cần đọc sâu hơn)
        max_auto_ocr = len(selected) if pages_spec else 2

        scanned_seen = 0
        for pno in selected:
            page = doc[pno - 1]
            text = (page.get_text("text") or "").strip()
            images_on_page = page.get_images()
            if len(text) >= 40:
                note = f" [có {len(images_on_page)} ảnh nhúng - dùng inspect_image(path, page={pno}) nếu cần soi con dấu/chữ ký]" if images_on_page else ""
                page_entries[pno] = f"\n--- TRANG {pno}/{total_pages}{note} ---\n{text}"
            else:
                scanned_seen += 1
                cache_key = f"pdf:{file_hash}:p{pno}:dpi140:fast"
                cached = self._ocr_cache.get(cache_key)
                if cached is not None:
                    md_path = self._ocr_md_path.get(cache_key, "")
                    md_note = f" -> {md_path}" if md_path else ""
                    page_entries[pno] = (
                        f"\n--- TRANG {pno}/{total_pages} [LẤY TỪ CACHE OCR{md_note}] ---\n{cached}"
                    )
                    continue

                pix = page.get_pixmap(dpi=140)
                png_bytes = pix.tobytes("png")
                render_local = self.tmp_dir / f"{local.stem}_p{pno}.png"
                render_local.write_bytes(png_bytes)
                render_remote = f"/tmp/_pdf_render/{local.stem}_p{pno}.png"
                await self._exec("mkdir -p /tmp/_pdf_render")
                await self.env.upload_file(render_local, render_remote)

                if ocr_scanned and scanned_seen <= max_auto_ocr:
                    img = Image.open(io.BytesIO(png_bytes)).copy()
                    scanned_pages.append((pno, render_remote, img))
                else:
                    page_entries[pno] = (
                        f"\n--- TRANG {pno}/{total_pages} [TRANG ẢNH/SCAN -> đã lưu ảnh tại {render_remote}; "
                        f"gọi inspect_document(path, pages='{pno}') hoặc inspect_image('{render_remote}', ...) để đọc] ---"
                    )
        doc.close()

        # OCR song song các trang scan bằng v-swift (nhanh gấp 5x) để không bị budget_exceeded
        if scanned_pages:
            async def _ocr_one(pno: int, rpath: str, img: Image.Image) -> tuple[int, str]:
                ocr_text = await self._vision_query(
                    img,
                    question=(
                        "Đọc TOÀN BỘ nội dung văn bản, bảng biểu, số liệu, ngày tháng, "
                        "và ghi rõ có con dấu đỏ hay chữ ký hay không trên trang tài liệu này. "
                        "Giữ nguyên văn chính xác, không bỏ sót số hoặc ký tự."
                    ),
                    crosscheck=False,
                    fast=True,
                )
                return pno, ocr_text

            # Chạy từng batch 3 trang song song để giữ nhịp Pacer mượt mà
            for idx in range(0, len(scanned_pages), 3):
                batch = scanned_pages[idx : idx + 3]
                results = await asyncio.gather(*[_ocr_one(p, rp, im) for p, rp, im in batch])
                for pno, ocr_text in results:
                    cache_key = f"pdf:{file_hash}:p{pno}:dpi140:fast"
                    md_name = f"pdf_{file_hash[:12]}_p{pno}.md"
                    md_path = await self._save_ocr_cache(
                        cache_key,
                        ocr_text,
                        md_name,
                        f"source={orig_path} page={pno} dpi=140 mode=ocr_fast",
                    )
                    render_remote = f"/tmp/_pdf_render/{local.stem}_p{pno}.png"
                    md_note = f" | md {md_path}" if md_path else ""
                    page_entries[pno] = (
                        f"\n--- TRANG {pno}/{total_pages} [TRANG ẢNH/SCAN -> ảnh {render_remote}{md_note}] ---\n{ocr_text}"
                    )

        for pno in selected:
            if pno in page_entries:
                out_parts.append(page_entries[pno])
        if last_page_imgs and total_pages not in selected:
            out_parts.append(
                f"\n[LƯU Ý TRANG CUỐI {total_pages}] Trang cuối có {last_page_imgs} ảnh nhúng — nếu đề yêu cầu kiểm tra con dấu/chữ ký hoặc phụ lục, hãy đọc thêm trang {total_pages}."
            )
        return ToolOutput(text=truncate_output("\n".join(out_parts), self.config.max_tool_output_chars))

    def _inspect_xlsx(self, local: Path, *, orig_path: str, query: str | None = None) -> ToolOutput:
        import openpyxl

        wb_f = openpyxl.load_workbook(local, data_only=False)
        wb_v = openpyxl.load_workbook(local, data_only=True)
        terms = [t.strip().lower() for t in query.split("|") if t.strip()] if query else []
        n_sheets = max(1, len(wb_f.sheetnames))
        per_sheet_budget = max(1200, (self.config.max_tool_output_chars - 500) // n_sheets)

        out = [f"XLSX: {orig_path} | Sheets ({len(wb_f.sheetnames)}): {wb_f.sheetnames}" + (f" | query={query!r}" if query else "")]

        def _fmt_row(ws_f: Any, ws_v: Any, r: int, max_c: int) -> str | None:
            row_items = []
            for c in range(1, max_c + 1):
                vf = ws_f.cell(r, c).value
                vv = ws_v.cell(r, c).value
                if vf is None and vv is None:
                    continue
                coord = ws_f.cell(r, c).coordinate
                if isinstance(vf, str) and vf.startswith("="):
                    row_items.append(f"{coord}={vf} [val={vv!r}]")
                else:
                    row_items.append(f"{coord}={vf!r}")
            return f"Row {r}: " + " | ".join(row_items) if row_items else None

        for sname in wb_f.sheetnames:
            ws_f = wb_f[sname]
            ws_v = wb_v[sname]
            s_lines = [
                f"\n=== Sheet '{sname}' (rows={ws_f.max_row}, cols={ws_f.max_column}, "
                f"merged={len(ws_f.merged_cells.ranges)}) ==="
            ]
            if ws_f.merged_cells.ranges:
                s_lines.append("Merged ranges: " + ", ".join(str(r) for r in list(ws_f.merged_cells.ranges)[:20]))

            max_c = min(ws_f.max_column, 26)
            if terms:
                # Luôn giữ 2 dòng header đầu + các dòng khớp query
                matched_cnt = 0
                for r in range(1, min(ws_f.max_row, 2000) + 1):
                    line = _fmt_row(ws_f, ws_v, r, max_c)
                    if not line:
                        continue
                    if r <= 2 or any(tm in line.lower() for tm in terms):
                        if r > 2:
                            matched_cnt += 1
                        s_lines.append(line)
                        if matched_cnt >= 60:
                            s_lines.append("... (đạt giới hạn 60 dòng khớp trong sheet này)")
                            break
                if matched_cnt == 0:
                    s_lines.append("(Không có dòng dữ liệu nào khớp query trong sheet này)")
            else:
                # Chia công bằng ngân sách giữa mọi sheet: hiển thị phần đầu + 5 dòng cuối của mỗi sheet
                head_rows = min(ws_f.max_row, 60 if n_sheets == 1 else 25)
                for r in range(1, head_rows + 1):
                    line = _fmt_row(ws_f, ws_v, r, max_c)
                    if line:
                        s_lines.append(line)
                if ws_f.max_row > head_rows:
                    tail_start = max(head_rows + 1, ws_f.max_row - 4)
                    if tail_start > head_rows + 1:
                        s_lines.append(
                            f"... (bỏ qua dòng {head_rows + 1}..{tail_start - 1}; dùng run_harness_python hoặc query=... để xem đầy đủ) ..."
                        )
                    for r in range(tail_start, ws_f.max_row + 1):
                        line = _fmt_row(ws_f, ws_v, r, max_c)
                        if line:
                            s_lines.append(line)

            out.append(truncate_output("\n".join(s_lines), per_sheet_budget))

        wb_f.close()
        wb_v.close()
        return ToolOutput(text=truncate_output("\n".join(out), self.config.max_tool_output_chars))

    def _inspect_docx(self, local: Path, *, orig_path: str, query: str | None = None) -> ToolOutput:
        import docx

        d = docx.Document(local)
        terms = [t.strip().lower() for t in query.split("|") if t.strip()] if query else []
        out = [f"DOCX: {orig_path} (paragraphs={len(d.paragraphs)}, tables={len(d.tables)})" + (f" | query={query!r}" if query else "")]
        paras = [p.text.strip() for p in d.paragraphs if p.text.strip()]
        if terms:
            hit_idx: set[int] = set()
            for idx, txt in enumerate(paras):
                if any(tm in txt.lower() for tm in terms):
                    for j in range(max(0, idx - 1), min(len(paras), idx + 2)):
                        hit_idx.add(j)
            for idx in sorted(hit_idx):
                out.append(f"[P{idx+1}] {paras[idx]}")
        else:
            out.extend(paras)

        for ti, tbl in enumerate(d.tables, start=1):
            rows_txt = [" | ".join(c.text.strip().replace("\n", " ") for c in row.cells) for row in tbl.rows]
            if terms:
                matched_rows = [r for i, r in enumerate(rows_txt) if i == 0 or any(tm in r.lower() for tm in terms)]
                if len(matched_rows) > 1 or (len(matched_rows) == 1 and any(tm in matched_rows[0].lower() for tm in terms)):
                    out.append(f"\n--- Bảng {ti} (khớp query) ---")
                    out.extend(matched_rows)
            else:
                out.append(f"\n--- Bảng {ti} ---")
                out.extend(rows_txt)
        return ToolOutput(text=truncate_output("\n".join(out), self.config.max_tool_output_chars))

    async def _vision_query(
        self,
        img: Image.Image,
        *,
        question: str,
        crosscheck: bool = False,
        fast: bool = False,
    ) -> str:
        # Chế độ lọc/OCR nhanh (fast=True): dùng JPEG 1200px nhẹ gấp 5x để tăng tốc gateway; đọc sâu giữ PNG 1600px sắc nét
        if fast and not crosscheck:
            b64, mime = _encode_image_b64(img, max_side=1200, fmt="JPEG")
        else:
            b64, mime = _encode_image_b64(img, max_side=1600, fmt="PNG")
        messages = [
            {
                "role": "system",
                "content": (
                    "Bạn là chuyên gia OCR & thẩm định chứng từ Việt Nam cực kỳ chính xác. "
                    "Đọc đúng từng chữ số, dấu chấm/phẩy phân cách hàng nghìn, số 0 ở đầu, ngày tháng, "
                    "dấu tiếng Việt, và kiểm tra thật kỹ con dấu đỏ / chữ ký nếu được hỏi. "
                    "Không đoán mò: nếu vùng nào mờ hãy nói rõ."
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    {"type": "text", "text": question},
                ],
            },
        ]

        async def _call_vision(msgs: list[dict[str, Any]], *, role: Any, reasoning: Any) -> Any:
            try:
                return await self.llm.chat(msgs, role=role, reasoning=reasoning, deadline=self.deadline)
            except Exception as exc:
                low_e = str(exc).lower()
                if "ai guard" in low_e or "unsafe content" in low_e or "(pii)" in low_e:
                    safe_msgs = [
                        {
                            "role": "system",
                            "content": (
                                "Bạn là bộ phân loại tài liệu tuân thủ bảo mật. TUYỆT ĐỐI KHÔNG chép nguyên văn "
                                "số CCCD/CMND, SĐT, email, số tài khoản ngân hàng (chỉ ghi CÓ/KHÔNG từng loại "
                                "hoặc che dạng 079***123) để tuân thủ bộ lọc an toàn."
                            ),
                        },
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                                {
                                    "type": "text",
                                    "text": (
                                        f"{question}\n(LƯU Ý BẢO MẬT: KHÔNG ghi nguyên văn số CCCD/SĐT/email/STK; "
                                        "chỉ liệt kê loại thông tin xuất hiện và 3 ký tự cuối nếu cần.)"
                                    ),
                                },
                            ],
                        },
                    ]
                    return await self.llm.chat(safe_msgs, role=role, reasoning="none", deadline=self.deadline)
                raise

        if fast and not crosscheck:
            res_fast = await _call_vision(
                messages,
                role=self.config.vision_crosscheck_role,
                reasoning="none",
            )
            self.trajectory.add_agent_step(
                result=res_fast,
                reasoning_effort=None,
                extra={"subcall": "vision_fast", "question": question[:200]},
            )
            return (res_fast.content or "").strip()

        if not crosscheck:
            res_pro = await _call_vision(
                messages,
                role=self.config.vision_role,
                reasoning="low",
            )
            self.trajectory.add_agent_step(
                result=res_pro,
                reasoning_effort="low",
                extra={"subcall": "vision_primary", "question": question[:200]},
            )
            return (res_pro.content or "").strip()

        # Chạy song song v-pro (low) và v-swift (none) để giảm một nửa thời gian đối chiếu chéo
        res_pro, res_swift = await asyncio.gather(
            _call_vision(
                messages,
                role=self.config.vision_role,
                reasoning="low",
            ),
            _call_vision(
                messages,
                role=self.config.vision_crosscheck_role,
                reasoning="none",
            ),
        )
        self.trajectory.add_agent_step(
            result=res_pro,
            reasoning_effort="low",
            extra={"subcall": "vision_primary", "question": question[:200]},
        )
        self.trajectory.add_agent_step(
            result=res_swift,
            reasoning_effort=None,
            extra={"subcall": "vision_crosscheck", "question": question[:200]},
        )
        ans_pro = (res_pro.content or "").strip()
        ans_swift = (res_swift.content or "").strip()
        return (
            f"=== ĐỌC LẦN 1 ({res_pro.model}) ===\n{ans_pro}\n\n"
            f"=== ĐỐI CHIẾU CHÉO ({res_swift.model}) ===\n{ans_swift}\n\n"
            "(Nếu 2 lần đọc đã khớp hoàn toàn và tự kiểm cộng số học đúng, không cần crop lặp lại; "
            "chỉ gọi inspect_image kèm crop_box khi có điểm lệch hoặc chữ mờ!)"
        )

    async def _tool_inspect_image(self, args: dict[str, Any]) -> ToolOutput:
        path = str(args.get("path", "")).strip()
        question = str(args.get("question", "")).strip()
        if not path or not question:
            return ToolOutput(text="[LỖI] Cần cả path và question.")
        local = await self._download_to_tmp(path)

        # Hỗ trợ truyền trực tiếp file .pdf vào inspect_image (tự render trang chỉ định ra ảnh)
        page_note = ""
        if local.suffix.lower() == ".pdf":
            import pymupdf as fitz

            page_num = max(1, int(args.get("page", 1)))
            render_key = (self._local_sha256(local), page_num, 180)
            png_bytes = self._pdf_page_render_cache.get(render_key)
            if png_bytes is None:
                doc = fitz.open(local)
                total_p = len(doc)
                if page_num > total_p:
                    doc.close()
                    return ToolOutput(text=f"[LỖI] PDF {path} chỉ có {total_p} trang, không có trang {page_num}.")
                pix = doc[page_num - 1].get_pixmap(dpi=180)
                png_bytes = pix.tobytes("png")
                doc.close()
                self._pdf_page_render_cache[render_key] = png_bytes
            else:
                doc = fitz.open(local)
                total_p = len(doc)
                doc.close()
            img = Image.open(io.BytesIO(png_bytes)).copy()
            page_note = f" [PDF trang {page_num}/{total_p}]"
        else:
            raw_bytes = local.read_bytes()
            img = Image.open(io.BytesIO(raw_bytes)).copy()

        orig_w, orig_h = img.size

        crop_box = args.get("crop_box")
        crop_note = ""
        is_cropped = False
        if isinstance(crop_box, list) and len(crop_box) == 4:
            x1, y1, x2, y2 = [float(v) for v in crop_box]
            if max(x1, y1, x2, y2) <= 1000.0:
                px1 = max(0, min(orig_w - 1, int(round(x1 / 1000.0 * orig_w))))
                py1 = max(0, min(orig_h - 1, int(round(y1 / 1000.0 * orig_h))))
                px2 = max(px1 + 1, min(orig_w, int(round(x2 / 1000.0 * orig_w))))
                py2 = max(py1 + 1, min(orig_h, int(round(y2 / 1000.0 * orig_h))))
            else:
                px1, py1, px2, py2 = int(x1), int(y1), int(x2), int(y2)
            img = img.crop((px1, py1, px2, py2)).copy()
            is_cropped = True
            crop_note = f" | Đã crop vùng px=({px1},{py1},{px2},{py2}) -> kích thước mới {img.size}"

        enhance = bool(args.get("enhance", is_cropped))
        if enhance:
            if max(img.size) < 900:
                img = img.resize((img.size[0] * 2, img.size[1] * 2), Image.Resampling.LANCZOS)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img = ImageEnhance.Contrast(img).enhance(1.18)
            img = ImageEnhance.Sharpness(img).enhance(1.35)
            crop_note += " (đã tăng nét & phóng to)"

        crosscheck = bool(args.get("crosscheck", False))
        fast = bool(args.get("fast", False))
        q_norm = re.sub(r"\s+", " ", question.strip().lower())
        q_hash = hashlib.sha256(q_norm.encode("utf-8")).hexdigest()[:12]
        img_fp = f"{img.size[0]}x{img.size[1]}:{img.mode}:".encode("ascii") + img.tobytes()
        img_hash = hashlib.sha256(img_fp).hexdigest()[:16]
        mode_tag = f"cc{int(crosscheck)}_fast{int(bool(fast) and not crosscheck)}"
        cache_key = f"img:{img_hash}:{q_hash}:{mode_tag}"
        md_name = f"img_{img_hash}_{q_hash}_{mode_tag}.md"
        cached = self._ocr_cache.get(cache_key)
        if cached is not None:
            md_path = self._ocr_md_path.get(cache_key, "")
            md_note = f" -> {md_path}" if md_path else ""
            return ToolOutput(
                text=(
                    f"Ảnh {path}{page_note} (gốc {orig_w}x{orig_h}{crop_note}) "
                    f"[LẤY TỪ CACHE OCR{md_note}]:\n{cached}"
                )
            )
        answer = await self._vision_query(img, question=question, crosscheck=crosscheck, fast=fast)
        md_path = await self._save_ocr_cache(
            cache_key,
            answer,
            md_name,
            f"source={path} image={img_hash} crosscheck={crosscheck} fast={fast} question={question[:160]!r}",
        )
        md_note = f" [md: {md_path}]" if md_path else ""
        return ToolOutput(
            text=f"Ảnh {path}{page_note} (gốc {orig_w}x{orig_h}{crop_note}){md_note}:\n{answer}"
        )

    async def _tool_run_harness_python(self, args: dict[str, Any]) -> ToolOutput:
        script = str(args.get("script", "")).strip()
        if not script:
            return ToolOutput(text="[LỖI] Thiếu script.")
        download_paths = args.get("download_paths") or []
        upload_map = args.get("upload_map") or {}
        recalc_excel = bool(args.get("recalc_excel", False))

        with tempfile.TemporaryDirectory(dir=self.tmp_dir, prefix="hpy_") as td:
            work = Path(td)
            (work / "in").mkdir()
            (work / "out").mkdir()

            expanded_paths: list[str] = []
            for raw_p in download_paths:
                cpath = str(raw_p).strip()
                if not cpath:
                    continue
                if cpath.endswith("/") or "*" in cpath or "?" in cpath:
                    rc_f, found_out, _ = await self._exec(
                        f"find {cpath} -maxdepth 3 -type f 2>/dev/null | sort | head -n 50"
                        if cpath.endswith("/")
                        else f"ls -1d {cpath} 2>/dev/null | head -n 50",
                        timeout_sec=15,
                    )
                    for line in found_out.splitlines():
                        fp = line.strip()
                        if fp:
                            expanded_paths.append(fp)
                else:
                    expanded_paths.append(cpath)

            for cpath in dict.fromkeys(expanded_paths):
                rel = cpath.lstrip("/")
                dest = work / "in" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                await self.env.download_file(cpath, dest)

            script_file = work / "run.py"
            script_file.write_text(script, encoding="utf-8")

            def _run_sub() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, str(script_file)],
                    cwd=str(work),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )

            proc = await asyncio.to_thread(_run_sub)
            parts = [f"exit_code={proc.returncode}"]
            if proc.stdout.strip():
                parts.append("STDOUT:\n" + proc.stdout)
            if proc.stderr.strip():
                parts.append("STDERR:\n" + proc.stderr)
                if proc.returncode != 0 and "FileNotFoundError" in proc.stderr and "'/app/" in proc.stderr:
                    parts.append(
                        "[GỢI Ý ĐƯỜNG DẪN] Trong run_harness_python, file tải về nằm ở đường dẫn tương đối 'in/app/...' "
                        "(vd 'in/app/files/data.xlsx'), KHÔNG phải '/app/...'!"
                    )

            if proc.returncode == 0 and isinstance(upload_map, dict):
                for local_rel, remote_dst in upload_map.items():
                    remote_dst = str(remote_dst).strip()
                    if any(remote_dst.startswith(pref) for pref in PROTECTED_PREFIXES):
                        parts.append(f"[BỊ CHẶN] Không upload đè lên file nguồn {remote_dst}")
                        continue
                    src_file = work / str(local_rel)
                    if not src_file.is_file():
                        parts.append(f"[LỖI UPLOAD] Không thấy file cục bộ {local_rel}")
                        continue
                    await self._exec(f"mkdir -p {shlex.quote(str(Path(remote_dst).parent))}")
                    await self.env.upload_file(src_file, remote_dst)
                    parts.append(f"Đã upload {local_rel} -> {remote_dst} ({src_file.stat().st_size} bytes)")
                    if recalc_excel and remote_dst.lower().endswith(".xlsx"):
                        check_msg = await self._recalc_and_check_xlsx(remote_dst)
                        parts.append(check_msg)

        return ToolOutput(text=truncate_output("\n".join(parts), self.config.max_tool_output_chars))

    async def _recalc_and_check_xlsx(self, container_xlsx: str) -> str:
        """Dùng LibreOffice trong container tính lại công thức và kiểm tra lỗi ô Excel."""
        qpath = shlex.quote(container_xlsx)
        base_name = Path(container_xlsx).name
        cmd = (
            f"rm -rf /tmp/_lo_check && mkdir -p /tmp/_lo_check && "
            f"HOME=/tmp libreoffice --headless --convert-to xlsx --outdir /tmp/_lo_check {qpath}"
        )
        rc, out, err = await self._exec(cmd, timeout_sec=60)
        if rc != 0:
            return f"[LibreOffice cảnh báo rc={rc}] {err[:300]}"
        recalc_remote = f"/tmp/_lo_check/{base_name}"
        local = await self._download_to_tmp(recalc_remote)
        import openpyxl

        wb = openpyxl.load_workbook(local, data_only=True)
        errs: list[str] = []
        preview_lines: list[str] = []
        for sname in wb.sheetnames:
            ws = wb[sname]
            for r in range(1, ws.max_row + 1):
                for c in range(1, ws.max_column + 1):
                    v = ws.cell(r, c).value
                    if isinstance(v, str) and any(v.startswith(e) for e in EXCEL_ERRORS):
                        errs.append(f"{sname}!{ws.cell(r, c).coordinate}={v!r}")
            preview_lines.append(f"Sheet '{sname}': {ws.max_row}x{ws.max_column}")
        wb.close()
        if errs:
            return f"[LỖI CÔNG THỨC EXCEL] Phát hiện lỗi sau khi LibreOffice tính lại: {', '.join(errs[:15])}"
        return f"[Excel OK - LibreOffice không lỗi công thức] {'; '.join(preview_lines)}"

    # ------------------------------------------------------------------
    # GUI Tools (chỉ bật cho 11 task GUI)
    # ------------------------------------------------------------------

    async def _capture_gui_image(
        self,
        *,
        grid: bool = True,
        crop_box: list[int] | None = None,
        wait_before_sec: float = 0.0,
    ) -> ToolOutput:
        if wait_before_sec > 0:
            await asyncio.sleep(min(wait_before_sec, 5.0))
        cmd = (
            'TOK=$(cat /app/.gui_token) && '
            'curl -sSf -H "Authorization: Bearer $TOK" '
            'http://gui.local:8000/v1/screenshot -o /tmp/_gui_screen.png'
        )
        rc, out, err = await self._exec(cmd, timeout_sec=25)
        if rc != 0:
            return ToolOutput(text=f"[LỖI CHỤP MÀN HÌNH GUI rc={rc}] {err} {out}")
        local = await self._download_to_tmp("/tmp/_gui_screen.png")
        raw_bytes = local.read_bytes()
        import hashlib
        cur_hash = hashlib.md5(raw_bytes).hexdigest()
        unchanged = (
            self._last_gui_png_hash is not None
            and cur_hash == self._last_gui_png_hash
            and not crop_box
        )
        if not crop_box:
            self._last_gui_png_hash = cur_hash

        img = Image.open(io.BytesIO(raw_bytes)).copy()
        w, h = img.size

        origin_x, origin_y = 0, 0
        scale_x, scale_y = 1.0, 1.0
        note = f"Ảnh màn hình desktop {w}x{h}"
        if unchanged:
            note += (
                " [CẢNH BÁO: MÀN HÌNH KHÔNG HỀ THAY ĐỔI SO VỚI BƯỚC TRƯỚC! "
                "Thao tác vừa rồi không có tác dụng — hãy đổi cách: vd click vào giữa vùng nội dung (640, 400) "
                "trước khi bấm keys=['Page_Down'], hoặc kéo thanh cuộn bên phải, hoặc kiểm tra lại tọa độ nút!]"
            )

        if isinstance(crop_box, list) and len(crop_box) == 4:
            x1, y1, x2, y2 = [int(v) for v in crop_box]
            x1 = max(0, min(w - 1, x1))
            y1 = max(0, min(h - 1, y1))
            x2 = max(x1 + 10, min(w, x2))
            y2 = max(y1 + 10, min(h, y2))
            img = img.crop((x1, y1, x2, y2))
            origin_x, origin_y = x1, y1
            # Phóng to 2x vùng cắt để đọc chữ nhỏ / con dấu cực rõ
            if max(img.size) < 900:
                img = img.resize((img.size[0] * 2, img.size[1] * 2), Image.Resampling.LANCZOS)
                scale_x, scale_y = 2.0, 2.0
            note = f"Ảnh zoom vùng ({x1},{y1})..({x2},{y2}) trên màn hình gốc {w}x{h}"

        if grid:
            step = 50 if crop_box else 100
            img = _draw_coordinate_grid(
                img,
                origin_x=origin_x,
                origin_y=origin_y,
                scale_x=scale_x,
                scale_y=scale_y,
                step=step,
            )
            note += f" (đã vẽ lưới tọa độ gốc mỗi {step}px)"

        # Dùng PNG không nén mất mát để chữ tiếng Việt có dấu trên PDF/bảng cực kỳ sắc nét
        b64, mime = _encode_image_b64(img, max_side=1280, fmt="PNG")
        return ToolOutput(
            text=note,
            image_b64=b64,
            image_mime=mime,
            image_caption=note,
        )

    async def _tool_gui_screenshot(self, args: dict[str, Any]) -> ToolOutput:
        return await self._capture_gui_image(
            grid=bool(args.get("grid", True)),
            crop_box=args.get("crop_box"),
            wait_before_sec=float(args.get("wait_before_sec", 0.0)),
        )

    def _normalize_gui_payload(self, raw_payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(raw_payload)
        # Chuẩn hóa tọa độ/số nguyên: sửa lỗi model đôi khi truyền list 1 phần tử như x=[531] hoặc float
        for coord_k in ("x", "y", "x1", "y1", "x2", "y2", "dy", "dx", "ms"):
            if coord_k in payload:
                val = payload[coord_k]
                if isinstance(val, list) and val:
                    val = val[0]
                try:
                    payload[coord_k] = int(round(float(val)))
                except (TypeError, ValueError):
                    pass

        keysym_map = {
            "ctrl": "Control_L",
            "control": "Control_L",
            "control_l": "Control_L",
            "alt": "Alt_L",
            "alt_l": "Alt_L",
            "shift": "Shift_L",
            "shift_l": "Shift_L",
            "home": "Home",
            "end": "End",
            "page_down": "Page_Down",
            "pagedown": "Page_Down",
            "pgdn": "Page_Down",
            "page_up": "Page_Up",
            "pageup": "Page_Up",
            "pgup": "Page_Up",
            "return": "Return",
            "enter": "Return",
            "backspace": "BackSpace",
            "tab": "Tab",
            "escape": "Escape",
            "esc": "Escape",
            "delete": "Delete",
            "del": "Delete",
            "space": "space",
            "left": "Left",
            "right": "Right",
            "up": "Up",
            "down": "Down",
        }
        if payload.get("type") == "key":
            if "keys" not in payload and "key" in payload:
                raw_k = str(payload.pop("key"))
                parts = raw_k.split("+") if "+" in raw_k else [raw_k]
                payload["keys"] = [keysym_map.get(p.strip().lower(), p.strip()) for p in parts if p.strip()]
            elif isinstance(payload.get("keys"), list):
                payload["keys"] = [
                    keysym_map.get(str(k).strip().lower(), str(k).strip())
                    for k in payload["keys"]
                    if str(k).strip()
                ]
        return payload

    async def _send_one_gui_action(self, payload: dict[str, Any]) -> tuple[int, str]:
        self._dl_counter += 1
        local_json = self.tmp_dir / f"gui_act_{self._dl_counter}.json"
        local_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        await self.env.upload_file(local_json, "/tmp/_gui_action.json")
        cmd = (
            'TOK=$(cat /app/.gui_token) && '
            'curl -sS -w "\\nHTTP_STATUS:%{http_code}" '
            '-H "Authorization: Bearer $TOK" '
            '-H "Content-Type: application/json" '
            '--data-binary @/tmp/_gui_action.json '
            'http://gui.local:8000/v1/action'
        )
        rc, out, err = await self._exec(cmd, timeout_sec=30)
        return rc, f"{out.strip()} {err.strip()}".strip()

    async def _tool_gui_action(self, args: dict[str, Any]) -> ToolOutput:
        actions_list = args.get("actions")
        single_payload = args.get("payload")

        batch: list[dict[str, Any]] = []
        if isinstance(actions_list, list) and actions_list:
            batch = [a for a in actions_list[:16] if isinstance(a, dict)]
        elif isinstance(single_payload, dict):
            batch = [single_payload]
        else:
            return ToolOutput(text="[LỖI] Cần truyền `actions` (mảng 1-16 thao tác).")

        reports: list[str] = []
        last_rc = 0
        for idx, raw_act in enumerate(batch):
            act = self._normalize_gui_payload(raw_act)
            rc, resp = await self._send_one_gui_action(act)
            last_rc = rc
            reports.append(f"#{idx+1} {json.dumps(act, ensure_ascii=False)} -> rc={rc}, {resp}")
            if rc != 0 or "HTTP_STATUS:200" not in resp:
                break
            if idx + 1 < len(batch):
                await asyncio.sleep(0.25)

        action_report = "GUI actions:\n" + "\n".join(reports)

        if last_rc == 0:
            wait_sec = float(args.get("wait_after_sec", 0.6))
            shot = await self._capture_gui_image(grid=True, wait_before_sec=wait_sec)
            shot.text = action_report + "\n" + shot.text
            return shot

        return ToolOutput(text=action_report)

    # ------------------------------------------------------------------
    # X11 Desktop Tool (chỉ bật cho 12 task DISPLAY=:99 / xdotool)
    # ------------------------------------------------------------------

    async def _tool_x11_screen(self, args: dict[str, Any]) -> ToolOutput:
        actions = args.get("actions") or []
        crop_box = args.get("crop_box")
        grid = bool(args.get("grid", True))
        wait_after = min(float(args.get("wait_after_sec", 0.5)), 5.0)

        cmds: list[str] = []
        if isinstance(actions, list):
            for raw_act in actions[:40]:
                if not isinstance(raw_act, dict):
                    continue
                act = self._normalize_gui_payload(raw_act)
                atype = str(act.get("type", "")).lower().strip()
                if atype == "click":
                    x, y = int(act.get("x", 0)), int(act.get("y", 0))
                    cmds.append(f"DISPLAY=:99 xdotool mousemove --sync {x} {y} click 1")
                elif atype == "double_click":
                    x, y = int(act.get("x", 0)), int(act.get("y", 0))
                    cmds.append(f"DISPLAY=:99 xdotool mousemove --sync {x} {y} click --repeat 2 --delay 80 1")
                elif atype == "right_click":
                    x, y = int(act.get("x", 0)), int(act.get("y", 0))
                    cmds.append(f"DISPLAY=:99 xdotool mousemove --sync {x} {y} click 3")
                elif atype == "key":
                    k = str(act.get("key") or "+".join(act.get("keys") or [])).strip()
                    if k:
                        cmds.append(f"DISPLAY=:99 xdotool key --clearmodifiers {shlex.quote(k)}")
                elif atype == "type":
                    txt = str(act.get("text", ""))
                    cmds.append(f"DISPLAY=:99 xdotool type --delay 20 -- {shlex.quote(txt)}")
                elif atype == "scroll":
                    x, y = int(act.get("x", 640)), int(act.get("y", 400))
                    dy = int(act.get("dy", 5))
                    btn = 5 if dy > 0 else 4
                    rep = max(1, min(15, abs(dy)))
                    cmds.append(f"DISPLAY=:99 xdotool mousemove --sync {x} {y} click --repeat {rep} --delay 40 {btn}")
                elif atype == "wait":
                    sec = min(5.0, max(0.05, float(act.get("ms", 300)) / 1000.0))
                    cmds.append(f"sleep {sec:.2f}")

        act_report = ""
        if cmds:
            full_cmd = " && ".join(cmds) + (f" && sleep {wait_after:.2f}" if wait_after > 0 else "")
            rc_a, out_a, err_a = await self._exec(full_cmd, timeout_sec=30)
            act_report = f"X11 actions ({len(cmds)} lệnh) -> rc={rc_a} {err_a.strip()}\n"
            if rc_a != 0:
                return ToolOutput(text=act_report + out_a)
        elif wait_after > 0:
            await asyncio.sleep(wait_after)

        cap_cmd = (
            "DISPLAY=:99 import -window root /tmp/_x11_screen.png 2>/dev/null "
            "|| DISPLAY=:99 scrot -o /tmp/_x11_screen.png"
        )
        rc, out, err = await self._exec(cap_cmd, timeout_sec=20)
        if rc != 0:
            return ToolOutput(text=f"{act_report}[LỖI CHỤP MÀN HÌNH X11 rc={rc}] {err} {out}")

        local = await self._download_to_tmp("/tmp/_x11_screen.png")
        raw_bytes = local.read_bytes()
        import hashlib
        cur_hash = hashlib.md5(raw_bytes).hexdigest()
        unchanged = (
            bool(cmds)
            and self._last_x11_png_hash is not None
            and cur_hash == self._last_x11_png_hash
            and not crop_box
        )
        if not crop_box:
            self._last_x11_png_hash = cur_hash

        img = Image.open(io.BytesIO(raw_bytes)).copy()
        w, h = img.size
        origin_x, origin_y = 0, 0
        scale_x, scale_y = 1.0, 1.0
        note = f"Ảnh màn hình X11 {w}x{h}"
        if unchanged:
            note += " [CẢNH BÁO: MÀN HÌNH KHÔNG HỀ THAY ĐỔI SO VỚI BƯỚC TRƯỚC! Hãy đổi tọa độ hoặc dùng phím Page_Down/Tab.]"

        if isinstance(crop_box, list) and len(crop_box) == 4:
            x1, y1, x2, y2 = [int(v) for v in crop_box]
            x1 = max(0, min(w - 1, x1))
            y1 = max(0, min(h - 1, y1))
            x2 = max(x1 + 10, min(w, x2))
            y2 = max(y1 + 10, min(h, y2))
            img = img.crop((x1, y1, x2, y2)).copy()
            origin_x, origin_y = x1, y1
            if max(img.size) < 900:
                img = img.resize((img.size[0] * 2, img.size[1] * 2), Image.Resampling.LANCZOS)
                scale_x, scale_y = 2.0, 2.0
            note = f"Ảnh zoom X11 vùng ({x1},{y1})..({x2},{y2}) trên gốc {w}x{h}"

        if grid:
            step = 50 if crop_box else 100
            img = _draw_coordinate_grid(
                img,
                origin_x=origin_x,
                origin_y=origin_y,
                scale_x=scale_x,
                scale_y=scale_y,
                step=step,
            )
            note += f" (lưới tọa độ đỏ mỗi {step}px)"

        b64, mime = _encode_image_b64(img, max_side=1280, fmt="PNG")
        return ToolOutput(
            text=act_report + note,
            image_b64=b64,
            image_mime=mime,
            image_caption=note,
        )

    # ------------------------------------------------------------------
    # Verification & Finish
    # ------------------------------------------------------------------

    async def _check_source_integrity(self) -> list[str]:
        """Đối chiếu SHA-256 thư mục nguồn chỉ-đọc với snapshot ban đầu để chống rớt Integrity Gate."""
        if not self.source_manifest:
            return []
        dirs = " ".join(
            shlex.quote(p.rstrip("/"))
            for p in ("/app/files", "/app/du_lieu_cu", "/app/logs")
        )
        rc, out, _ = await self._exec(
            f"for d in {dirs}; do [ -d \"$d\" ] && find \"$d\" -type f -exec sha256sum {{}} +; done | sort",
            timeout_sec=15,
        )
        if rc != 0:
            return []
        current: dict[str, str] = {}
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                current[parts[1].strip()] = parts[0].strip()
        diffs: list[str] = []
        for path, old_h in self.source_manifest.items():
            if path not in current:
                diffs.append(f"BỊ XÓA file gốc: {path}")
            elif current[path] != old_h:
                diffs.append(f"BỊ SỬA file gốc: {path}")
        for path in current:
            if path not in self.source_manifest:
                diffs.append(f"BỊ THÊM file lạ vào thư mục gốc: {path}")
        return diffs

    async def _semantic_review(self, summary: str, checks_text: str) -> str | None:
        """Chạy 1 lượt rà soát ngữ nghĩa độc lập (chỉ 1 lần/task khi còn > 75s) để bắt lỗi schema/nghiệp vụ."""
        if not self.instruction:
            return None
        messages = [
            {
                "role": "system",
                "content": (
                    "Bạn là kiểm toán viên chất lượng (QA Reviewer) cực kỳ chặt chẽ. "
                    "Đối chiếu ĐỀ BÀI với ĐẦU RA THỰC TẾ trong /app/output/. "
                    "CHỈ báo lỗi khi bạn CHẮC CHẮN có sai sót rõ ràng: sai tên file, thiếu/sai tên khóa JSON, "
                    "sai kiểu dữ liệu (int vs str), sai định dạng ngày, sai đơn vị tiền, sai tổng cộng số học, "
                    "thiếu trường bắt buộc, hoặc đầu ra trống/sơ sài. "
                    "Nếu đầu ra hợp lý và khớp yêu cầu đề bài, trả lời ĐÚNG 1 TỪ: PASS"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"## ĐỀ BÀI\n{truncate_output(self.instruction, 4500)}\n\n"
                    f"## TÓM TẮT AGENT\n{summary[:1200]}\n\n"
                    f"## ĐẦU RA THỰC TẾ TRONG /app/output\n{truncate_output(checks_text, 5500)}\n\n"
                    "Hãy trả lời 'PASS' nếu đạt, hoặc liệt kê ngắn gọn tối đa 5 lỗi CHẮC CHẮN cần sửa ngay."
                ),
            },
        ]
        try:
            res = await self.llm.chat(
                messages,
                role=self.config.primary_role,
                reasoning="low",
                max_tokens=1024,
                deadline=self.deadline,
            )
            self.trajectory.add_agent_step(
                result=res,
                reasoning_effort="low",
                extra={"subcall": "finish_reviewer"},
            )
            verdict = (res.content or "").strip()
            if not verdict or verdict.upper().startswith("PASS"):
                return None
            return verdict[:1500]
        except Exception as exc:
            logger.warning("[FinishReviewer] Bỏ qua reviewer do lỗi: %s", exc)
            return None

    async def _tool_finish(self, args: dict[str, Any]) -> ToolOutput:
        summary = str(args.get("summary", "")).strip()
        declared_paths = [str(p).strip() for p in (args.get("output_paths") or []) if str(p).strip()]

        # 1. Kiểm tra toàn vẹn thư mục gốc (chống rớt Integrity Gate)
        integrity_diffs = await self._check_source_integrity()

        # 2. Liệt kê thực tế mọi file đang có trong /app/output và gộp vào danh sách kiểm tra
        rc, ls_out, _ = await self._exec("find /app/output -maxdepth 3 -ls 2>/dev/null || true")
        _, actual_files_out, _ = await self._exec("find /app/output -maxdepth 3 -type f 2>/dev/null | sort || true")
        actual_files = [ln.strip() for ln in actual_files_out.splitlines() if ln.strip()]

        all_paths = list(dict.fromkeys([*declared_paths, *actual_files]))
        issues: list[str] = []
        if integrity_diffs:
            issues.append(
                "CẢNH BÁO NGHIÊM TRỌNG — Thư mục dữ liệu gốc bị thay đổi (sẽ bị 0 điểm gate): "
                + "; ".join(integrity_diffs[:8])
            )

        # Chỉ báo lỗi /app/output trống khi đề thực sự chỉ định tệp/thư mục cụ thể trong /app/output/<tên>
        # (tránh chặn nhầm các task app X11 ghi "kể cả vào /app/output/ không được chấm, không cần ghi gì ở đó")
        requires_output_file = bool(re.search(r"/app/output/[A-Za-z0-9_.-]+", self.instruction))
        if not all_paths and requires_output_file:
            issues.append("Đề bài yêu cầu ghi đầu ra vào /app/output/ nhưng thư mục /app/output hiện đang TRỐNG!")

        checks: list[str] = [f"Nội dung /app/output:\n{ls_out.strip() or '(trống)'}"]

        for p in all_paths:
            rc_e, _, _ = await self._exec(f"test -e {shlex.quote(p)}")
            if rc_e != 0:
                issues.append(f"Thiếu file/thư mục đầu ra: {p}")
                continue
            rc_f, _, _ = await self._exec(f"test -f {shlex.quote(p)}")
            if rc_f != 0:
                checks.append(f"OK thư mục: {p}")
                continue

            local = await self._download_to_tmp(p)
            size = local.stat().st_size
            if size == 0:
                issues.append(f"File đầu ra rỗng (0 bytes): {p}")
                continue

            ext = local.suffix.lower()
            if ext == ".json":
                try:
                    data = json.loads(local.read_text(encoding="utf-8"))
                    checks.append(f"OK JSON {p} ({size}B): {json.dumps(data, ensure_ascii=False)[:1500]}")
                except Exception as exc:
                    issues.append(f"JSON không hợp lệ tại {p}: {exc}")
            elif ext == ".csv":
                try:
                    with local.open(encoding="utf-8-sig", newline="") as f:
                        rows = list(csv.reader(f))
                    sample_rows = rows[:6]
                    checks.append(f"OK CSV {p} ({len(rows)} dòng): sample={sample_rows}")
                except Exception as exc:
                    issues.append(f"CSV lỗi tại {p}: {exc}")
            elif ext == ".xlsx":
                msg = await self._recalc_and_check_xlsx(p)
                if "[LỖI CÔNG THỨC EXCEL]" in msg:
                    issues.append(f"{p}: {msg}")
                else:
                    checks.append(f"OK XLSX {p}: {msg}")
            else:
                preview = local.read_text(encoding="utf-8", errors="replace")[:800]
                checks.append(f"OK FILE {p} ({size}B): {preview!r}")

        if issues:
            return ToolOutput(
                text="[CHƯA THỂ KẾT THÚC - PHÁT HIỆN LỖI ĐẦU RA]\n- "
                + "\n- ".join(issues)
                + "\n\n"
                + "\n".join(checks)
                + "\nHãy sửa ngay các lỗi trên rồi gọi lại `finish`!",
                finished=False,
            )

        # 3. Chạy 1 vòng rà soát ngữ nghĩa tự động (tối đa 1 lần/task, khi còn > 75s)
        remaining = self.deadline - time.monotonic()
        if not self._semantic_reviewed and remaining > self.config.verify_min_remaining_sec and all_paths:
            self._semantic_reviewed = True
            review_notes = await self._semantic_review(summary, "\n".join(checks))
            if review_notes:
                return ToolOutput(
                    text="[RÀ SOÁT CHẤT LƯỢNG PHÁT HIỆN ĐIỂM CẦN KIỂM TRA LẠI]\n"
                    + review_notes
                    + "\n\nHãy kiểm tra & sửa các điểm sai thực sự (nếu đúng rồi thì xác nhận ngắn gọn) rồi gọi lại `finish`!",
                    finished=False,
                )

        return ToolOutput(
            text=f"[ĐÃ XÁC MINH ĐẦU RA HỢP LỆ]\nTóm tắt: {summary}\n\n" + "\n".join(checks),
            finished=True,
        )
