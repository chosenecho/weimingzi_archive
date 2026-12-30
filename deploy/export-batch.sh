#!/bin/sh
# The feed key can read exactly one public artifact and cannot choose a path.
set -eu
batch=/var/lib/wmz-release/.state/live/public.tar.gz
if [ -f "$batch" ]; then
    exec /usr/bin/cat -- "$batch"
else
    printf 'NO_BATCH\n'
fi
