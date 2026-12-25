#!/bin/bash
# サーバーで再生リストのプログラムを動かす入口。
#   playlist.sh login / create / use <URL> / status / run
set -eu
app=$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)
env_file=${IMAS_BOTS_ENV:-$HOME/.config/imas-bots/env}
if [ -f "$env_file" ]; then
  set -a
  . "$env_file"
  set +a
fi
export IMAS_YTM_STATE_DIR=${IMAS_YTM_STATE_DIR:-$HOME/.local/share/imas-bots}
export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1
case "${1:-}" in
  run | create | use)  # 記録を書き換えるものは、同時に 1 つだけ
    exec 9> "$IMAS_YTM_STATE_DIR/playlist.lock"
    if ! flock -n 9; then
      echo "再生リストのほかの処理が動いています。終わってからもう一度実行してください" >&2
      [ "$1" = run ] && exit 0
      exit 1
    fi
    ;;
esac
cd "$app"
exec .venv/bin/python -m imas_playlist "$@"
