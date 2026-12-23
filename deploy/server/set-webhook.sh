#!/bin/bash
# Discord の Webhook URL を登録する。入力は画面に表示せず、本人だけが読めるファイルに保存する。
set -eu
env_file=${IMAS_BOTS_ENV:-$HOME/.config/imas-bots/env}
pattern='^https://((ptb|canary)\.)?discord(app)?\.com/api/(v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9_-]+(\?thread_id=[0-9]+)?$'

ask() {  # $1: 説明, $2: 空欄を許すか
  local url
  while true; do
    if ! read -rsp "$1: " url; then
      echo "入力がないため、登録をやめました。" >&2
      return 1
    fi
    echo >&2
    url=$(printf %s "$url" | tr -d '[:space:]')
    if [ -z "$url" ] && [ "$2" = optional ]; then return 0; fi
    if [[ $url =~ $pattern ]]; then
      printf %s "$url"
      return 0
    fi
    echo "Discord の Webhook URL の形ではありません。もう一度貼り付けてください。" >&2
  done
}

echo "貼り付けた URL は画面に表示されません。貼り付けたら Enter を押してください。"
main=$(ask "新譜の通知先の Webhook URL" required) || exit 1
alert=$(ask "警告（取得の失敗など）の送り先の Webhook URL。新譜と同じ宛先でよければ、何も入れずに Enter" optional) || exit 1
umask 077
mkdir -p "$(dirname "$env_file")"
{
  # （手で書き足した DISCORD_MENTION などは残す）
  if [ -f "$env_file" ]; then grep -vE '^DISCORD_(ALERT_)?WEBHOOK_URL=' "$env_file" || true; fi
  printf "DISCORD_WEBHOOK_URL='%s'\nDISCORD_ALERT_WEBHOOK_URL='%s'\n" "$main" "${alert:-$main}"
} > "$env_file.new"
mv "$env_file.new" "$env_file"
echo "登録しました: $env_file"
