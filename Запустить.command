#!/bin/zsh
cd -- "${0:A:h}" || exit
if [[ -x /opt/homebrew/bin/python3 ]]; then
    exec /opt/homebrew/bin/python3 -B -m bonit "$@"
fi
exec python3 -B -m bonit "$@"
