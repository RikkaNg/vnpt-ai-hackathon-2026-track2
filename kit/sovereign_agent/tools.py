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
import io
import json
import logging
import os
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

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
        work_tmp_dir: Path,
        deadline: float,
    ) -> None:
        self.env = environment
        self.llm = llm
        self.trajectory = trajectory
        self.config = config
        self.is_gui_task = is_gui_task
        self.tmp_dir = work_tmp_dir
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.deadline = deadline
        self._dl_counter = 0
        self._last_gui_png_hash: str | None = None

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
                            "Chụp ảnh PNG sắc nét màn hình desktop ảo 1280x720 (GET http://gui.local:8000/v1/screenshot), "
                            "tự vẽ lưới tọa độ 100px (hoặc 50px khi zoom). "
                            "Dùng crop_box=[x1,y1,x2,y2] (pixel gốc 0..1280, 0..720) để phóng to 2x đọc rõ PDF, bảng số liệu, con dấu đỏ & chữ ký."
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
                            "Gửi 1 thao tác (`payload`) HOẶC một chuỗi 2-6 thao tác nối tiếp (`actions`, vd click ô -> Ctrl+A -> BackSpace -> type -> click nút Xác nhận) "
                            "tới POST http://gui.local:8000/v1/action rồi tự chụp lại 1 ảnh màn hình PNG mới.\n"
                            "Các định dạng JSON chuẩn cho mỗi action:\n"
                            "- click: {'type': 'click', 'x': 640, 'y': 360}\n"
                            "- double_click: {'type': 'double_click', 'x': 640, 'y': 360}\n"
                            "- type: {'type': 'type', 'text': 'Nội dung tiếng Việt UTF-8'}\n"
                            "- key: {'type': 'key', 'keys': ['Page_Down']} hoặc ['Return'], ['BackSpace'], ['Control_L', 'a']\n"
                            "- scroll: {'type': 'scroll', 'x': 640, 'y': 400, 'dy': 5}\n"
                            "- drag: {'type': 'drag', 'x1': 100, 'y1': 200, 'x2': 300, 'y2': 200}\n"
                            "- wait: {'type': 'wait', 'ms': 1000}"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "payload": {
                                    "type": "object",
                                    "description": "1 thao tác JSON gửi cho /v1/action.",
                                },
                                "actions": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                    "description": "Chuỗi 2-6 thao tác nối tiếp chạy liên tục (rất nhanh khi điền form/nhập mã lý do + bấm nút!).",
                                },
                                "wait_after_sec": {
                                    "type": "number",
                                    "description": "Số giây chờ giao diện cập nhật trước khi tự chụp lại (mặc định 0.7).",
                                },
                            },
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
                        "Chạy lệnh bash trong container task (có sẵn python3 stdlib, curl, jq, "
                        "pdftotext, pdftoppm, libreoffice, iconv, gzip, awk, sed). "
                        "Tuyệt đối không sửa/xóa file gốc trong /app/files/, /app/du_lieu_cu/, /app/logs/."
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
                        "Đọc sâu tài liệu .pdf (cả text lẫn tự động nhận diện trang scan/ảnh), "
                        ".xlsx (liệt kê từng sheet, tọa độ ô, công thức và giá trị), hoặc .docx. "
                        "Chạy trực tiếp trên harness nên không cần cài thư viện trong container task."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn file trong container task."},
                            "pages": {
                                "type": "string",
                                "description": "Tùy chọn cho PDF: danh sách trang (1-indexed), vd '1-5' hoặc '1,3,4'. Mặc định đọc tối đa 15 trang đầu.",
                            },
                            "ocr_scanned": {
                                "type": "boolean",
                                "description": "Nếu trang PDF là ảnh scan (không có text layer), tự dùng Vision đọc nội dung. Mặc định true.",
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
                        "Dùng Vision LLM đọc ảnh (.png/.jpg) HOẶC trực tiếp 1 trang của file .pdf (truyền thêm `page`, mặc định trang 1) "
                        "như hóa đơn bán lẻ, phiếu thu viết tay, ảnh thông báo, chứng từ/PDF có con dấu đỏ & chữ ký. "
                        "Hỗ trợ crop_box=[x1,y1,x2,y2] (tỉ lệ 0..1000) để phóng to vùng chữ nhỏ/con dấu, "
                        "và crosscheck=true để đối chiếu chéo 2 mô hình (v-pro + v-swift) với chữ viết tay hoặc số tiền quan trọng."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Đường dẫn ảnh hoặc PDF trong container task."},
                            "question": {"type": "string", "description": "Câu hỏi chi tiết cần đọc/kiểm tra từ ảnh."},
                            "page": {
                                "type": "integer",
                                "description": "Nếu path là .pdf, số trang (1-indexed) cần render ra ảnh để soi (mặc định 1).",
                            },
                            "crop_box": {
                                "type": "array",
                                "items": {"type": "number"},
                                "description": "Tùy chọn cắt vùng [x1, y1, x2, y2] theo hệ tọa độ chuẩn hóa 0..1000.",
                            },
                            "crosscheck": {
                                "type": "boolean",
                                "description": "Bật true với chữ viết tay, số tiền quan trọng, hoặc kiểm tra con dấu/chữ ký mờ để đối chiếu chéo v-pro và v-swift.",
                            },
                            "fast": {
                                "type": "boolean",
                                "description": "Bật true khi cần đọc nhanh hàng loạt nhiều ảnh đơn giản bằng v-swift.",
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
                        "Chạy script Python 3.12 trên harness (có sẵn openpyxl, pymupdf/fitz, python-docx, "
                        "PIL/Pillow, beautifulsoup4, lxml) trên các file tải từ container task, rồi tự động "
                        "upload các file kết quả lên container. Rất mạnh cho task Excel (.xlsx), DOCX, PDF, XML!"
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "script": {
                                "type": "string",
                                "description": (
                                    "Mã nguồn Python. Các file trong download_paths sẽ nằm trong thư mục hiện tại "
                                    "theo đúng cấu trúc tương đối dưới `in/` (vd `/app/files/data.xlsx` -> `in/app/files/data.xlsx`). "
                                    "Ghi file đầu ra vào thư mục `out/` và khai báo trong upload_map."
                                ),
                            },
                            "download_paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Danh sách đường dẫn tuyệt đối trong container cần tải về `in/...`.",
                            },
                            "upload_map": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Ánh xạ {đường dẫn cục bộ trong out/... : đường dẫn tuyệt đối trong container}, vd {'out/data.xlsx': '/app/output/data.xlsx'}.",
                            },
                            "recalc_excel": {
                                "type": "boolean",
                                "description": "Nếu true, sau khi upload file .xlsx sẽ chạy LibreOffice kiểm tra/tính lại công thức.",
                            },
                        },
                        "required": ["script"],
                    },
                },
            },
        ]

        tools.append(
            {
                "type": "function",
                "function": {
                    "name": "finish",
                    "description": (
                        "Báo hoàn thành nhiệm vụ. Hệ thống sẽ tự kiểm tra mọi file đầu ra trong output_paths "
                        "(tồn tại, JSON/CSV/XLSX hợp lệ, không có lỗi công thức Excel) trước khi chấp nhận kết thúc."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "summary": {"type": "string", "description": "Tóm tắt ngắn gọn kết quả đã làm."},
                            "output_paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Danh sách đường dẫn file đầu ra bắt buộc trong /app/output/ để kiểm tra.",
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
            if name == "finish":
                return await self._tool_finish(args)
            return ToolOutput(text=f"[LỖI] Tool không tồn tại hoặc không được bật: {name}")
        except Exception as exc:
            logger.exception("[Tool:%s] Exception", name)
            return ToolOutput(text=f"[LỖI THỰC THI {name}] {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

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
        local = await self._download_to_tmp(path)
        ext = local.suffix.lower()

        if ext == ".pdf":
            return await self._inspect_pdf(
                local,
                orig_path=path,
                pages_spec=args.get("pages"),
                ocr_scanned=bool(args.get("ocr_scanned", True)),
            )
        if ext in (".xlsx", ".xlsm"):
            return self._inspect_xlsx(local, orig_path=path)
        if ext == ".docx":
            return self._inspect_docx(local, orig_path=path)
        # Fallback: đọc như file text
        raw = local.read_bytes()
        text = raw.decode("utf-8-sig", errors="replace")
        return ToolOutput(text=truncate_output(f"File {path}:\n{text}", self.config.max_tool_output_chars))

    async def _inspect_pdf(
        self,
        local: Path,
        *,
        orig_path: str,
        pages_spec: str | None,
        ocr_scanned: bool,
    ) -> ToolOutput:
        import pymupdf as fitz

        doc = fitz.open(local)
        total_pages = len(doc)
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
        scanned_pages: list[tuple[int, str, Image.Image]] = []
        page_entries: dict[int, str] = {}

        # Giới hạn tự OCR tối đa 4 trang scan/lần để không tốn 350s cho PDF scan 15 trang
        max_auto_ocr = len(selected) if pages_spec else 4

        for pno in selected:
            page = doc[pno - 1]
            text = (page.get_text("text") or "").strip()
            images_on_page = page.get_images()
            if len(text) >= 40:
                note = f" [có {len(images_on_page)} ảnh nhúng - dùng inspect_image(path, page={pno}) nếu cần soi con dấu/chữ ký]" if images_on_page else ""
                page_entries[pno] = f"\n--- TRANG {pno}/{total_pages}{note} ---\n{text}"
            else:
                pix = page.get_pixmap(dpi=165)
                png_bytes = pix.tobytes("png")
                render_local = self.tmp_dir / f"{local.stem}_p{pno}.png"
                render_local.write_bytes(png_bytes)
                render_remote = f"/tmp/_pdf_render/{local.stem}_p{pno}.png"
                await self._exec("mkdir -p /tmp/_pdf_render")
                await self.env.upload_file(render_local, render_remote)

                if ocr_scanned and len(scanned_pages) < max_auto_ocr:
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
                return pno, f"\n--- TRANG {pno}/{total_pages} [TRANG ẢNH/SCAN -> ảnh {rpath}] ---\n{ocr_text}"

            # Chạy từng batch 3 trang song song để giữ nhịp Pacer mượt mà
            for idx in range(0, len(scanned_pages), 3):
                batch = scanned_pages[idx : idx + 3]
                results = await asyncio.gather(*[_ocr_one(p, rp, im) for p, rp, im in batch])
                for pno, txt in results:
                    page_entries[pno] = txt

        for pno in selected:
            if pno in page_entries:
                out_parts.append(page_entries[pno])
        return ToolOutput(text=truncate_output("\n".join(out_parts), self.config.max_tool_output_chars))

    def _inspect_xlsx(self, local: Path, *, orig_path: str) -> ToolOutput:
        import openpyxl

        wb_f = openpyxl.load_workbook(local, data_only=False)
        wb_v = openpyxl.load_workbook(local, data_only=True)
        out = [f"XLSX: {orig_path} | Sheets: {wb_f.sheetnames}"]

        for sname in wb_f.sheetnames:
            ws_f = wb_f[sname]
            ws_v = wb_v[sname]
            out.append(
                f"\n=== Sheet '{sname}' (rows={ws_f.max_row}, cols={ws_f.max_column}, "
                f"merged={len(ws_f.merged_cells.ranges)}) ==="
            )
            if ws_f.merged_cells.ranges:
                out.append("Merged ranges: " + ", ".join(str(r) for r in list(ws_f.merged_cells.ranges)[:20]))

            max_r = min(ws_f.max_row, 120)
            max_c = min(ws_f.max_column, 26)
            for r in range(1, max_r + 1):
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
                if row_items:
                    out.append(f"Row {r}: " + " | ".join(row_items))
            if ws_f.max_row > max_r:
                out.append(f"... (còn {ws_f.max_row - max_r} dòng nữa, hãy dùng run_harness_python để đọc toàn bộ)")

        wb_f.close()
        wb_v.close()
        return ToolOutput(text=truncate_output("\n".join(out), self.config.max_tool_output_chars))

    def _inspect_docx(self, local: Path, *, orig_path: str) -> ToolOutput:
        import docx

        d = docx.Document(local)
        out = [f"DOCX: {orig_path} (paragraphs={len(d.paragraphs)}, tables={len(d.tables)})"]
        for p in d.paragraphs:
            if p.text.strip():
                out.append(p.text.strip())
        for ti, tbl in enumerate(d.tables, start=1):
            out.append(f"\n--- Bảng {ti} ---")
            for row in tbl.rows:
                out.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
        return ToolOutput(text=truncate_output("\n".join(out), self.config.max_tool_output_chars))

    async def _vision_query(
        self,
        img: Image.Image,
        *,
        question: str,
        crosscheck: bool = False,
        fast: bool = False,
    ) -> str:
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

        if fast and not crosscheck:
            res_fast = await self.llm.chat(
                messages,
                role=self.config.vision_crosscheck_role,
                reasoning="none",
                deadline=self.deadline,
            )
            self.trajectory.add_agent_step(
                result=res_fast,
                reasoning_effort=None,
                extra={"subcall": "vision_fast", "question": question[:200]},
            )
            return (res_fast.content or "").strip()

        if not crosscheck:
            res_pro = await self.llm.chat(
                messages,
                role=self.config.vision_role,
                reasoning="low",
                deadline=self.deadline,
            )
            self.trajectory.add_agent_step(
                result=res_pro,
                reasoning_effort="low",
                extra={"subcall": "vision_primary", "question": question[:200]},
            )
            return (res_pro.content or "").strip()

        # Chạy song song v-pro (low) và v-swift (none) để giảm một nửa thời gian đối chiếu chéo
        res_pro, res_swift = await asyncio.gather(
            self.llm.chat(
                messages,
                role=self.config.vision_role,
                reasoning="low",
                deadline=self.deadline,
            ),
            self.llm.chat(
                messages,
                role=self.config.vision_crosscheck_role,
                reasoning="none",
                deadline=self.deadline,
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
            doc = fitz.open(local)
            total_p = len(doc)
            if page_num > total_p:
                doc.close()
                return ToolOutput(text=f"[LỖI] PDF {path} chỉ có {total_p} trang, không có trang {page_num}.")
            pix = doc[page_num - 1].get_pixmap(dpi=180)
            png_bytes = pix.tobytes("png")
            doc.close()
            img = Image.open(io.BytesIO(png_bytes)).copy()
            page_note = f" [PDF trang {page_num}/{total_p}]"
        else:
            raw_bytes = local.read_bytes()
            img = Image.open(io.BytesIO(raw_bytes)).copy()

        orig_w, orig_h = img.size

        crop_box = args.get("crop_box")
        crop_note = ""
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
            crop_note = f" | Đã crop vùng px=({px1},{py1},{px2},{py2}) -> kích thước mới {img.size}"

        crosscheck = bool(args.get("crosscheck", False))
        fast = bool(args.get("fast", False))
        answer = await self._vision_query(img, question=question, crosscheck=crosscheck, fast=fast)
        return ToolOutput(
            text=f"Ảnh {path}{page_note} (gốc {orig_w}x{orig_h}{crop_note}):\n{answer}"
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

            for cpath in download_paths:
                cpath = str(cpath).strip()
                if not cpath:
                    continue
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
        if payload.get("type") == "key" and "keys" not in payload and "key" in payload:
            raw_k = str(payload.pop("key"))
            if "+" in raw_k:
                key_map = {"ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L"}
                payload["keys"] = [key_map.get(p.strip().lower(), p.strip()) for p in raw_k.split("+")]
            else:
                payload["keys"] = [raw_k]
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
            batch = [a for a in actions_list[:8] if isinstance(a, dict)]
        elif isinstance(single_payload, dict):
            batch = [single_payload]
        else:
            return ToolOutput(text="[LỖI] Cần truyền `payload` (1 action) hoặc `actions` (mảng 2-6 actions).")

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
            wait_sec = float(args.get("wait_after_sec", 0.7))
            shot = await self._capture_gui_image(grid=True, wait_before_sec=wait_sec)
            shot.text = action_report + "\n" + shot.text
            return shot

        return ToolOutput(text=action_report)

    # ------------------------------------------------------------------
    # Verification & Finish
    # ------------------------------------------------------------------

    async def _tool_finish(self, args: dict[str, Any]) -> ToolOutput:
        summary = str(args.get("summary", "")).strip()
        output_paths = [str(p).strip() for p in (args.get("output_paths") or []) if str(p).strip()]

        # Liệt kê thực tế mọi file đang có trong /app/output
        rc, ls_out, _ = await self._exec("find /app/output -maxdepth 3 -ls 2>/dev/null || true")
        issues: list[str] = []
        checks: list[str] = [f"Nội dung /app/output:\n{ls_out.strip() or '(trống)'}"]

        for p in output_paths:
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
                    checks.append(f"OK JSON {p} ({size}B): {json.dumps(data, ensure_ascii=False)[:600]}")
                except Exception as exc:
                    issues.append(f"JSON không hợp lệ tại {p}: {exc}")
            elif ext == ".csv":
                try:
                    with local.open(encoding="utf-8-sig", newline="") as f:
                        rows = list(csv.reader(f))
                    checks.append(f"OK CSV {p} ({len(rows)} dòng): header={rows[0] if rows else []}")
                except Exception as exc:
                    issues.append(f"CSV lỗi tại {p}: {exc}")
            elif ext == ".xlsx":
                msg = await self._recalc_and_check_xlsx(p)
                if "[LỖI CÔNG THỨC EXCEL]" in msg:
                    issues.append(f"{p}: {msg}")
                else:
                    checks.append(f"OK XLSX {p}: {msg}")
            else:
                preview = local.read_text(encoding="utf-8", errors="replace")[:400]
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

        return ToolOutput(
            text=f"[ĐÃ XÁC MINH ĐẦU RA HỢP LỆ]\nTóm tắt: {summary}\n\n" + "\n".join(checks),
            finished=True,
        )
