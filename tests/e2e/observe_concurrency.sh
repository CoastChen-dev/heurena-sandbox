#!/bin/bash
# Sample box directories and box cgroups while an acceptance run is going.
#
# The claim "eight evaluations ran at once" needs evidence that eight boxes
# existed at the same moment, not just that eight results came back. Results
# returned in 0.3 s could also be eight sequential runs of a 50 ms game.
#
#   ./observe_concurrency.sh <duration-seconds>
#
# A box's cgroup lives at `isolate.slice/isolate.service/box-<id>`, not
# directly under the slice: the first version of this script counted the wrong
# level and always reported a constant.

DURATION="${1:-30}"
STEPS=$(( DURATION * 20 ))
max_boxes=0
max_cgroups=0

for _ in $(seq 1 "$STEPS"); do
    boxes=$(ls /var/lib/isolate 2>/dev/null | grep -cE '^10[0-9][0-9]$')
    cgroups=$(ls /sys/fs/cgroup/isolate.slice/isolate.service 2>/dev/null \
              | grep -cE '^box-[0-9]+$')
    procs=$(ls /proc 2>/dev/null | grep -cE '^[0-9]+$')
    if [ "$boxes" -gt "$max_boxes" ] || [ "$cgroups" -gt "$max_cgroups" ]; then
        [ "$boxes" -gt "$max_boxes" ] && max_boxes=$boxes
        [ "$cgroups" -gt "$max_cgroups" ] && max_cgroups=$cgroups
        echo "peak boxes=$max_boxes box-cgroups=$max_cgroups processes=$procs"
    fi
    sleep 0.05
done

echo "max boxes: $max_boxes   max box cgroups: $max_cgroups"