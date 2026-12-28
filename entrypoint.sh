#!/bin/sh
# 包装入口：数据恢复 -> 启动 music-dl / cdn_bridge / bootstrap / backup 后台进程 -> exec 原 Songloft 入口
set -u

# Songloft 监听端口：Render 注入 PORT（默认 10000），本地/HF 默认 58091
export LISTEN_PORT="${PORT:-58091}"

mkdir -p /app/data/gmdl /app/music 2>/dev/null || true
chmod -R 777 /app/data 2>/dev/null || true

# 1. 启动前从私有 Dataset 恢复数据库与配置
if [ -n "${BACKUP_HF_TOKEN:-}" ] && [ -x /opt/pyvenv/bin/python ]; then
  /opt/pyvenv/bin/python /opt/songloft-hf/backup.py restore || true
fi
mkdir -p /app/data/gmdl
chmod -R 777 /app/data 2>/dev/null || true

# 2. 启动 go-music-dl 后端（cwd 在 /app/data/gmdl，其 data/ 目录随之落在备份范围内）
touch /tmp/music-dl.log
tail -n +1 -f /tmp/music-dl.log &
(cd /app/data/gmdl && exec /opt/music-dl/music-dl web --no-browser -p 18080 --base-path /music) >> /tmp/music-dl.log 2>&1 &

# 3. 启动带头拉流中继 + CDN 搜索桥
python3 /opt/songloft-hf/fetch_relay.py &
GMD_BASE="http://127.0.0.1:18080/music" BRIDGE_PORT=18099 python3 /opt/songloft-hf/cdn_bridge.py &

# 4. 启动自动安装/配置插件脚本（幂等 + 登录后自动开对话监听巡检）
PUBLIC_URL="${PUBLIC_URL:-}" python3 /opt/songloft-hf/bootstrap.py &

# 5. 启动定时备份守护（配置了备份 Token 才运行）
if [ -n "${BACKUP_HF_TOKEN:-}" ] && [ -x /opt/pyvenv/bin/python ]; then
  /opt/pyvenv/bin/python /opt/songloft-hf/backup.py loop &
fi

# 6. exec 原镜像入口（负责版本同步并 exec songloft 主进程）
exec /app/docker-entrypoint.sh "$@"
