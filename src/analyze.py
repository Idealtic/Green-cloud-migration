"""
src/analyze.py
--------------
Đọc 5 file CSV thực nghiệm (results/csv/kb1.csv -> kb5.csv), tính Mean/Std theo
(kịch bản x chiến lược), xuất bảng tổng hợp và vẽ biểu đồ so sánh 3 chiến lược.

Cách chạy (từ thư mục gốc của repo):
    python src/analyze.py                  # dùng dữ liệu thật trong results/csv/
    python src/analyze.py --demo           # dùng dữ liệu GIẢ để thử code (không đụng results/csv/)
    python src/analyze.py --csv-dir X --out-dir Y

Đầu ra:
    results/summary_stats.csv              # bảng Mean/Std
    results/figures/*.png                  # biểu đồ (chạy --demo thì ra results/figures_demo/)
"""

import argparse
import sys
import tempfile
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # không cần màn hình, chạy được trong mọi môi trường
from matplotlib.patches import Patch
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

try:
    from interfaces import CSV_HEADER
except ImportError:
    from src.interfaces import CSV_HEADER

REPO_ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = ["KB1", "KB2", "KB3", "KB4", "KB5"]
STRATEGIES = ["Proposed", "Baseline_A", "Baseline_B"]
BASE_WORKLOAD_MB = 100.0
STRATEGY_COLORS = {"Proposed": "#2a7fbf", "Baseline_A": "#3a9d5d", "Baseline_B": "#d9822b"}
SCENARIO_LABELS = {
    "KB1": "KB1\nMạng lý tưởng",
    "KB2": "KB2\nBăng thông thấp",
    "KB3": "KB3\nRTT cao",
    "KB4": "KB4\nWorkload (100 MB)",
    "KB5": "KB5\nNhiễu mạng nền",
}

# cột -> (nhãn trục, tên file). Mean/Std được tính cho đúng các cột này.
METRICS = {
    "migration_time_s": ("Tổng thời gian di trú / lần lặp (s)", "migration_time"),
    "throughput_mbps": ("Thông lượng WAN khi di trú (Mbps)", "throughput"),
    "rtt_ms": ("RTT WAN khi di trú (ms)", "rtt"),
    "packet_loss_rate": ("Tỉ lệ mất gói khi di trú (%)", "packet_loss"),
    "green_energy_kw": ("Công suất xanh trung bình (kW)", "green_energy"),
    "ping_pong_count": ("Số lần ping-pong / lần lặp", "ping_pong"),
}

# Các chỉ số mạng WAN chỉ có ý nghĩa khi thực sự truyền workload (decision == "MIGRATE");
# các dòng STAY chỉ mang giá trị cục bộ giả định (rtt=0, throughput=1000) nên phải loại ra.
WAN_ONLY_METRICS = ("rtt_ms", "throughput_mbps", "packet_loss_rate")


# ------------------------------------------------------------------------------
# 1. ĐỌC VÀ KIỂM TRA DỮ LIỆU
# ------------------------------------------------------------------------------
def load_data(csv_dir: Path) -> pd.DataFrame:
    """Đọc kb1..kb5.csv; file nào thiếu thì cảnh báo và bỏ qua. Dừng nếu sai tên cột."""
    frames = []
    for sc in SCENARIOS:
        path = csv_dir / f"{sc.lower()}.csv"
        if not path.exists():
            print(f"[CẢNH BÁO] Chưa có {path.name}, bỏ qua {sc}.")
            continue
        df = pd.read_csv(path)
        missing = [c for c in CSV_HEADER if c not in df.columns]
        if missing:
            sys.exit(f"[LỖI] {path.name} thiếu cột: {missing}. Cần đúng CSV_HEADER trong interfaces.py.")
        frames.append(df[CSV_HEADER])

    if not frames:
        sys.exit(f"[LỖI] Không tìm thấy file kb*.csv nào trong {csv_dir}.")

    data = pd.concat(frames, ignore_index=True)

    unknown = sorted(set(data["strategy"]) - set(STRATEGIES))
    if unknown:
        print(f"[CẢNH BÁO] Tên chiến lược lạ (sẽ không vẽ): {unknown}. Mong đợi: {STRATEGIES}")

    numeric = list(METRICS) + ["workload_size_mb", "iteration"]
    for col in numeric:
        data[col] = pd.to_numeric(data[col], errors="coerce")
    bad = data[numeric].isna().sum()
    bad = bad[bad > 0]
    if not bad.empty:
        print(f"[CẢNH BÁO] Có ô rỗng/không phải số (sẽ bị bỏ khỏi Mean/Std):\n{bad.to_string()}")
    return data


# ------------------------------------------------------------------------------
# 2. TÍNH MEAN / STD
# ------------------------------------------------------------------------------
def summarize(data: pd.DataFrame) -> pd.DataFrame:
    """Tính Mean, Std (ddof=1) theo đúng đơn vị thực nghiệm của đề bài:

    1. Gom theo từng lần lặp độc lập (scenario, workload_size_mb, strategy, iteration):
       - migration_time_s : TỔNG thời gian di trú trong mỗi lần lặp (STAY cả lượt -> 0 s).
       - green_energy_kw  : TRUNG BÌNH công suất xanh tại DC giữ workload qua các chu kỳ.
       - ping_pong_count  : Giá trị tích lũy CUỐI CÙNG của mỗi lần lặp.
       Sau đó tính Mean / Std theo từng nhóm (scenario, workload_size_mb, strategy) qua n=5
       lần lặp (riêng KB4 tách riêng 3 mức 100 / 500 / 1000 MB để tránh Std giả).
    2. Các chỉ số mạng WAN (rtt_ms, throughput_mbps, packet_loss_rate):
       - CHỈ tính trên các lượt thực sự di trú qua WAN (decision == "MIGRATE") để không
         trộn giá trị cục bộ giả định (rtt=0 ms, throughput=1000 Mbps) của các bước STAY.
    """
    group_keys = ["scenario", "workload_size_mb", "strategy"]
    run_keys = group_keys + ["iteration"]
    per_run = (
        data.groupby(run_keys, sort=False, dropna=False)
        .agg(
            migration_time_s=("migration_time_s", lambda s: s.sum(min_count=1)),
            green_energy_kw=("green_energy_kw", "mean"),
            ping_pong_count=("ping_pong_count", "last"),
        )
        .reset_index()
    )

    grouped_runs = per_run.groupby(group_keys, sort=False)
    out = grouped_runs.size().rename("n").to_frame()

    # Tổng số lượt truyền WAN thật và tỉ lệ chu kỳ quyết định MIGRATE
    all_grouped = data.groupby(group_keys, sort=False)
    out["n_migrate"] = all_grouped["decision"].apply(lambda s: int((s == "MIGRATE").sum()))
    out["migrate_rate"] = all_grouped["decision"].apply(lambda s: float((s == "MIGRATE").mean()))

    # Thống kê cho nhóm chỉ số theo lần lặp (n=5) và nhóm chỉ số WAN-only (decision == "MIGRATE")
    mig_grouped = data[data["decision"] == "MIGRATE"].groupby(group_keys, sort=False)
    for col in METRICS:
        src = mig_grouped[col] if col in WAN_ONLY_METRICS else grouped_runs[col]
        out[f"{col}_mean"] = src.mean()
        out[f"{col}_std"] = src.std(ddof=1)  # n<=1 -> NaN, được xử lý lúc vẽ

    # Đưa migrate_rate về cuối bảng cho dễ đọc
    ordered_cols = ["n", "n_migrate"] + [
        f"{col}_{stat}" for col in METRICS for stat in ("mean", "std")
    ] + ["migrate_rate"]
    out = out[ordered_cols].reset_index()

    order_s = {s: i for i, s in enumerate(SCENARIOS)}
    order_t = {s: i for i, s in enumerate(STRATEGIES)}
    out["_s_ord"] = out["scenario"].map(order_s).fillna(99)
    out["_t_ord"] = out["strategy"].map(order_t).fillna(99)
    out = out.sort_values(["_s_ord", "workload_size_mb", "_t_ord"]).drop(columns=["_s_ord", "_t_ord"])

    # Nếu mọi kích thước workload đều là số nguyên (100, 500, 1000) thì xuất gọn dạng nguyên
    valid_sizes = out["workload_size_mb"].dropna()
    if not valid_sizes.empty and (valid_sizes % 1 == 0).all():
        out["workload_size_mb"] = out["workload_size_mb"].astype("Int64")

    return out.reset_index(drop=True)


def select_base_workload(summary: pd.DataFrame, base_mb: float = BASE_WORKLOAD_MB) -> pd.DataFrame:
    """Lấy đúng 1 mức workload chuẩn (mặc định 100 MB) cho mỗi kịch bản để so sánh ngang 5 KB."""
    if "workload_size_mb" not in summary.columns:
        return summary

    selected = []
    for _, grp in summary.groupby("scenario", sort=False):
        sizes = pd.to_numeric(grp["workload_size_mb"], errors="coerce")
        base_mask = np.isclose(sizes, base_mb, equal_nan=False)
        if base_mask.any():
            selected.append(grp[base_mask])
        else:
            min_size = sizes.min()
            selected.append(grp[np.isclose(sizes, min_size, equal_nan=False)])
    return pd.concat(selected, ignore_index=True) if selected else summary.iloc[0:0]


# ------------------------------------------------------------------------------
# 3. VẼ BIỂU ĐỒ
# ------------------------------------------------------------------------------
def _fmt_bar_value(val: float) -> str:
    """Định dạng gọn giá trị trên đầu cột để không tràn sang cột bên cạnh."""
    if abs(val) < 1e-9:
        return "0"
    if abs(val) >= 1000:
        return f"{val:.0f}"
    if abs(val) >= 10:
        return f"{val:.1f}"
    return f"{val:.2f}"


def plot_metric(summary: pd.DataFrame, col: str, ylabel: str, out_path: Path) -> None:
    """Cột nhóm: trục x = kịch bản (mức chuẩn 100 MB), mỗi nhóm 3 cột = 3 chiến lược, thanh sai số = Std."""
    summary = select_base_workload(summary)
    scenarios = [s for s in SCENARIOS if s in set(summary["scenario"])]
    strategies = [s for s in STRATEGIES if s in set(summary["strategy"])]
    width = 0.8 / max(len(strategies), 1)
    x = np.arange(len(scenarios))

    # Kiểm tra dải giá trị dương để bật thang log cho throughput khi chênh lệch > 50 lần
    # (ví dụ KB1 mạng Docker không giới hạn ~13 Gbps so với KB2 bottleneck ~10 Mbps).
    all_means = summary[f"{col}_mean"].dropna().to_numpy(dtype=float)
    pos_means = all_means[all_means > 0]
    use_log = (
        col == "throughput_mbps"
        and len(pos_means) >= 2
        and (pos_means.max() / pos_means.min() > 50.0)
    )

    fig, ax = plt.subplots(figsize=(9.2, 5.0))
    finite_tops = []
    no_mig_positions = []
    bar_labels = []

    for i, st in enumerate(strategies):
        sub = summary[summary["strategy"] == st].set_index("scenario")
        offsets = x + (i - (len(strategies) - 1) / 2) * width
        means = np.array([sub[f"{col}_mean"].get(sc, np.nan) for sc in scenarios], dtype=float)
        stds = np.array([sub[f"{col}_std"].get(sc, np.nan) for sc in scenarios], dtype=float)
        stds_clean = np.nan_to_num(stds, nan=0.0)
        valid = ~np.isnan(means)

        if valid.any():
            finite_tops.extend((means[valid] + stds_clean[valid]).tolist())

        if col in WAN_ONLY_METRICS:
            for pos, is_valid in zip(offsets, valid):
                if not is_valid:
                    no_mig_positions.append((pos, STRATEGY_COLORS[st]))

        if use_log:
            # Trên trục log chỉ vẽ các cột có giá trị > 0; kẹp nhánh dưới của thanh sai số > 0
            draw = valid & (means > 0)
            if draw.any():
                yerr_low = np.minimum(stds_clean[draw], means[draw] * 0.9)
                yerr_high = stds_clean[draw]
                ax.bar(
                    offsets[draw],
                    means[draw],
                    width,
                    yerr=[yerr_low, yerr_high],
                    capsize=3,
                    color=STRATEGY_COLORS[st],
                    edgecolor="white",
                    linewidth=0.6,
                )
        else:
            if valid.any():
                ax.bar(
                    offsets[valid],
                    means[valid],
                    width,
                    yerr=stds_clean[valid],
                    capsize=3,
                    color=STRATEGY_COLORS[st],
                    edgecolor="white",
                    linewidth=0.6,
                )

        for pos, m, s_val, is_valid in zip(offsets, means, stds_clean, valid):
            if is_valid:
                bar_labels.append((pos, m, m + s_val))

    if use_log:
        ax.set_yscale("log")
        ymin = max(0.5, float(pos_means.min()) * 0.25)
        ymax = max(finite_tops) * 4.5 if finite_tops else 100.0
        ax.set_ylim(ymin, ymax)
        stay_y = ymin * 1.15
        ylabel_display = f"{ylabel} [thang log]"
    else:
        ymax = max(finite_tops) if finite_tops else 1.0
        if ymax <= 0:
            ymax = 1.0
        ax.set_ylim(0, ymax * 1.26)
        stay_y = ymax * 0.02
        ylabel_display = ylabel

    for pos, m, top in bar_labels:
        y_text = top * 1.08 if use_log else top + ymax * 0.015
        ax.text(
            pos,
            y_text,
            _fmt_bar_value(m),
            ha="center",
            va="bottom",
            fontsize=7.5,
            color="#222222",
        )

    for pos, color in no_mig_positions:
        ax.text(
            pos,
            stay_y,
            "STAY",
            ha="center",
            va="bottom",
            fontsize=7,
            fontweight="bold",
            color=color,
            rotation=90,
            alpha=0.85,
        )

    ax.set_xlim(-0.55, len(scenarios) - 0.45)
    ax.set_xticks(x)
    ax.set_xticklabels([SCENARIO_LABELS[s] for s in scenarios])
    ax.set_ylabel(ylabel_display)
    ax.set_title(f"{ylabel}: so sánh 3 chiến lược (Mean ± Std)")
    ax.grid(axis="y", alpha=0.3, which="major")
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)
    legend_handles = [
        Patch(facecolor=STRATEGY_COLORS[st], edgecolor="white", label=st)
        for st in strategies
    ]
    ax.legend(
        handles=legend_handles,
        loc="upper right",
        ncol=len(strategies),
        frameon=False,
        fontsize=8.5,
    )
    fig.tight_layout()
    fig.savefig(out_path, dpi=200)
    plt.close(fig)


def plot_kb4_workload(summary: pd.DataFrame, out_path: Path) -> bool:
    """Biểu đồ riêng cho KB4: so sánh thời gian di trú theo từng mức kích thước workload (100/500/1000 MB)."""
    if "workload_size_mb" not in summary.columns:
        return False

    kb4 = summary[summary["scenario"] == "KB4"].copy()
    if kb4.empty:
        return False

    kb4["_size_num"] = pd.to_numeric(kb4["workload_size_mb"], errors="coerce")
    sizes = sorted(kb4["_size_num"].dropna().unique().tolist())
    if len(sizes) < 2:
        return False

    strategies = [s for s in STRATEGIES if s in set(kb4["strategy"])]
    width = 0.8 / max(len(strategies), 1)
    x = np.arange(len(sizes))

    fig, ax = plt.subplots(figsize=(8.2, 4.8))
    finite_tops = []
    bar_labels = []

    for i, st in enumerate(strategies):
        sub = kb4[kb4["strategy"] == st].set_index("_size_num")
        offsets = x + (i - (len(strategies) - 1) / 2) * width
        means = np.array([sub["migration_time_s_mean"].get(sz, np.nan) for sz in sizes], dtype=float)
        stds = np.array([sub["migration_time_s_std"].get(sz, np.nan) for sz in sizes], dtype=float)
        stds_clean = np.nan_to_num(stds, nan=0.0)
        valid = ~np.isnan(means)

        if valid.any():
            finite_tops.extend((means[valid] + stds_clean[valid]).tolist())
            ax.bar(
                offsets[valid],
                means[valid],
                width,
                yerr=stds_clean[valid],
                capsize=3,
                color=STRATEGY_COLORS[st],
                edgecolor="white",
                linewidth=0.6,
            )

        for pos, m, s_val, is_valid in zip(offsets, means, stds_clean, valid):
            if is_valid:
                bar_labels.append((pos, m, m + s_val))

    ymax = max(finite_tops) if finite_tops else 1.0
    if ymax <= 0:
        ymax = 1.0
    ax.set_ylim(0, ymax * 1.24)

    for pos, m, top in bar_labels:
        ax.text(
            pos,
            top + ymax * 0.015,
            _fmt_bar_value(m),
            ha="center",
            va="bottom",
            fontsize=8.0,
            color="#222222",
        )

    size_labels = [f"{int(sz)} MB" if float(sz).is_integer() else f"{sz:g} MB" for sz in sizes]
    ax.set_xlim(-0.55, len(sizes) - 0.45)
    ax.set_xticks(x)
    ax.set_xticklabels(size_labels)
    ax.set_xlabel("Kích thước workload")
    ax.set_ylabel("Tổng thời gian di trú / lần lặp (s)")
    ax.set_title("KB4 — Thời gian di trú theo kích thước workload (Mean ± Std)")
    ax.grid(axis="y", alpha=0.3, which="major")
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)
    legend_handles = [
        Patch(facecolor=STRATEGY_COLORS[st], edgecolor="white", label=st)
        for st in strategies
    ]
    ax.legend(
        handles=legend_handles,
        loc="upper left",
        ncol=len(strategies),
        frameon=False,
        fontsize=8.5,
    )
    fig.tight_layout()
    fig.savefig(out_path, dpi=200)
    plt.close(fig)
    return True


# ------------------------------------------------------------------------------
# 4. DỮ LIỆU GIẢ ĐỂ THỬ CODE (--demo)
# ------------------------------------------------------------------------------
def make_demo_csvs(csv_dir: Path, seed: int = 0) -> None:
    """Sinh kb1..kb5.csv giả đúng cấu trúc 5 lần lặp x 4 chu kỳ. CHỈ để thử code."""
    rng = np.random.default_rng(seed)
    base = {"KB1": (2, 900), "KB2": (20, 40), "KB3": (120, 300), "KB4": (15, 200), "KB5": (30, 120)}
    mig_prob = {"Proposed": 0.35, "Baseline_A": 0.65, "Baseline_B": 0.0}
    for sc, (rtt0, thr0) in base.items():
        sizes = [100.0, 500.0, 1000.0] if sc == "KB4" else [100.0]
        rows = []
        for size in sizes:
            for it in range(1, 6):
                for snap in range(1, 5):
                    for st in STRATEGIES:
                        do_mig = rng.random() < mig_prob[st]
                        if do_mig:
                            rtt = max(0.1, rng.normal(rtt0, rtt0 * 0.1))
                            thr = max(5.0, rng.normal(thr0, thr0 * 0.08))
                            mig_t = size * 8 / thr * (1.2 if st == "Baseline_A" else 1.0)
                            loss = abs(rng.normal(0.5, 0.3))
                            cur_dc, tgt_dc = "dc1", "dc2"
                        else:
                            rtt, thr, mig_t, loss = 0.0, 1000.0, 0.0, 0.0
                            cur_dc, tgt_dc = "dc1", "dc1"
                        pp = int(rng.poisson(1.2)) if (st == "Baseline_A" and snap == 4) else 0
                        rows.append(
                            {
                                "timestamp": f"2026-11-20T10:{snap:02d}:00",
                                "iteration": it,
                                "scenario": sc,
                                "strategy": st,
                                "current_dc": cur_dc,
                                "decision": "MIGRATE" if do_mig else "STAY",
                                "target_dc": tgt_dc,
                                "workload_size_mb": size,
                                "rtt_ms": rtt,
                                "throughput_mbps": thr,
                                "migration_time_s": mig_t,
                                "packet_loss_rate": loss,
                                "green_energy_kw": rng.normal(85 if st != "Baseline_B" else 40, 5),
                                "ping_pong_count": pp,
                            }
                        )
        pd.DataFrame(rows, columns=CSV_HEADER).to_csv(csv_dir / f"{sc.lower()}.csv", index=False)


# ------------------------------------------------------------------------------
# MAIN
# ------------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="Phân tích 5 CSV thực nghiệm và vẽ biểu đồ.")
    ap.add_argument("--csv-dir", type=Path, default=REPO_ROOT / "results" / "csv")
    ap.add_argument("--out-dir", type=Path, default=None, help="Thư mục xuất biểu đồ")
    ap.add_argument("--demo", action="store_true", help="Dùng dữ liệu giả để thử code")
    args = ap.parse_args()

    tmp = None
    if args.demo:
        tmp = tempfile.TemporaryDirectory()
        csv_dir = Path(tmp.name)
        make_demo_csvs(csv_dir)
        out_dir = args.out_dir or REPO_ROOT / "results" / "figures_demo"
        summary_path = out_dir / "summary_stats_demo.csv"
        print("[DEMO] Đang dùng dữ liệu GIẢ, không phải kết quả thực nghiệm.")
    else:
        csv_dir = args.csv_dir
        out_dir = args.out_dir or REPO_ROOT / "results" / "figures"
        summary_path = (args.out_dir / "summary_stats.csv") if args.out_dir else (REPO_ROOT / "results" / "summary_stats.csv")

    data = load_data(csv_dir)
    summary = summarize(data)

    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary.to_csv(summary_path, index=False, float_format="%.4f")
    print(f"Đã ghi bảng tổng hợp: {summary_path}")

    summary_base = select_base_workload(summary)
    n_plots = 0
    for col, (ylabel, fname) in METRICS.items():
        plot_metric(summary_base, col, ylabel, out_dir / f"{fname}.png")
        n_plots += 1
    if plot_kb4_workload(summary, out_dir / "kb4_workload_scaling.png"):
        n_plots += 1
    print(f"Đã vẽ {n_plots} biểu đồ vào: {out_dir}")

    if tmp is not None:
        tmp.cleanup()


if __name__ == "__main__":
    main()