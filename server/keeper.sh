#!/usr/bin/env bash
# Runs forever inside the Studio (started by start.sh). Every 60 s re-runs start.sh, which is a no-op when
# uvicorn and the tunnel are healthy and restarts whichever died. Pulls new code every ~10 min.
VD=/teamspace/studios/this_studio/vd
i=0
while true; do
  sleep 60
  i=$((i+1))
  if [ $((i % 10)) -eq 0 ]; then NP=0; else NP=1; fi
  VD_IN_KEEPER=1 VD_NO_PULL=$NP bash "$VD/app/start.sh" >/dev/null 2>&1
done
