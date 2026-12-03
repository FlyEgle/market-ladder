#!/bin/zsh
set -eu
cd -- "${0:A:h}"
source market_ladder/launch.zsh
prepare_environment
refresh_workbench "$@"
