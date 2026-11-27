#!/bin/bash
cd "$(dirname "$0")"

# 端口已被占用就直接开浏览器，否则后台起服务
if lsof -nP -iTCP:8790 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "服务已在运行"
else
  nohup /opt/homebrew/bin/python3.11 server.py > server.log 2>&1 < /dev/null &
  disown
  sleep 1.5
fi

open "http://localhost:8790/"
