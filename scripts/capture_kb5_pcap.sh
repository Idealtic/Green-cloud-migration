#!/usr/bin/env bash
# =====================================================================
# scripts/capture_kb5_pcap.sh — Bắt gói tin KB5 (tcpdump) & trích xuất tshark
# Phụ trách: Cao Văn Phú (nhánh feat/socket-engine)
#
# Mục đích:
#   1. Tự động chạy 1 phiên di trú workload 100 MB (dc1 -> dc2) dưới điều kiện
#      KB5 (tc netem + lưu lượng nền UDP 40 Mbps cổng 5202) đồng thời bắt gói
#      bằng tcpdump trên card wan_24 của router-r4-firewall.
#   2. Tạo tệp mẫu nhẹ results/pcap/kb5_sample.pcap (2.000 gói đầu) để lưu GitHub
#      (đã được whitelist trong .gitignore) và giữ trace đầy đủ kb5_trace.pcap cục bộ.
#   3. Chạy src/analyze_pcap.py bằng tshark ngay trong container dc1 để xuất
#      results/pcap/kb5_tshark_summary.json, CSV chi tiết và bảng LaTeX cho Mục 2.5.5.
#
# Cách dùng (chạy trên máy host Linux/WSL2 có Docker đang chạy):
#   bash scripts/capture_kb5_pcap.sh run
#   bash scripts/capture_kb5_pcap.sh analyze results/pcap/kb5_trace.pcap
#   bash scripts/capture_kb5_pcap.sh sample results/pcap/kb5_trace.pcap 2000
# =====================================================================
set -euo pipefail

R4="${R4_CONTAINER:-router-r4-firewall}"
DC1="${DC1_CONTAINER:-dc1}"
DC2="${DC2_CONTAINER:-dc2}"
DC2_IP="${DC2_IP:-10.0.2.2}"
NET_DC2="${NET_DC2:-10.10.24.}"
WORKLOAD_PORT="${WORKLOAD_PORT:-5001}"
BG_PORT="${BG_PORT:-5202}"
SIZE_MB="${SIZE_MB:-100}"
SAMPLE_PACKETS="${SAMPLE_PACKETS:-2000}"

FULL_PCAP="/app/results/pcap/kb5_trace.pcap"
SAMPLE_PCAP="/app/results/pcap/kb5_sample.pcap"
SUMMARY_JSON="/app/results/pcap/kb5_tshark_summary.json"
DETAIL_CSV="/app/results/pcap/kb5_tshark_packets.csv"

check_container_running() {
  local name="$1"
  if ! docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null | grep -q "true"; then
    echo "LỖI: Container '$name' chưa chạy. Hãy bật hạ tầng trước: docker compose up -d" >&2
    exit 2
  fi
}

iface_of_r4() {
  docker exec "$R4" ip -o -4 addr show | awk -v p="$1" 'index($4, p) == 1 { split($2, a, "@"); print a[1] }'
}

cleanup() {
  docker exec "$R4" pkill -INT -f "tcpdump.*kb5_trace" 2>/dev/null || true
  docker exec "$DC2" pkill -f "receiver.py.*${WORKLOAD_PORT}" 2>/dev/null || true
  PORT="$BG_PORT" bash scripts/run_background_traffic.sh stop >/dev/null 2>&1 || true
}

make_sample() {
  local src_pcap="$1"
  local count="${2:-$SAMPLE_PACKETS}"
  check_container_running "$DC1"
  echo "==> Đang trích xuất ${count} gói đầu sang ${SAMPLE_PCAP}..."
  docker exec "$DC1" tcpdump -r "$src_pcap" -c "$count" -w "$SAMPLE_PCAP"
}

run_analyze() {
  local target_pcap="$1"
  check_container_running "$DC1"
  echo "==> Đang phân tích ${target_pcap} bằng tshark..."
  docker exec "$DC1" python3 /app/src/analyze_pcap.py \
    --pcap "$target_pcap" \
    --filter "tcp.port == ${WORKLOAD_PORT}" \
    --bg-filter "udp.port == ${BG_PORT}" \
    --base-rtt-ms 20.0 \
    --out-json "$SUMMARY_JSON" \
    --out-csv "$DETAIL_CSV"
}

run_capture() {
  check_container_running "$R4"
  check_container_running "$DC1"
  check_container_running "$DC2"

  local if_dc2
  if_dc2="$(iface_of_r4 "$NET_DC2")"
  if [ -z "$if_dc2" ]; then
    echo "LỖI: Không tìm thấy card wan_24 ($NET_DC2) trên $R4." >&2
    exit 2
  fi

  trap cleanup EXIT
  mkdir -p results/pcap

  echo "==> [1/6] Áp cấu hình tc netem KB5..."
  bash scripts/tc_netem.sh KB5

  echo "==> [2/6] Bật lưu lượng nền UDP iperf3 (port ${BG_PORT})..."
  PORT="$BG_PORT" bash scripts/run_background_traffic.sh start

  echo "==> [3/6] Bật receiver.py trên ${DC2} (port ${WORKLOAD_PORT})..."
  docker exec "$DC2" pkill -f "receiver.py" 2>/dev/null || true
  docker exec -d "$DC2" python3 /app/src/receiver.py --port "$WORKLOAD_PORT"
  sleep 1

  echo "==> [4/6] Bắt đầu tcpdump trên ${R4}:${if_dc2} -> ${FULL_PCAP}..."
  docker exec "$R4" pkill -f "tcpdump.*kb5_trace" 2>/dev/null || true
  docker exec -d "$R4" tcpdump -i "$if_dc2" -s 128 -n \
    "(tcp port ${WORKLOAD_PORT} or udp port ${BG_PORT})" -w "$FULL_PCAP"
  sleep 1

  echo "==> [5/6] Truyền workload ${SIZE_MB} MB từ ${DC1} -> ${DC2} (${DC2_IP})..."
  docker exec "$DC1" python3 /app/src/sender.py \
    --host "$DC2_IP" \
    --port "$WORKLOAD_PORT" \
    --size-mb "$SIZE_MB" \
    --target-dc dc2

  sleep 1
  echo "==> [6/6] Dừng tcpdump, tạo file mẫu và chạy phân tích tshark..."
  docker exec "$R4" pkill -INT -f "tcpdump.*kb5_trace" 2>/dev/null || true
  sleep 1
  cleanup
  trap - EXIT

  make_sample "$FULL_PCAP" "$SAMPLE_PACKETS"
  run_analyze "$FULL_PCAP"

  echo "==> Hoàn tất! Kết quả lưu tại:"
  echo "    - Trace đầy đủ (local): results/pcap/kb5_trace.pcap"
  echo "    - File mẫu (commit Git): results/pcap/kb5_sample.pcap"
  echo "    - Thống kê JSON:         results/pcap/kb5_tshark_summary.json"
  echo "    - Chi tiết CSV:          results/pcap/kb5_tshark_packets.csv"
}

usage() {
  echo "Cách dùng:" >&2
  echo "  bash $0 run                                    # Chạy KB5 + bắt pcap + phân tích tshark" >&2
  echo "  bash $0 analyze <pcap_path_in_container>       # Phân tích file pcap sẵn có" >&2
  echo "  bash $0 sample <pcap_path_in_container> [N]    # Cắt N gói đầu ra kb5_sample.pcap" >&2
  exit 1
}

[ "$#" -ge 1 ] || usage
CMD="$(echo "$1" | tr '[:upper:]' '[:lower:]')"
case "$CMD" in
  run)
    run_capture ;;
  analyze)
    [ "$#" -eq 2 ] || usage
    run_analyze "$2" ;;
  sample)
    [ "$#" -ge 2 ] || usage
    make_sample "$2" "${3:-$SAMPLE_PACKETS}" ;;
  *)
    usage ;;
esac
