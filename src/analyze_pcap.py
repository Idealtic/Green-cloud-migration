"""
src/analyze_pcap.py
-------------------
Công cụ tự động trích xuất và phân tích gói tin TCP/UDP từ tệp .pcap (hoặc tệp TSV
đã xuất bởi tshark) cho Kịch bản 5 (KB5 — Lưu lượng nền iperf3).

Các chỉ số trích xuất:
- Tổng số gói TCP của luồng workload (mặc định tcp.port == 5001), tổng bytes, thời lượng,
  thông lượng hữu ích (goodput Mbps) và số gói lưu lượng nền (udp.port == 5202).
- CWND ước lượng qua tcp.analysis.bytes_in_flight (KB) và tcp.window_size (KB):
  min / mean / median (p50) / p95 / max.
- Độ tin cậy: số gói tcp.analysis.retransmission, tcp.analysis.fast_retransmission,
  tcp.analysis.duplicate_ack và tỷ lệ truyền lại (%).
- Độ trễ: tcp.analysis.ack_rtt (ms), queue_delay_est_ms = max(0, ack_rtt_ms - base_rtt_ms),
  và frame.time_delta_displayed (ms).

Phụ trách: Cao Văn Phú (feat/socket-engine)
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

TSHARK_FIELDS: List[str] = [
    "frame.time_epoch",
    "frame.time_delta_displayed",
    "frame.len",
    "ip.src",
    "ip.dst",
    "tcp.window_size",
    "tcp.analysis.bytes_in_flight",
    "tcp.analysis.ack_rtt",
    "tcp.analysis.retransmission",
    "tcp.analysis.fast_retransmission",
    "tcp.analysis.duplicate_ack",
]


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Tính phân vị thứ q (0 <= q <= 100) theo nội suy tuyến tính trên mảng đã sắp xếp."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (q / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _summarize(values: List[float]) -> Dict[str, Any]:
    """Tóm tắt thống kê min/mean/p50/p95/max/std cho danh sách giá trị số."""
    if not values:
        return {
            "count": 0,
            "min": 0.0,
            "mean": 0.0,
            "std": 0.0,
            "p50": 0.0,
            "p95": 0.0,
            "max": 0.0,
        }
    sv = sorted(values)
    return {
        "count": len(sv),
        "min": round(sv[0], 4),
        "mean": round(statistics.mean(sv), 4),
        "std": round(statistics.stdev(sv), 4) if len(sv) > 1 else 0.0,
        "p50": round(_percentile(sv, 50.0), 4),
        "p95": round(_percentile(sv, 95.0), 4),
        "max": round(sv[-1], 4),
    }


def _to_float(raw: str) -> Optional[float]:
    val = raw.strip()
    if not val:
        return None
    # tshark đôi khi trả về nhiều giá trị phân cách bằng dấu phẩy
    first = val.split(",")[0].strip()
    try:
        return float(first)
    except ValueError:
        return None


def _is_truthy(raw: str) -> bool:
    val = raw.strip().lower()
    return val not in ("", "0", "false")


def run_tshark_fields(pcap_path: Path, display_filter: str) -> List[Dict[str, str]]:
    """Gọi tshark để xuất các trường chuẩn TSV từ tệp .pcap."""
    cmd = [
        "tshark",
        "-r",
        str(pcap_path),
        "-Y",
        display_filter,
        "-T",
        "fields",
        "-E",
        "header=y",
        "-E",
        "separator=\t",
        "-E",
        "occurrence=f",
    ]
    for field in TSHARK_FIELDS:
        cmd.extend(["-e", field])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"tshark thất bại (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )
    return parse_tsv_lines(proc.stdout.splitlines())


def count_background_packets(pcap_path: Path, bg_filter: str) -> int:
    """Đếm số gói thuộc lưu lượng nền (ví dụ udp.port == 5202) trong tệp .pcap."""
    cmd = ["tshark", "-r", str(pcap_path), "-Y", bg_filter, "-T", "fields", "-e", "frame.number"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return 0
    return sum(1 for ln in proc.stdout.splitlines() if ln.strip())


def parse_tsv_lines(lines: Sequence[str]) -> List[Dict[str, str]]:
    """Đọc dữ liệu TSV có header tương ứng TSHARK_FIELDS."""
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return []
    reader = csv.DictReader(non_empty, delimiter="\t")
    return [dict(row) for row in reader]


def analyze_rows(
    rows: Sequence[Dict[str, str]],
    base_rtt_ms: float = 20.0,
    bg_packet_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Tính toán toàn bộ chỉ số TCP/Queue Delay từ các bản ghi gói tin."""
    epochs: List[float] = []
    deltas_ms: List[float] = []
    frame_lens: List[int] = []
    win_sizes_kb: List[float] = []
    bif_kb: List[float] = []
    ack_rtts_ms: List[float] = []
    queue_delays_ms: List[float] = []

    retrans_count = 0
    fast_retrans_count = 0
    dup_ack_count = 0

    for row in rows:
        ep = _to_float(row.get("frame.time_epoch", ""))
        if ep is not None:
            epochs.append(ep)

        dt = _to_float(row.get("frame.time_delta_displayed", ""))
        if dt is not None and dt >= 0:
            deltas_ms.append(dt * 1000.0)

        flen = _to_float(row.get("frame.len", ""))
        if flen is not None and flen >= 0:
            frame_lens.append(int(flen))

        ws = _to_float(row.get("tcp.window_size", ""))
        if ws is not None and ws >= 0:
            win_sizes_kb.append(ws / 1024.0)

        bif = _to_float(row.get("tcp.analysis.bytes_in_flight", ""))
        if bif is not None and bif >= 0:
            bif_kb.append(bif / 1024.0)

        ack_rtt = _to_float(row.get("tcp.analysis.ack_rtt", ""))
        if ack_rtt is not None and ack_rtt >= 0:
            rtt_ms = ack_rtt * 1000.0
            ack_rtts_ms.append(rtt_ms)
            queue_delays_ms.append(max(0.0, rtt_ms - base_rtt_ms))

        if _is_truthy(row.get("tcp.analysis.retransmission", "")):
            retrans_count += 1
        if _is_truthy(row.get("tcp.analysis.fast_retransmission", "")):
            fast_retrans_count += 1
        if _is_truthy(row.get("tcp.analysis.duplicate_ack", "")):
            dup_ack_count += 1

    total_packets = len(rows)
    total_bytes = sum(frame_lens)
    duration_s = (max(epochs) - min(epochs)) if len(epochs) >= 2 else 0.0
    goodput_mbps = (total_bytes * 8.0 / (duration_s * 1_000_000.0)) if duration_s > 0 else 0.0
    retrans_rate_pct = (retrans_count / total_packets * 100.0) if total_packets > 0 else 0.0

    summary: Dict[str, Any] = {
        "total_tcp_packets": total_packets,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / 1_000_000.0, 4),
        "duration_s": round(duration_s, 4),
        "wire_throughput_mbps": round(goodput_mbps, 4),
        "base_rtt_ms": base_rtt_ms,
        "retransmissions": retrans_count,
        "fast_retransmissions": fast_retrans_count,
        "duplicate_acks": dup_ack_count,
        "retransmission_rate_pct": round(retrans_rate_pct, 4),
        "bytes_in_flight_kb": _summarize(bif_kb),
        "tcp_window_size_kb": _summarize(win_sizes_kb),
        "ack_rtt_ms": _summarize(ack_rtts_ms),
        "queue_delay_est_ms": _summarize(queue_delays_ms),
        "inter_packet_delta_ms": _summarize(deltas_ms),
    }
    if bg_packet_count is not None:
        summary["background_udp_packets"] = bg_packet_count
    return summary


def format_latex_table(summary: Dict[str, Any]) -> str:
    """Sinh đoạn mã bảng LaTeX hoàn chỉnh sẵn sàng dán vào Mục 2.5.5."""
    bif = summary["bytes_in_flight_kb"]
    win = summary["tcp_window_size_kb"]
    rtt = summary["ack_rtt_ms"]
    qd = summary["queue_delay_est_ms"]
    dt = summary["inter_packet_delta_ms"]

    def _fmt(val: float) -> str:
        return f"{val:.2f}".replace(".", "{,}")

    lines = [
        r"\begin{table}[H]",
        r"\centering",
        r"\renewcommand{\arraystretch}{1.15}",
        r"\setlength{\tabcolsep}{5pt}",
        r"\caption{Kết quả trích xuất gói tin \texttt{tshark} của luồng workload KB5 (\texttt{tcp.port == 5001})}",
        r"\label{tab:kb5-tshark}",
        r"\begin{tabularx}{\textwidth}{|L{5.6cm}|>{\raggedright\arraybackslash}X|}",
        r"\hline",
        r"\textbf{Chỉ số gói tin (\texttt{tshark})} & \textbf{Giá trị đo từ tệp \texttt{.pcap}} \\",
        r"\hline",
        f"Tổng gói TCP / Dữ liệu bắt được & ${summary['total_tcp_packets']}$ gói / ${_fmt(summary['total_mb'])}\\text{{ MB}}$ \\\\ \\hline",
        f"Thông lượng tầng liên kết (wire) & ${_fmt(summary['wire_throughput_mbps'])}\\text{{ Mbps}}$ trong ${_fmt(summary['duration_s'])}\\text{{ s}}$ \\\\ \\hline",
        f"Bytes in Flight (xấp xỉ CWND, KB) & TB ${_fmt(bif['mean'])}$ \\,|\\, $P_{{95}} = {_fmt(bif['p95'])}$ \\,|\\, Max ${_fmt(bif['max'])}$ \\\\ \\hline",
        f"Cửa sổ nhận TCP Window (KB) & Min ${_fmt(win['min'])}$ \\,|\\, TB ${_fmt(win['mean'])}$ \\,|\\, Max ${_fmt(win['max'])}$ \\\\ \\hline",
        f"Truyền lại / Fast Retrans / DupACK & ${summary['retransmissions']}$ (${_fmt(summary['retransmission_rate_pct'])}\\%$) / ${summary['fast_retransmissions']}$ / ${summary['duplicate_acks']}$ \\\\ \\hline",
        f"ACK RTT (ms) & Min ${_fmt(rtt['min'])}$ \\,|\\, TB ${_fmt(rtt['mean'])}$ \\,|\\, $P_{{95}} = {_fmt(rtt['p95'])}$ \\,|\\, Max ${_fmt(rtt['max'])}$ \\\\ \\hline",
        f"Trễ hàng đợi ước lượng ($\\text{{ACK RTT}} - {_fmt(summary['base_rtt_ms'])}\\text{{ ms}}$) & TB ${_fmt(qd['mean'])}\\text{{ ms}}$ \\,|\\, $P_{{95}} = {_fmt(qd['p95'])}\\text{{ ms}}$ \\,|\\, Max ${_fmt(qd['max'])}\\text{{ ms}}$ \\\\ \\hline",
        f"Giãn cách gói \\texttt{{frame.time\\_delta}} (ms) & TB ${_fmt(dt['mean'])}$ \\,|\\, $P_{{95}} = {_fmt(dt['p95'])}$ \\,|\\, Max ${_fmt(dt['max'])}$ \\\\ \\hline",
        r"\end{tabularx}",
        r"\end{table}",
    ]
    return "\n".join(lines)


def write_detail_csv(rows: Sequence[Dict[str, str]], out_csv: Path) -> None:
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=TSHARK_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in TSHARK_FIELDS})


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Phân tích gói tin KB5 bằng tshark (hoặc từ TSV đã trích xuất)."
    )
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pcap", help="Đường dẫn tệp .pcap/.pcapng cần phân tích")
    src.add_argument("--from-tsv", help="Đường dẫn tệp TSV đã trích xuất từ tshark")
    ap.add_argument(
        "--filter",
        default="tcp.port == 5001",
        help="Display filter cho luồng workload (mặc định: 'tcp.port == 5001')",
    )
    ap.add_argument(
        "--bg-filter",
        default="udp.port == 5202",
        help="Display filter đếm gói lưu lượng nền (mặc định: 'udp.port == 5202')",
    )
    ap.add_argument(
        "--base-rtt-ms",
        type=float,
        default=20.0,
        help="RTT nền cấu hình trên netem để ước lượng queue delay (mặc định: 20.0 ms)",
    )
    ap.add_argument("--out-json", default=None, help="Ghi tóm tắt thống kê ra tệp JSON")
    ap.add_argument("--out-csv", default=None, help="Xuất bảng gói tin chi tiết ra tệp CSV")
    ap.add_argument("--no-latex", action="store_true", help="Không in đoạn bảng LaTeX ra stdout")
    return ap.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)

    bg_count: Optional[int] = None
    if args.pcap:
        pcap_path = Path(args.pcap)
        if not pcap_path.is_file():
            print(f"LỖI: Không tìm thấy tệp pcap: {pcap_path}", file=sys.stderr)
            return 1
        rows = run_tshark_fields(pcap_path, args.filter)
        bg_count = count_background_packets(pcap_path, args.bg_filter)
    else:
        tsv_path = Path(args.from_tsv)
        if not tsv_path.is_file():
            print(f"LỖI: Không tìm thấy tệp TSV: {tsv_path}", file=sys.stderr)
            return 1
        rows = parse_tsv_lines(tsv_path.read_text(encoding="utf-8").splitlines())

    summary = analyze_rows(rows, base_rtt_ms=args.base_rtt_ms, bg_packet_count=bg_count)

    if args.out_csv:
        write_detail_csv(rows, Path(args.out_csv))

    if args.out_json:
        out_json = Path(args.out_json)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print("=== TÓM TẮT PHÂN TÍCH PCAP (KB5) ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))

    if not args.no_latex:
        print("\n=== BẢNG LATEX CHO MỤC 2.5.5 ===")
        print(format_latex_table(summary))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
