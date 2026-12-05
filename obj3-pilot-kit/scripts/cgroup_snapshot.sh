#!/usr/bin/env bash
# Print one JSON object with cumulative CPU (usec) and peak memory (bytes) per
# pod in the given namespaces, plus the k3s process and node-wide CPU/steal.
# Reading cumulative counters twice (start, end) costs nothing during the run.
# Needs root on the edge node, cgroup v2, kubectl configured.
# Usage: cgroup_snapshot.sh monitoring control boutique > snap.json
set -euo pipefail

cg_read() {  # $1 = cgroup dir
  local cpu mem
  cpu=$(awk '/^usage_usec/ {print $2}' "$1/cpu.stat" 2>/dev/null || true)
  mem=$(cat "$1/memory.peak" 2>/dev/null || true)   # memory.peak needs kernel >= 5.19
  echo "{\"cpu_usec\": ${cpu:-null}, \"mem_peak\": ${mem:-null}}"
}

find_pod_cg() {  # $1 = pod UID; handles cgroupfs and systemd driver naming
  local uid="$1" uid_us="${1//-/_}"
  find /sys/fs/cgroup -maxdepth 5 -type d \( -name "pod${uid}" -o -name "*pod${uid_us}.slice" \) 2>/dev/null | head -1
}

entries=()
for ns in "$@"; do
  while read -r name uid; do
    [ -z "${name:-}" ] && continue
    dir=$(find_pod_cg "$uid")
    [ -z "$dir" ] && continue
    entries+=("\"$ns/$name\": $(cg_read "$dir")")
  done < <(kubectl get pods -n "$ns" \
             -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.metadata.uid}{"\n"}{end}' 2>/dev/null || true)
done

read -r _ user nice system idle iowait irq softirq steal _ < <(grep '^cpu ' /proc/stat)
k3s_cg=/sys/fs/cgroup/system.slice/k3s.service
k3s_json=null
[ -d "$k3s_cg" ] && k3s_json=$(cg_read "$k3s_cg")

pods_json=$(IFS=,; echo "${entries[*]:-}")
cat <<EOF
{"ts": $(date +%s.%N),
 "node_jiffies": {"busy": $((user+nice+system+irq+softirq)), "idle": $((idle+iowait)), "steal": ${steal}},
 "k3s": ${k3s_json},
 "pods": {${pods_json}}}
EOF
