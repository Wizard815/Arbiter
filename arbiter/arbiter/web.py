"""Status page: GET / (page), /status (JSON), /findings (JSON).

POST /hook/sonarr and /hook/radarr take Sonarr/Radarr webhooks (Connect >
Webhook, "On Series Add" / "On Movie Added") so a new title is checked at once."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arbiter</title><style>
:root{--bg:#f6f7f9;--fg:#1d232b;--mut:#5d6773;--card:#fff;--line:#dde1e6;--ok:#1f8a4c;--warn:#b7791f;--bad:#c53030}
@media (prefers-color-scheme:dark){:root{--bg:#14171b;--fg:#e6e9ed;--mut:#9aa4ae;--card:#1c2026;--line:#2c323a;--ok:#48bb78;--warn:#ecc94b;--bad:#fc8181}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:20px max(16px,env(safe-area-inset-left))}
h1{font-size:22px;margin:0 0 4px}h2{font-size:15px;margin:24px 0 8px}.mut{color:var(--mut)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px}
.big{font-size:24px;font-variant-numeric:tabular-nums}.bar{height:6px;background:var(--line);border-radius:3px;margin-top:6px;position:relative}
.bar i{position:absolute;left:0;top:0;bottom:0;border-radius:3px;background:var(--ok)}.bar b{position:absolute;top:-3px;bottom:-3px;width:2px;background:var(--fg)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden}
td,th{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{color:var(--mut);font-weight:500;font-size:12px}
.wrap{overflow-x:auto}.pill{border:1px solid currentColor;border-radius:99px;padding:1px 8px;font-size:12px;white-space:nowrap}
.error{color:var(--bad)}.warning{color:var(--warn)}.info{color:var(--mut)}
</style></head><body><main>
<h1>Arbiter</h1><div class="mut" id="sub">loading…</div>
<div class="grid" style="margin-top:14px" id="meters"></div>
<h2>Unmanic workers</h2><div class="wrap"><table><thead><tr><th>Worker</th><th>State</th><th>File</th></tr></thead><tbody id="workers"></tbody></table></div>
<h2>Library</h2><div class="grid" id="lib"></div>
<h2>Anime audio</h2><div class="grid" id="audio"></div>
<h2>Findings</h2><div class="wrap"><table><thead><tr><th>Severity</th><th>What</th><th>Detail</th><th>From</th></tr></thead><tbody id="findings"></tbody></table></div>
<h2>Recent activity</h2><div class="wrap"><table><tbody id="events"></tbody></table></div>
</main><script>
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
function meter(name,val,limit,unit){const c=el('div','card');c.append(el('div','mut',name));
 c.append(el('div','big',val==null?'n/a':val.toFixed(0)+(unit??'%')));if(limit!=null){c.append(el('div','mut','limit '+limit+(unit||'%')));
 const b=el('div','bar'),i=el('i'),m=el('b');i.style.width=Math.min(100,val||0)+'%';if(val>limit)i.style.background='var(--bad)';m.style.left=limit+'%';b.append(i,m);c.append(b)}return c}
async function tick(){try{const s=await (await fetch('status')).json();
 document.getElementById('sub').textContent='Profile '+s.profile+' · '+s.governor.note+' · updated '+new Date(s.time*1000).toLocaleTimeString();
 const M=document.getElementById('meters');M.replaceChildren(meter('CPU (whole server)',s.metrics.cpu,s.limits.cpu_percent),
  meter('GPU load',s.metrics.gpu,s.limits.gpu_percent),meter('VRAM',s.metrics.vram,s.limits.vram_percent),
  meter('Worker slots',s.unmanic.slots,null,' / '+s.limits.max_workers));
 const W=document.getElementById('workers');W.replaceChildren();for(const w of s.unmanic.workers){const r=W.insertRow();
  r.insertCell().textContent=w.name;r.insertCell().textContent=w.paused?(w.by_arbiter?'paused by Arbiter':'paused'):(w.idle?'idle':'working');r.insertCell().textContent=w.file||''}
 const L=document.getElementById('lib');L.replaceChildren();for(const [k,v] of Object.entries(s.scan.counts))L.append(meter(k,v,null,''));
 L.append(meter('checked this pass',s.scan.progress.checked,null,''));
 const A=document.getElementById('audio');A.replaceChildren();const d=s.dualaudio;
 if(!d.enabled)A.append(el('div','mut','Off'));else for(const [k,v] of Object.entries(d.counts))A.append(meter(k.replaceAll('_',' '),v,null,''));
 const F=document.getElementById('findings');F.replaceChildren();for(const f of s.findings){const r=F.insertRow();
  const p=el('span','pill '+f.severity,f.severity);r.insertCell().append(p);r.insertCell().textContent=f.title;r.insertCell().textContent=f.detail;r.insertCell().textContent=f.source}
 if(!s.findings.length){const r=F.insertRow(),c=r.insertCell();c.colSpan=4;c.textContent='Nothing to report.'}
 const E=document.getElementById('events');E.replaceChildren();for(const e of s.events){const r=E.insertRow();
  r.insertCell().textContent=new Date(e.ts*1000).toLocaleString();r.insertCell().textContent=e.text}
}catch(e){document.getElementById('sub').textContent='Arbiter is not answering: '+e}}
tick();setInterval(tick,10000);
</script></body></html>"""


def serve(port, snapshot, findings, hook=None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif path == "/status":
                self._send(200, json.dumps(snapshot(), default=str), "application/json")
            elif path == "/findings":
                self._send(200, json.dumps(findings(), default=str), "application/json")
            elif path == "/healthz":
                self._send(200, "ok", "text/plain")
            else:
                self._send(404, "not found", "text/plain")

        def do_POST(self):
            path = self.path.split("?")[0].rstrip("/")
            if not (hook and path.startswith("/hook/")):
                self._send(404, "not found", "text/plain")
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
            except ValueError:
                self._send(400, "bad json", "text/plain")
                return
            # answer at once; the check runs in the background
            threading.Thread(target=hook, args=(path.split("/")[2], body), daemon=True, name="hook").start()
            self._send(200, "ok", "text/plain")

    httpd = ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True, name="web").start()
    return httpd
