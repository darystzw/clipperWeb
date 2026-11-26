"""Optional browser-free UI test. Needs node + jsdom (`npm install jsdom` inside tests/, or set UI_NODE_MODULES)."""
import os, shutil, subprocess, sys, tempfile, threading
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
node = shutil.which("node")
mods = os.environ.get("UI_NODE_MODULES") or os.path.join(HERE, "node_modules")
if not node or not os.path.isdir(os.path.join(mods, "jsdom")):
    print("skip UI test (needs node and jsdom: run `npm install jsdom` in tests/)"); sys.exit(0)
tmp = tempfile.mkdtemp(); os.chdir(tmp)
from clipper import accounts as accts
from clipper.db import DB
from clipper.web import make_server
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=40", "-f", "lavfi", "-i",
                "anoisesrc=amplitude=0.02:duration=40:sample_rate=22050", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                "-shortest", "quiet.mp4"], check=True, capture_output=True)
db = DB("clipper.db")
open("a.mp4", "wb").write(os.urandom(20000))
db.add_clip("streamA", "a.mp4", 10, 45, 7.5, hook="Wait, you never knew this?", review="pending")
db.add_clip("streamA", "a.mp4", 90, 125, 4.1, review="pending")
accts.add("accounts.json", "x", "ui")
srv = make_server(db, 0, token="uitok")
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = "http://127.0.0.1:%d/?t=uitok" % srv.server_address[1]
try:
    r = subprocess.run([node, os.path.join(HERE, "ui_test.js"), url, os.path.abspath("quiet.mp4")],
                       env=dict(os.environ, NODE_PATH=mods), timeout=240)
finally:
    srv.jobs.stop_all(); srv.shutdown()
sys.exit(r.returncode)
