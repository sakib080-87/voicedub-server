# VoiceDub server (free Lightning AI Studio)

- `server/app.py` – FastAPI backend (`/`, `/languages`, `/voices`, `/preview`, `POST /dub`, `/status/{id}`, `/result/{id}`, `/srt/{id}`). One dub at a time, job files on the Studio's persistent disk.
- `server/start.sh` – idempotent start script run inside the Studio: installs deps once, starts uvicorn :8000 and a cloudflared quick tunnel, prints `PUBLIC_URL=`.
- `watchdog/watchdog.py` + `.github/workflows/watchdog.yml` – every 5 min: if the published URL is unhealthy, (re)starts the Studio on its saved free CPU machine, runs `start.sh`, and commits the new URL to `server.json`.
- `server.json` – **the app reads this** (`https://raw.githubusercontent.com/sakib080-87/voicedub-server/main/server.json`).

Secrets: only `LIGHTNING_API_KEY` (Actions secret). No secrets in code.
