#!/bin/bash
# 実行のたびに systemd が呼ぶ（ExecStopPost）。既読の記録を曜日ごとに控え、ボット自身が知らせられない
# 失敗（途中で落ちた、時間切れ、メモリ不足、警告用の Webhook の削除など）を Discord に知らせる（12 時間に 1 回まで）。
set -u
state=${IMAS_YTM_STATE_DIR:-$HOME/.local/share/imas-bots}
if [ "${SERVICE_RESULT:-}" = success ]; then
  mkdir -p "$state/backup"
  cp -f "$state/seen.json" "$state/backup/seen-$(date +%u).json"
  exit 0
fi
env_file=${IMAS_BOTS_ENV:-$HOME/.config/imas-bots/env}
[ -f "$env_file" ] && . "$env_file"
url=${DISCORD_ALERT_WEBHOOK_URL:-${DISCORD_WEBHOOK_URL:-}}
case "${SERVICE_RESULT:-}:${EXIT_STATUS:-}" in
  exit-code:3 | exit-code:4)  # 取得と配信の失敗は、警告用の宛先が使える限り、ボットが自分で知らせている
    grep -q '"alert_dead": "[^"]' "$state/seen.json" 2>/dev/null || exit 0
    url=${DISCORD_WEBHOOK_URL:-}
    ;;
  exit-code:2) url=${DISCORD_WEBHOOK_URL:-} ;;  # 設定の誤り。警告用の宛先が使えないのかもしれない
esac
[ -n "$url" ] || exit 0
mark=$state/crash-alerted
[ -n "$(find "$mark" -mmin -720 2>/dev/null)" ] && exit 0
text="⚠️ IM@S 新譜ウォッチ: 実行に失敗しました（${SERVICE_RESULT:-?} ${EXIT_STATUS:-}）。サーバーの journalctl -u imas-bots で確認してください。"
post() {  # （URL がプロセスの一覧に出ないよう、標準入力から渡す）
  printf 'url = "%s"\n' "$1" | curl -sS --fail --max-time 20 -o /dev/null -H 'Content-Type: application/json' \
    -d "{\"content\":\"$text\"}" --config -
}
main=${DISCORD_WEBHOOK_URL:-}
# 警告用の宛先に送れなければ、新譜の通知先に送る
if post "$url" || { [ -n "$main" ] && [ "$main" != "$url" ] && post "$main"; }; then touch "$mark"; fi
exit 0
