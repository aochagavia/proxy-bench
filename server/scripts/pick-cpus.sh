#!/usr/bin/env bash
# Prints N (default 2) CPUs with the lowest utilization, measured over SAMPLE_SECS (default 1), one per line.
# The CPUs are on distinct physical cores (so the picks are not SMT siblings of each other), and CPU 0 is avoided since it
# usually services the most interrupts. CPUs listed in EXCLUDE_CPUS (space/comma separated), and their SMT siblings, are skipped.
# Usage: [EXCLUDE_CPUS="3 7"] scripts/pick-cpus.sh [N]
set -euo pipefail
n="${1:-2}"
sample="${SAMPLE_SECS:-1}"

core_of() {
    echo "$(cat /sys/devices/system/cpu/cpu$1/topology/physical_package_id 2>/dev/null || echo 0):$(cat /sys/devices/system/cpu/cpu$1/topology/core_id 2>/dev/null || echo "$1")"
}
excluded_cores=" "
EXCLUDE_CPUS="${EXCLUDE_CPUS:-}"
for c in ${EXCLUDE_CPUS//,/ }; do excluded_cores+="$(core_of "$c") "; done

snapshot() { grep -E '^cpu[0-9]+ ' /proc/stat; }
a="$(snapshot)"; sleep "$sample"; b="$(snapshot)"

# per-CPU busy fraction over the sample window
paste <(echo "$a") <(echo "$b") | awk '{
    n = (NF - 2) / 2;            # fields per snapshot, minus the label
    cpu = substr($1, 4);
    busy0 = idle0 = busy1 = idle1 = 0;
    # columns: user nice system idle iowait irq softirq steal [guest guest_nice, already included in user/nice]
    for (i = 2; i <= 9 && i <= n + 1; i++) { if (i == 5 || i == 6) idle0 += $i; else busy0 += $i }
    for (i = 2; i <= 9 && i <= n + 1; i++) { j = i + n + 1; if (i == 5 || i == 6) idle1 += $j; else busy1 += $j }
    tot = (busy1 - busy0) + (idle1 - idle0);
    printf "%s %.4f\n", cpu, (tot > 0 ? (busy1 - busy0) / tot : 0);
}' | sort -k2,2n -k1,1n | while read -r cpu util; do
    [ "$cpu" = 0 ] && continue
    core="$(core_of "$cpu")"
    [[ "$excluded_cores" == *" $core "* ]] && continue
    echo "$cpu $core $util"
done | awk -v n="$n" '!seen[$2]++ && c < n { print $1; c++ }'
