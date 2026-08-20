#!/usr/bin/env bash
set -euo pipefail

readonly docker_bridge_interface="${2:-}"
readonly docker_source_cidr="${3:-}"
readonly otlp_port="4318"
readonly -a allow_rule=(
  -i "$docker_bridge_interface"
  -s "$docker_source_cidr"
  -p tcp
  --dport "$otlp_port"
  -j ACCEPT
)
readonly -a reject_rule=(
  -p tcp
  --dport "$otlp_port"
  -j REJECT
  --reject-with tcp-reset
)

[[ "$docker_bridge_interface" =~ ^br-[0-9a-f]{12}$ ]] || {
  echo "invalid Docker bridge interface" >&2
  exit 2
}
[[ "$docker_source_cidr" =~ ^172\.30\.[12]\.0/24$ ]] || {
  echo "invalid Docker source CIDR" >&2
  exit 2
}

case "${1:-}" in
  start)
    while iptables -C INPUT "${allow_rule[@]}" >/dev/null 2>&1; do
      iptables -D INPUT "${allow_rule[@]}"
    done
    while iptables -C INPUT "${reject_rule[@]}" >/dev/null 2>&1; do
      iptables -D INPUT "${reject_rule[@]}"
    done
    iptables -I INPUT 1 "${reject_rule[@]}"
    iptables -I INPUT 1 "${allow_rule[@]}"
    ;;
  stop)
    while iptables -C INPUT "${allow_rule[@]}" >/dev/null 2>&1; do
      iptables -D INPUT "${allow_rule[@]}"
    done
    while iptables -C INPUT "${reject_rule[@]}" >/dev/null 2>&1; do
      iptables -D INPUT "${reject_rule[@]}"
    done
    ;;
  *)
    echo "usage: $0 start|stop <bridge-interface> <source-cidr>" >&2
    exit 2
    ;;
esac
