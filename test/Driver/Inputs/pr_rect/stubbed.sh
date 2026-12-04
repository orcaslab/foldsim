#!/bin/bash
# stubbed.sh CMD ARGS...: CMD with stand-ins for v++, vivado and xclbinutil first on PATH (they fail).
PATH=$(cd "$(dirname "$0")" && pwd)/stub:$PATH exec "$@"
