#!/bin/bash
# サーバーでボットを動かす入口。設定（Webhook URL）と既読の記録の場所を決めて imas_ytm を実行する。
#   run.sh test-webhook / run.sh check / run.sh status / run.sh run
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
if [ "${1:-}" = run ]; then
  # 同時に 2 つ動くと、同じリリースを 2 回通知する。手動の実行と定期実行が重なったら、後の方をやめる
  exec 9> "$IMAS_YTM_STATE_DIR/lock"
  if ! flock -n 9; then
    echo "ほかの実行が動いているため、今回は何もしません" >&2
    exit 0
  fi
fi
if [ "${1:-}" = pool-existing ]; then
  exec 9> "$IMAS_YTM_STATE_DIR/pool.lock"
  if ! flock -n 9; then
    echo "既存の曲を控える処理が、すでに動いています" >&2
    exit 0
  fi
fi
cd "$app"
exec .venv/bin/python -m imas_ytm "$@"
