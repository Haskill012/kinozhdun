import base64
import json
import math
import time
import sys
from pathlib import Path
import subprocess
from urllib.request import Request,urlopen

work = Path(sys.argv[1])
job = json.loads((work/"job.json").read_text())
out = work/"frames"
out.mkdir(exist_ok=True)
args=["--headless=new","--disable-dev-shm-usage","--no-sandbox","--disable-background-networking","--hide-scrollbars"]
def request(path,data=None):
    req=Request("http://127.0.0.1:9515"+path,data=None if data is None else json.dumps(data).encode(),headers={"Content-Type":"application/json"})
    return json.load(urlopen(req,timeout=45))["value"]
started=time.monotonic()
driver=subprocess.Popen(["/usr/bin/chromedriver","--port=9515"],stdout=subprocess.DEVNULL)
try:
    for _ in range(60):
        try:request("/status");break
        except OSError:time.sleep(.1)
    session=request("/session",{"capabilities":{"alwaysMatch":{"browserName":"chrome","goog:chromeOptions":{"args":args}}}})["sessionId"]
    def post(path,body):return request("/session/"+session+path,body)
    def cdp(cmd,params):return post("/goog/cdp/execute",{"cmd":cmd,"params":params})
    cdp("Emulation.setDeviceMetricsOverride",dict(width=394,height=570,deviceScaleFactor=1.65,mobile=False))
    cdp("Emulation.setDefaultBackgroundColorOverride",{"color":{"r":0,"g":0,"b":0,"a":0}})
    post("/url",{"url":"file:///renderer/index.html"})
    for i in range(math.ceil(job["duration"]*30)):
        post("/execute/sync",{"script":"window.paint(...arguments);","args":[i*1000/30,job["title"],job["series"]]})
        if i in (0,60,130):
            assert post("/execute/sync",{"script":"return document.querySelector('#phone')?.innerText.trim()","args":[]})
        png=cdp("Page.captureScreenshot",{"format":"png","optimizeForSpeed":True})
        (out/f"{i:03}.png").write_bytes(base64.b64decode(png["data"]))
        if i%30==0:print("frame",i,flush=True)
finally:
    driver.terminate();driver.wait()
print("browser elapsed",round(time.monotonic()-started,1),"peak MiB",round(int(Path("/sys/fs/cgroup/memory.peak").read_text())/2**20,1))
