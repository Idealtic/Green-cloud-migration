#!/usr/bin/env bash
# =====================================================================
# scripts/capture_kb5_pcap.sh — Bắt gói tin KB5 (tcpdump) & trích xuất tshark
# Phụ trách: Cao Văn Phú (nhánh feat/socket-engine)
#
# Mục đích:
#   1. Tự động chạy 1 phiên di trú workload 100 MB (dc1 -> dc2) dưới điều kiện
#      KB5 (tc netem + lưu lượng nền UDP 40 Mbps cổng 5202) đồng thời bắt gói
#      bằng tcpdump trên card wan_14 của router-r4-firewall (phía TRƯỚC egress
#      tc netem trên wan_24, đảm bảo tcp.analysis.ack_rtt bao trọn 20 ms + queue_delay).
#   2. Copy tệp trace từ /tmp/kb5_trace.pcap trong r4 ra results/pcap/kb5_trace.pcap
#      trên host (container r4 không mount .:/app), cắt tệp mẫu nhẹ
#      results/pcap/kb5_sample.pcap (2.000 gói đầu) để lưu GitHub.
#   3. Chạy src/analyze_pcap.py (--stream-mode largest) bằng tshark ngay trong
#      container dc1 để xuất results/pcap/kb5_tshark_summary.json, CSV chi tiết
#      và bảng LaTeX cho Mục 2.5.5.
#
# Cách dùng (chạy trên máy host Linux/WSL2 có Docker đang chạy):
#   bash scripts/capture_kb5_pcap.sh run
#   bash scripts/capture_kb5_pcap.sh analyze results/pcap/kb5_trace.pcap
#   bash scripts/capture_kb5_pcap.sh sample results/pcap/kb5_trace.pcap 2000
# =====================================================================
set -euo pipefail
export MSYS_NO_PATHCONV=1

R4="${R4_CONTAINER:-router-r4-firewall}"
DC1="${DC1_CONTAINER:-dc1}"
DC2="${DC2_CONTAINER:-dc2}"
DC1_IP="${DC1_IP:-10.0.1.2}"
DC2_IP="${DC2_IP:-10.0.2.2}"
NET_WAN14="${NET_WAN14:-10.10.14.}"
WORKLOAD_PORT="${WORKLOAD_PORT:-5001}"
BG_PORT="${BG_PORT:-5202}"
SIZE_MB="${SIZE_MB:-100}"
SAMPLE_PACKETS="${SAMPLE_PACKETS:-2000}"

R4_TMP_PCAP="/tmp/kb5_trace.pcap"
HOST_FULL_PCAP="results/pcap/kb5_trace.pcap"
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

stop_tcpdump_r4() {
  docker exec "$R4" pkill -INT -f "tcpdump.*kb5_trace" 2>/dev/null || true
  local i=0
  while [ "$i" -lt 25 ]; do
    if ! docker exec "$R4" pgrep -f "tcpdump.*kb5_trace" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.2
    i=$((i + 1))
  done
  docker exec "$R4" pkill -KILL -f "tcpdump.*kb5_trace" 2>/dev/null || true
}

cleanup() {
  stop_tcpdump_r4 || true
  docker exec "$R4" rm -f "$R4_TMP_PCAP" 2>/dev/null || true
  docker exec "$DC2" pkill -f "receiver.py.*${WORKLOAD_PORT}" 2>/dev/null || true
  PORT="$BG_PORT" bash scripts/run_background_traffic.sh stop >/dev/null 2>&1 || true
  bash scripts/tc_netem.sh clear >/dev/null 2>&1 || true
}

make_sample() {
  local src_pcap="$1"
  local count="${2:-$SAMPLE_PACKETS}"
  check_container_running "$DC1"
  echo "==> Đang trích xuất ${count} gói TCP cổng ${WORKLOAD_PORT} đầu tiên sang ${SAMPLE_PCAP}..."
  docker exec "$DC1" tcpdump -r "$src_pcap" -c "$count" -w "$SAMPLE_PCAP" "tcp port ${WORKLOAD_PORT}"
}

run_analyze() {
  local target_pcap="$1"
  check_container_running "$DC1"
  echo "==> Đang phân tích ${target_pcap} bằng tshark (stream-mode=largest)..."
  docker exec "$DC1" python3 /app/src/analyze_pcap.py \
    --pcap "$target_pcap" \
    --filter "tcp.port == ${WORKLOAD_PORT}" \
    --bg-filter "udp.port == ${BG_PORT}" \
    --stream-mode largest \
    --base-rtt-ms 20.0 \
    --out-json "$SUMMARY_JSON" \
    --out-csv "$DETAIL_CSV"
}

run_capture() {
  check_container_running "$R4"
  check_container_running "$DC1"
  check_container_running "$DC2"

  local if_wan14
  if_wan14="$(iface_of_r4 "$NET_WAN14")"
  if [ -z "$if_wan14" ]; then
    echo "LỖI: Không tìm thấy card wan_14 ($NET_WAN14) trên $R4." >&2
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

  echo "==> [4/6] Bắt đầu tcpdump trên ${R4}:${if_wan14} (trước netem wan_24) -> ${R4_TMP_PCAP}..."
  docker exec "$R4" pkill -f "tcpdump.*kb5_trace" 2>/dev/null || true
  docker exec "$R4" rm -f "$R4_TMP_PCAP"
  docker exec -d "$R4" tcpdump -Z root -i "$if_wan14" -s 128 -n \
    "host ${DC1_IP} and host ${DC2_IP} and (tcp port ${WORKLOAD_PORT} or udp port ${BG_PORT})" \
    -w "$R4_TMP_PCAP"
  sleep 1

  echo "==> [5/6] Truyền workload ${SIZE_MB} MB từ ${DC1} (${DC1_IP}) -> ${DC2} (${DC2_IP})..."
  docker exec "$DC1" python3 /app/src/sender.py \
    --host "$DC2_IP" \
    --port "$WORKLOAD_PORT" \
    --size-mb "$SIZE_MB" \
    --target-dc dc2

  sleep 1
  echo "==> [6/6] Dừng tcpdump, copy tệp ra host, tạo file mẫu và phân tích tshark..."
  stop_tcpdump_r4
  docker cp "${R4}:${R4_TMP_PCAP}" "$HOST_FULL_PCAP"
  docker exec "$R4" rm -f "$R4_TMP_PCAP" 2>/dev/null || true

  cleanup
  trap - EXIT

  make_sample "$FULL_PCAP" "$SAMPLE_PACKETS"
  run_analyze "$FULL_PCAP"

  echo "==> Hoàn tất! Kết quả lưu tại:"
  echo "    - Trace đầy đủ (local): ${HOST_FULL_PCAP}"
  echo "    - File mẫu (commit Git): results/pcap/kb5_sample.pcap"
  echo "    - Thống kê JSON:         results/pcap/kb5_tshark_summary.json"
  echo "    - Chi tiết CSV:          results/pcap/kb5_tshark_packets.csv"
}

usage() {
  echo "Cách dùng:" >&2
  echo "  bash $0 run                                    # Chạy KB5 + bắt pcap trên r4:wan_14 + phân tích tshark" >&2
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
