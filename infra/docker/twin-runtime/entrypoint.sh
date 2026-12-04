#!/bin/bash
set -euo pipefail
[[ "$LLNET_TWIN_RUNTIME" == isolated ]]
service openvswitch-switch start
exec "$@"
