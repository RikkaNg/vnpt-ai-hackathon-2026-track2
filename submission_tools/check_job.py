"""Công cụ kiểm tra nhanh kết quả 1 thư mục job Harbor/track2 để phát hiện task có vấn đề.

Cách dùng (từ gốc d:/hackathon hoặc trong WSL):
    python3 submission_tools/check_job.py kit/jobs/<ten_job>
    python3 submission_tools/check_job.py kit/jobs/b0005 --only-issues
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_DOMAIN_TOTALS = {"d1": 17, "d2": 17, "d3": 17, "d4": 16, "d5": 16, "d6": 17}


def _detect_domain_totals(job_dir: Path) -> dict[str, int]:
    pub = job_dir.parent.parent / "tasks" / "public"
    if pub.is_dir():
        cnt: collections.Counter[str] = collections.Counter()
        for p in pub.iterdir():
            if p.is_dir() and (p / "task.toml").is_file():
                cnt[p.name.split(".")[0]] += 1
        if cnt:
            return dict(sorted(cnt.items()))
    return dict(DEFAULT_DOMAIN_TOTALS)


def _bar(done: int, total: int, width: int = 17) -> str:
    if total <= 0:
        return "░" * width
    filled = min(width, int(round(done * width / total)))
    return "█" * filled + "░" * (width - filled)


def inspect_job(job_dir: Path, *, only_issues: bool = False, compact: bool = False) -> int:
    if not job_dir.is_dir():
        print(f"[LỖI] Không tìm thấy thư mục job: {job_dir}", file=sys.stderr)
        return 1

    trials = sorted(p for p in job_dir.iterdir() if p.is_dir())
    if not trials:
        print(f"[TRỐNG] Không có trial nào trong {job_dir}")
        return 0

    rows: list[dict] = []
    stop_counts: collections.Counter[str] = collections.Counter()
    model_tokens: collections.Counter[str] = collections.Counter()
    model_calls: collections.Counter[str] = collections.Counter()
    rewards: list[float] = []

    for trial in trials:
        res_f = trial / "result.json"
        traj_f = trial / "agent" / "trajectory.json"
        res = json.loads(res_f.read_text(encoding="utf-8")) if res_f.is_file() else {}
        task_name = (res.get("task_name") or trial.name.split("__")[0]).split("/")[-1]
        exc = (res.get("exception_info") or {}).get("exception_type")
        reward = ((res.get("verifier_result") or {}).get("rewards") or {}).get("reward")
        if reward is not None:
            rewards.append(float(reward))

        sr = "NO_TRAJ"
        elapsed = 0.0
        steps_cnt = 0
        tok_total = 0
        tool_errs = 0
        err_samples: list[str] = []
        reviewer_hits = 0
        loop_warns = 0
        emergency_hit = False
        is_gui = False
        live_elapsed = 0.0

        if traj_f.is_file():
            try:
                traj = json.loads(traj_f.read_text(encoding="utf-8"))
                ex = traj.get("extra") or {}
                sr = ex.get("stop_reason", "INCOMPLETE")
                elapsed = float(ex.get("elapsed_sec") or 0.0)
                is_gui = bool(ex.get("is_gui_task"))
                steps = traj.get("steps") or []
                steps_cnt = len(steps)
                if sr == "INCOMPLETE" and steps and steps[0].get("timestamp"):
                    try:
                        t0 = datetime.fromisoformat(steps[0]["timestamp"])
                        live_elapsed = max(0.0, (datetime.now(timezone.utc) - t0).total_seconds())
                    except Exception:
                        pass
                tok_total = int((ex.get("usage_total") or {}).get("total_tokens") or 0)
                for m, st in (ex.get("usage_by_model") or {}).items():
                    model_tokens[m] += int(st.get("total_tokens") or 0)
                    model_calls[m] += int(st.get("calls") or 0)

                for st in steps:
                    msg = str(st.get("message") or "")
                    if st.get("source") == "system":
                        if "CẢNH BÁO LẶP" in msg:
                            loop_warns += 1
                        if "KHẨN CẤP" in msg:
                            emergency_hit = True
                    for o in ((st.get("observation") or {}).get("results") or []):
                        oc = str(o.get("content") or "")
                        if "[RÀ SOÁT CHẤT LƯỢNG" in oc:
                            reviewer_hits += 1
                        if "[LỖI" in oc or "[BỊ CHẶN" in oc or "[CHƯA THỂ KẾT THÚC" in oc:
                            tool_errs += 1
                            if len(err_samples) < 2:
                                err_samples.append(oc.splitlines()[0][:72])
            except Exception as e:
                sr = f"TRAJ_ERR:{type(e).__name__}"

        stop_counts[sr] += 1
        flags: list[str] = []
        if exc:
            flags.append(f"EXC:{exc}")
        if reward is not None and float(reward) < 1.0:
            flags.append(f"SCORE={reward}")
        if sr != "finished":
            flags.append(f"STOP={sr}")
        if elapsed >= 480:
            flags.append("SLOW>480s")
        if emergency_hit:
            flags.append("EMERGENCY_45s")
        if loop_warns:
            flags.append(f"LOOPx{loop_warns}")
        if tool_errs >= 3:
            flags.append(f"ERRx{tool_errs}")
        if reviewer_hits:
            flags.append(f"QA_FIXx{reviewer_hits}")

        is_running = (sr == "INCOMPLETE" and not exc) or (sr == "NO_TRAJ" and not exc and not res_f.is_file())
        is_failed = (not is_running) and (bool(exc) or sr != "finished" or (reward is not None and float(reward) < 1.0))
        has_issue = bool(is_failed or is_running or elapsed >= 480 or tool_errs >= 3)
        rows.append({
            "task": task_name,
            "domain": task_name.split(".")[0],
            "mode": "GUI" if is_gui else "CLI",
            "sr": sr,
            "exc": exc,
            "reward": reward,
            "elapsed": elapsed if not is_running else live_elapsed,
            "steps": steps_cnt,
            "tokens": tok_total,
            "errs": tool_errs,
            "flags": flags,
            "err_samples": err_samples,
            "is_running": is_running,
            "is_failed": is_failed,
            "has_issue": has_issue,
        })

    if compact:
        dom_totals = _detect_domain_totals(job_dir)
        all_doms = sorted(set(dom_totals) | {r["domain"] for r in rows})
        total_expected = sum(dom_totals.get(d, 0) for d in all_doms) or len(rows)
        n_fin = sum(1 for r in rows if r["sr"] == "finished" and not r["is_failed"])
        n_run = sum(1 for r in rows if r["is_running"])
        n_fail = sum(1 for r in rows if r["is_failed"])
        done_rows = [r for r in rows if not r["is_running"] and r["elapsed"] > 0]
        avg_el = sum(r["elapsed"] for r in done_rows) / max(1, len(done_rows))
        tot_tok = sum(r["tokens"] for r in rows)

        print(
            f"=== TIẾN ĐỘ JOB: {job_dir.name} [{_bar(n_fin + n_fail, total_expected, 20)}] "
            f"{n_fin + n_fail}/{total_expected} ==="
        )
        print(
            f"  Xong: {n_fin} | Không qua: {n_fail} | Đang chạy: {n_run} | "
            f"TB: {avg_el:.0f}s | Token: {tot_tok/1e6:.2f}M"
        )
        if model_calls:
            m_str = ", ".join(
                f"{m.split('/')[-1]}={model_calls[m]} ({model_tokens[m]/1e6:.2f}M)"
                for m in sorted(model_calls)
            )
            print(f"  Model: {m_str}")

        print("\n--- TIẾN ĐỘ THEO DOMAIN ---")
        for d in all_doms:
            d_rows = [r for r in rows if r["domain"] == d]
            d_tot = dom_totals.get(d, len(d_rows))
            d_fin = sum(1 for r in d_rows if r["sr"] == "finished" and not r["is_failed"])
            d_run = sum(1 for r in d_rows if r["is_running"])
            d_fail = sum(1 for r in d_rows if r["is_failed"])
            extras = []
            if d_run:
                extras.append(f"đang chạy: {d_run}")
            if d_fail:
                extras.append(f"không qua: {d_fail}")
            ext_s = (" | " + ", ".join(extras)) if extras else ""
            print(f"  {d}: [{_bar(d_fin, d_tot, 17)}] {d_fin:2d}/{d_tot:<2d} xong{ext_s}")

        running_rows = [r for r in rows if r["is_running"]]
        if running_rows:
            print("\n--- ĐANG CHẠY ---")
            for r in running_rows:
                print(f"  • {r['task']:36s} ({r['mode']}) | bước {r['steps']:3d} | ~{r['elapsed']:4.0f}s")

        failed_rows = [r for r in rows if r["is_failed"]]
        print(f"\n--- TASK KHÔNG QUA / LỖI ({len(failed_rows)}) ---")
        if not failed_rows:
            print("  (Chưa có task nào không qua!)")
        else:
            for r in failed_rows:
                reason = r["exc"] or r["sr"]
                if r["reward"] is not None and r["reward"] < 1.0:
                    reason = f"score={r['reward']:.2f} ({reason})"
                extra_f = [f for f in r["flags"] if not f.startswith(("STOP=", "EXC:", "SCORE=", "SLOW>"))]
                ext = (" | " + ", ".join(extra_f)) if extra_f else ""
                print(f"  ✗ {r['task']:36s} {reason:18s} {r['elapsed']:5.0f}s  {r['steps']:3d} bước{ext}")
        return 0

    print(f"=== BÁO CÁO JOB: {job_dir.name} ({len(rows)} task) ===")
    print("  Trạng thái kết thúc:", dict(stop_counts))
    if rewards:
        passed = sum(1 for r in rewards if r >= 1.0)
        print(f"  Điểm (verifier)    : {sum(rewards):.2f}/{len(rewards)} ({passed}/{len(rewards)} đạt 1.0)")
    avg_el = sum(r["elapsed"] for r in rows) / max(1, len(rows))
    tot_tok = sum(r["tokens"] for r in rows)
    print(f"  Thời gian TB       : {avg_el:.1f}s | Tổng token: {tot_tok:,}")
    if model_calls:
        m_str = ", ".join(f"{m.split('/')[-1]}={model_calls[m]} call ({model_tokens[m]:,} tok)" for m in sorted(model_calls))
        print(f"  Phân bổ model      : {m_str}")

    issues = [r for r in rows if r["has_issue"]]
    print(f"  Số task cần chú ý  : {len(issues)}/{len(rows)}")
    print("-" * 112)
    print(f"{'TASK':38s} {'LOẠI':4s} {'KẾT THÚC':15s} {'GIÂY':>6s} {'BƯỚC':>4s} {'TOKEN':>8s} {'LỖI':>3s}  CẢNH BÁO / GHI CHÚ")
    print("-" * 112)

    to_show = issues if only_issues else rows
    for r in to_show:
        rew_s = f" [{r['reward']:.2f}]" if r["reward"] is not None else ""
        flag_s = ", ".join(r["flags"])
        if r["err_samples"] and r["has_issue"]:
            flag_s += (" | " if flag_s else "") + "; ".join(r["err_samples"])
        print(
            f"{r['task'][:38]:38s} {r['mode']:4s} {(r['sr'] + rew_s)[:15]:15s} "
            f"{r['elapsed']:6.1f} {r['steps']:4d} {r['tokens']:8d} {r['errs']:3d}  {flag_s}"
        )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Kiểm tra nhanh kết quả job Harbor/track2.")
    ap.add_argument("job_dir", type=Path, help="Đường dẫn thư mục job (vd kit/jobs/b0007)")
    ap.add_argument("--only-issues", action="store_true", help="Chỉ in các task có vấn đề / chậm / lỗi")
    ap.add_argument("-c", "--compact", action="store_true", help="Hiển thị gọn thanh tiến độ từng domain (d1..d6) + chỉ liệt kê task đang chạy & không qua")
    args = ap.parse_args()
    return inspect_job(args.job_dir, only_issues=args.only_issues, compact=args.compact)


if __name__ == "__main__":
    raise SystemExit(main())
