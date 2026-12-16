"""VoiceDub watchdog (runs in GitHub Actions on a schedule).
Keeps the free Lightning AI Studio "voicedub" running and the API reachable, and publishes the
current public base URL to server.json in this repo (the Android app reads it).
Auth: LIGHTNING_API_KEY (service-account key) from an Actions secret. Never starts a paid machine.
"""
import json, os, sys, time, datetime, urllib.request, re

STUDIO = os.environ.get("VD_STUDIO", "voicedub")
TEAMSPACE = os.environ.get("VD_TEAMSPACE", "general")
OWNER = os.environ.get("VD_OWNER", "teamsimplefy-org")
START = "bash /teamspace/studios/this_studio/vd/app/start.sh 2>&1 | tail -n 25"
BOOTSTRAP = ("mkdir -p /teamspace/studios/this_studio/vd/app && curl -fsSL "
             "https://raw.githubusercontent.com/sakib080-87/voicedub-server/main/server/start.sh "
             "-o /teamspace/studios/this_studio/vd/app/start.sh")
OUT = os.environ.get("VD_OUT", "server.json")

def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)

def healthy(url):
    if not url: return False
    try:
        with urllib.request.urlopen(urllib.request.Request(url.rstrip("/") + "/", headers={"User-Agent": "vd-watchdog"}), timeout=25) as r:
            return r.status == 200 and b'"ok"' in r.read(300)
    except Exception as e:
        log("health", url, "->", type(e).__name__, str(e)[:120]); return False

def publish(url, status, note=""):
    cur = {}
    try: cur = json.load(open(OUT))
    except Exception: pass
    new = {"base_url": url or cur.get("base_url", ""), "status": status, "host": "lightning-studio+cloudflared",
           "note": note, "updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if cur.get("base_url") == new["base_url"] and cur.get("status") == status:
        log("server.json unchanged", status, new["base_url"]); return False
    json.dump(new, open(OUT, "w"), indent=2); open(OUT, "a").write("\n")
    log("server.json ->", new); return True

def get_studio():
    from lightning_sdk import Studio
    errs = []
    for kw in ({"teamspace": f"{OWNER}/{TEAMSPACE}"}, {"teamspace": TEAMSPACE, "owner": OWNER}, {"teamspace": TEAMSPACE, "org": OWNER}):
        try: return Studio(STUDIO, **kw)
        except Exception as e: errs.append(f"{kw}: {e}")
    raise RuntimeError("could not open studio: " + " | ".join(errs))

def main():
    force = os.environ.get("VD_FORCE", "") == "1"
    try: published = json.load(open(OUT)).get("base_url", "")
    except Exception: published = ""
    if not force and healthy(published):
        log("published URL healthy, nothing to do"); publish(published, "up"); return 0
    s = get_studio()
    st = str(s.status); log("studio status:", st, "machine:", s.machine)
    if "Running" not in st:
        m = str(s.machine or "")
        if m and not re.search(r"cpu", m, re.I):
            publish("", "down", "studio machine is not the free CPU; refusing to start"); log("REFUSING: machine", m); return 2
        publish("", "restarting", "studio is starting")
        for i in range(3):
            try:
                if "Pending" not in str(s.status) and "Running" not in str(s.status):
                    log("starting studio (saved free CPU machine)"); s.start()
                break
            except Exception as e:
                log("start failed:", e); time.sleep(30)
        for i in range(60):
            st = str(s.status)
            if "Running" in st: break
            time.sleep(10)
        log("studio status now:", st)
        try: s.auto_sleep = False
        except Exception as e: log("auto_sleep not changed:", str(e)[:150])
    url = ""
    for attempt in range(3):
        try:
            try: out = s.run(START)
            except Exception as e:
                if "No such file" in str(e) or "not found" in str(e).lower():
                    s.run(BOOTSTRAP); out = s.run(START)
                else: raise
            log("start.sh output:\n" + out)
            m = re.findall(r"PUBLIC_URL=(https://\S+)", out)
            url = m[-1] if m else ""
        except Exception as e:
            log("run failed:", str(e)[:400])
        if url:
            for i in range(12):
                if healthy(url): publish(url, "up"); return 0
                time.sleep(10)
        time.sleep(20)
    publish(url, "starting", "server not healthy yet")
    return 1

if __name__ == "__main__":
    sys.exit(main())
