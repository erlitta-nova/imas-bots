#!/bin/bash
# サーバーへの導入と更新（何度実行してもよい）。最新のコードを取り込み、systemd に登録する。
# 定期実行は始めない（README の「サーバーで動かす」の手順で始める）。
set -eu
app=$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)
state=${IMAS_YTM_STATE_DIR:-$HOME/.local/share/imas-bots}
cd "$app"
git pull -q --ff-only
[ -x .venv/bin/pip ] || python3 -m venv --clear .venv
.venv/bin/pip install -q --no-cache-dir --disable-pip-version-check -r requirements.txt
mkdir -p "$state"
if [ ! -f "$state/seen.json" ]; then
  cp state/seen.json "$state/seen.json"
  echo "既読の記録をリポジトリから写しました"
fi
for unit in imas-bots.service imas-bots.timer imas-playlist.service imas-playlist.timer; do
  sed -e "s|@USER@|$(id -un)|" -e "s|@APP@|$app|" -e "s|@STATE@|$state|" "deploy/server/$unit" \
    | sudo tee "/etc/systemd/system/$unit" > /dev/null
done
sudo systemctl daemon-reload
echo "$(git log -1 --format='%h %s')"
echo "定期実行（通知）: $(systemctl is-enabled imas-bots.timer 2>/dev/null || true) / $(systemctl is-active imas-bots.timer 2>/dev/null || true)"
echo "定期実行（再生リスト）: $(systemctl is-enabled imas-playlist.timer 2>/dev/null || true) / $(systemctl is-active imas-playlist.timer 2>/dev/null || true)"
