#!/usr/bin/env bash
# VoiceDub start script for a free Lightning AI CPU Studio. Idempotent: safe to run any number of times.
# - pulls latest server code from the public repo
# - installs Python 3.11 venv + deps + ffmpeg + cloudflared once (persistent disk)
# - starts uvicorn on :8000 if not running, and a cloudflared quick tunnel if the public URL is not healthy
# - prints PUBLIC_URL=<url> as the last line (the watchdog publishes it to server.json)
set -u
VD=/teamspace/studios/this_studio/vd
RAW=https://raw.githubusercontent.com/sakib080-87/voicedub-server/main/server
mkdir -p "$VD"/{app,bin,cache,data,logs}
export PATH="$VD/bin:$PATH" COQUI_TOS_AGREED=1 HF_HOME="$VD/cache/hf" TTS_HOME="$VD/cache/tts" TORCH_HOME="$VD/cache/torch" \
       XDG_CACHE_HOME="$VD/cache" UV_PYTHON_INSTALL_DIR="$VD/python" UV_CACHE_DIR="$VD/cache/uv" VD_DATA="$VD/data" PYTHONUNBUFFERED=1
LOG="$VD/logs/start.log"
log(){ echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG" >&2; }
exec 9>"$VD/.start.lock"; flock -w 900 9 || { log "another start.sh is running"; }

# 1) code update (best effort; keeps the old copy if GitHub is unreachable)
if [ "${VD_NO_PULL:-0}" != 1 ]; then
  for f in app.py start.sh requirements.txt; do
    if curl -fsSL --max-time 30 "$RAW/$f?t=$(date +%s)" -o "$VD/app/$f.new" && [ -s "$VD/app/$f.new" ]; then
      if ! cmp -s "$VD/app/$f.new" "$VD/app/$f"; then mv "$VD/app/$f.new" "$VD/app/$f"; log "updated $f"; [ "$f" = app.py ] && CODE_CHANGED=1; else rm -f "$VD/app/$f.new"; fi
    fi
  done
fi
chmod +x "$VD/app/start.sh" 2>/dev/null

# 2) one-time installs
if [ ! -x "$VD/bin/ffmpeg" ]; then
  log "installing ffmpeg"; cd /tmp && curl -fsSL https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz -o ff.tar.xz \
   && tar xf ff.tar.xz && cp ffmpeg-*-static/ffmpeg ffmpeg-*-static/ffprobe "$VD/bin/" && rm -rf ff.tar.xz ffmpeg-*-static
fi
if [ ! -x "$VD/bin/cloudflared" ]; then
  log "installing cloudflared"; curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o "$VD/bin/cloudflared" && chmod +x "$VD/bin/cloudflared"
fi
if [ ! -x "$VD/bin/uv" ]; then
  log "installing uv"; curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$VD/bin" UV_NO_MODIFY_PATH=1 sh >>"$LOG" 2>&1
fi
REQ_HASH=$(md5sum "$VD/app/requirements.txt" | cut -c1-12)
if [ ! -x "$VD/venv/bin/python" ] || [ "$(cat "$VD/venv/.req" 2>/dev/null)" != "$REQ_HASH" ]; then
  log "installing python deps (first run takes several minutes)"
  [ -x "$VD/venv/bin/python" ] || uv venv --python 3.11 "$VD/venv" >>"$LOG" 2>&1
  if uv pip install --python "$VD/venv/bin/python" --index-strategy unsafe-best-match -r "$VD/app/requirements.txt" >>"$LOG" 2>&1; then
    echo "$REQ_HASH" > "$VD/venv/.req"; CODE_CHANGED=1
  else log "pip install FAILED (see $LOG)"; fi
fi

# 3) API server
healthy(){ curl -fs --max-time 10 "$1/" >/dev/null 2>&1; }
if [ "${CODE_CHANGED:-0}" = 1 ] && healthy http://127.0.0.1:8000; then
  # restart only when idle so a running dub is not killed
  if curl -fs http://127.0.0.1:8000/ | grep -q '"queue":0' && ! grep -l '"state": "running"' "$VD"/data/jobs/*/status.json >/dev/null 2>&1; then
    log "code changed -> restarting uvicorn"; pkill -f "uvicorn app:app" ; sleep 3
  fi
fi
if ! healthy http://127.0.0.1:8000; then
  pkill -f "uvicorn app:app" 2>/dev/null; sleep 1
  log "starting uvicorn"
  cd "$VD/app" && setsid nohup "$VD/venv/bin/uvicorn" app:app --host 0.0.0.0 --port 8000 --timeout-keep-alive 75 \
     >>"$VD/logs/server.log" 2>&1 < /dev/null &
  for i in $(seq 1 90); do healthy http://127.0.0.1:8000 && break; sleep 2; done
  healthy http://127.0.0.1:8000 && log "uvicorn up" || log "uvicorn NOT healthy (see $VD/logs/server.log)"
fi

# 4) public tunnel (cloudflared quick tunnel, no account)
URL=$(cat "$VD/public_url.txt" 2>/dev/null)
if [ -z "$URL" ] || ! pgrep -f "cloudflared tunnel" >/dev/null || ! healthy "$URL"; then
  sleep 5; if [ -n "$URL" ] && pgrep -f "cloudflared tunnel" >/dev/null && healthy "$URL"; then :; else
  pkill -f "cloudflared tunnel" 2>/dev/null; sleep 1
  log "starting cloudflared"
  : > "$VD/logs/cf.log"
  setsid nohup "$VD/bin/cloudflared" tunnel --no-autoupdate --url http://127.0.0.1:8000 >>"$VD/logs/cf.log" 2>&1 < /dev/null &
  URL=""
  for i in $(seq 1 60); do URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$VD/logs/cf.log" | head -1); [ -n "$URL" ] && break; sleep 1; done
  if [ -n "$URL" ]; then
    echo "$URL" > "$VD/public_url.txt"; log "tunnel $URL"
    for i in $(seq 1 30); do healthy "$URL" && break; sleep 2; done
  else log "cloudflared did not give a URL"; fi
  fi
fi
echo "PUBLIC_URL=${URL}"
