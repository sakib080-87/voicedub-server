#!/usr/bin/env bash
# One-time bootstrap inside the Lightning Studio terminal:
#   curl -fsSL https://raw.githubusercontent.com/sakib080-87/voicedub-server/main/server/bootstrap.sh | bash
S=/teamspace/studios/this_studio
mkdir -p $S/vd/app $S/vd/logs $S/.lightning_studio
curl -fsSL "https://raw.githubusercontent.com/sakib080-87/voicedub-server/main/server/start.sh?t=$(date +%s)" -o $S/vd/app/start.sh && chmod +x $S/vd/app/start.sh
H=$S/.lightning_studio/on_start.sh
[ -f $H ] || printf '#!/bin/bash\n' > $H
grep -q 'vd/app/start.sh' $H || echo "nohup bash $S/vd/app/start.sh >> $S/vd/logs/onstart.log 2>&1 &" >> $H
chmod +x $H
nohup bash $S/vd/app/start.sh > $S/vd/logs/install.log 2>&1 &
echo "VoiceDub bootstrap started (pid $!). Follow: tail -f $S/vd/logs/start.log"
