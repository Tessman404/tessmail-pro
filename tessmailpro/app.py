"""MyStore : appli de travail autonome (port 8101 → https://travail.tesswoods.fr), protégée par mot de passe.

- Mot de passe choisi par Thomas dans les réglages du module (option app_password).
- Une connexion par appareil, valable 30 jours (cookie sécurisé, illisible par la page).
- 5 essais ratés depuis une même adresse → blocage 15 min ; 15 essais ratés en 1 h,
  toutes adresses confondues → l'appli refuse toute connexion pendant 1 h et une
  notification part sur l'iPhone.
- L'appli ne fait que lire : pas d'écran de connexion Outlook ni de clé Claude ici.
"""
import hashlib
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = "/data" if os.path.isdir("/data") else os.path.join(BASE, "data")
SESS_PATH = os.path.join(DATA, "sessions_appli.json")
DAYS = 30
LOCK = threading.Lock()
FAILS = {}          # adresse → [horodatages des échecs]
ALL_FAILS = []      # tous les échecs (1 h glissante)
LOCKED_UNTIL = [0.0]
# politique de sécurité du contenu : la page ne peut charger ni contacter que MyStore lui-même
# (même si un texte piégé arrivait dans la page, il ne pourrait rien envoyer ailleurs)
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "font-src 'self'; connect-src 'self'; worker-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")
MDI_RX = re.compile(r"/mdi/(css|fonts)/materialdesignicons(\.min\.css|-webfont\.woff2?)")


def interne(addr):
    """Vrai si la connexion vient du réseau interne de Home Assistant (tunnel Cloudflare, Home Assistant).
    Un appareil du réseau de la maison qui viserait directement le port du mini PC est refusé."""
    return addr.startswith(("172.30.", "127."))


def _h(tok):
    """Les jetons de connexion ne sont jamais enregistrés en clair : seule leur empreinte est gardée."""
    return "h:" + hashlib.sha256(tok.encode()).hexdigest()

LOGIN_HTML = """<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="MyStore">
<meta name="theme-color" content="#160f26"><link rel="manifest" href="/manifest.json"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="icon" type="image/png" href="/favicon-32.png">
<title>MyStore</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;font-family:-apple-system,system-ui,sans-serif;color:#ede9fe;
background:radial-gradient(900px 520px at 10% -10%,rgba(139,92,246,.4),transparent 60%),linear-gradient(160deg,#0d0a17,#160f26 55%,#0b0814)}
.box{width:min(360px,90vw);background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12);border-radius:22px;padding:28px;text-align:center}
img{width:72px;height:72px;border-radius:18px}h1{font-size:1.4rem;margin:12px 0 4px}p{color:#a8a3c0;font-size:.9rem;margin:0 0 18px}
input{width:100%;padding:13px;border-radius:12px;border:1px solid rgba(255,255,255,.2);background:rgba(0,0,0,.35);color:#fff;font-size:1rem}
button{width:100%;margin-top:12px;padding:13px;border-radius:12px;border:0;background:linear-gradient(135deg,#a855f7,#ec4899);color:#fff;font-size:1rem;font-weight:600}
.err{color:#fca5a5;font-size:.88rem;margin-top:12px;min-height:1.2em}</style></head><body>
<form class="box" onsubmit="go(event)"><img src="/apple-touch-icon.png" alt=""><h1>MyStore</h1><p>Planning, congés et mails pro</p>
<input id="pw" type="password" autocomplete="current-password" placeholder="Mot de passe" autofocus>
<button>Se connecter</button><div class="err" id="err">__MSG__</div></form>
<script>async function go(e){e.preventDefault();const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('pw').value})});
const j=await r.json();if(j.ok)location.href='/';else{document.getElementById('err').textContent=j.error;document.getElementById('pw').value='';}}</script></body></html>"""

MANIFEST = {"name": "MyStore", "short_name": "MyStore", "start_url": "/", "display": "standalone",
            "background_color": "#0d0a17", "theme_color": "#160f26", "lang": "fr",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]}


def _load():
    try:
        with open(SESS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(s):
    tmp = SESS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, SESS_PATH)


def make_handler(ctx):
    """ctx : password, work_payload(), refresh(), read_mail(id), notify(title, msg), log()."""

    class AppHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        timeout = 30   # une connexion qui traîne est coupée (évite de bloquer l'appli)

        def _ip(self):
            # l'adresse donnée par Cloudflare n'est crue que si la demande vient bien du tunnel (réseau interne)
            a = self.client_address[0]
            if a.startswith(("172.30.", "127.")) and self.headers.get("CF-Connecting-IP"):
                return self.headers.get("CF-Connecting-IP")
            return a

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            b = body if isinstance(body, bytes) else (body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", CSP)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def _session(self):
            c = self.headers.get("Cookie", "")
            tok = next((p.split("=", 1)[1] for p in c.split("; ") if p.startswith("tw_session=")), "")
            if not tok:
                return None
            with LOCK:
                s = _load()
                exp = s.get(_h(tok)) or s.get(tok)      # ancien format accepté jusqu'à expiration
                if exp and exp > time.time():
                    return tok
            return None

        def _static(self, name, ctype):
            with open(os.path.join(BASE, "web", name), "rb") as f:
                data = f.read()
            self._send(200, data, ctype, {"Cache-Control": "public, max-age=86400"})

        def _body(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if n <= 0 or n > (9000000 if urlparse(self.path).path.rstrip("/") == "/api/apple-depot" else 1500000):
                return {}
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return {}

        def _origine_ok(self):
            """Protection contre les envois depuis un autre site : l'origine doit être MyStore lui-même."""
            o = self.headers.get("Origin")
            if not o:
                return True
            return urlparse(o).netloc == (self.headers.get("Host") or "")

        def handle_one_request(self):
            # accès direct depuis le réseau de la maison (sans passer par le tunnel sécurisé) : connexion coupée
            if not interne(self.client_address[0]):
                self.close_connection = True
                return
            return super().handle_one_request()

        def do_GET(self):
            p = urlparse(self.path).path.rstrip("/") or "/"
            if p in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png", "/favicon-32.png"):
                return self._static(p[1:], "image/png")
            if p == "/favicon.ico":
                return self._static("favicon.ico", "image/x-icon")
            if p == "/sw.js":
                with open(os.path.join(BASE, "web", "sw.js"), encoding="utf-8") as f:
                    return self._send(200, f.read(), "application/javascript; charset=utf-8", extra={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})
            if p == "/manifest.json":
                return self._send(200, MANIFEST, "application/manifest+json")
            if MDI_RX.fullmatch(p):
                return self._static(p[1:], "text/css; charset=utf-8" if p.endswith(".css") else "font/" + p.rsplit(".", 1)[1])
            if not self._session():
                if p.startswith("/api/"):
                    return self._send(401, {"ok": False, "error": "Connexion requise"})
                msg = "" if ctx["password"] else "L'appli n'a pas encore de mot de passe : ajoute-le dans les réglages du module (app_password)."
                return self._send(200, LOGIN_HTML.replace("__MSG__", msg), "text/html; charset=utf-8")
            if p == "/":
                with open(os.path.join(BASE, "web", "index.html"), encoding="utf-8") as f:
                    html = f.read().replace("<script>", "<script>window.TW_APP=true;", 1).replace(
                        '<meta charset="utf-8">', '<meta charset="utf-8"><meta name="apple-mobile-web-app-capable" content="yes">'
                        '<meta name="mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
                        '<meta name="apple-mobile-web-app-title" content="MyStore"><meta name="theme-color" content="#160f26">'
                        '<link rel="manifest" href="/manifest.json"><link rel="apple-touch-icon" href="/apple-touch-icon.png">', 1)
                return self._send(200, html, "text/html; charset=utf-8")
            if p == "/api/work":
                return self._send(200, ctx["work_payload"](public=True))
            if p == "/api/push-key":
                return self._send(200, ctx["push_key"]())
            if p == "/api/pdf":
                from urllib.parse import parse_qs
                q = parse_qs(urlparse(self.path).query)
                r = ctx["pdf_get"]((q.get("id") or [""])[0])
                if not r:
                    return self._send(404, {"ok": False, "error": "PDF introuvable"})
                from urllib.parse import quote
                nom = (q.get("nom") or ["document.pdf"])[0][:120]
                return self._send(200, r, "application/pdf", extra={"Content-Disposition": "attachment; filename=\"document.pdf\"; filename*=UTF-8''" + quote(nom)})
            if p == "/api/team":
                from urllib.parse import parse_qs
                return self._send(200, ctx["team"]((parse_qs(urlparse(self.path).query).get("day") or [""])[0]))
            if p == "/api/capsearch":
                from urllib.parse import parse_qs
                return self._send(200, {"res": ctx["capsearch"]((parse_qs(urlparse(self.path).query).get("q") or [""])[0])})
            if p.startswith("/capimg/"):
                import re as _re
                f = p.split("/")[-1]
                if _re.fullmatch(r"\d+_\d+_\d+\.(jpg|png|gif)", f):
                    try:
                        with open(os.path.join(ctx["capimg_dir"], f), "rb") as fh:
                            return self._send(200, fh.read(), "image/" + ("jpeg" if f.endswith("jpg") else f.rsplit(".", 1)[1]))
                    except OSError:
                        pass
                return self._send(404, {"ok": False})
            self._send(404, {"ok": False})

        def do_POST(self):
            p = urlparse(self.path).path.rstrip("/")
            if not self._origine_ok():
                return self._send(403, {"ok": False, "error": "Origine refusée"})
            if p == "/login":
                return self._login()
            if p == "/logout":
                tok = self._session()
                if tok:
                    with LOCK:
                        s = _load()
                        s.pop(tok, None)
                        s.pop(_h(tok), None)
                        _save(s)
                return self._send(200, {"ok": True}, extra={"Set-Cookie": "tw_session=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict"})
            if not self._session():
                return self._send(401, {"ok": False, "error": "Connexion requise"})
            b = self._body()
            try:
                if p == "/api/refresh":
                    return self._send(200, ctx["refresh"]("appli"))
                if p == "/api/push-sub":
                    return self._send(200, ctx["push_sub"](b.get("sub")))
                if p == "/api/wa-link":
                    return self._send(200, ctx["wa_link"]())
                if p == "/api/brief-send":
                    return self._send(200, ctx["brief_send"](str(b.get("texte", ""))))
                if p == "/api/brief-save":
                    return self._send(200, ctx["brief_save"](str(b.get("texte", "")), bool(b.get("nouveau"))))
                if p == "/api/apple-depot":
                    return self._send(200, ctx["apple_depot"](str(b.get("nom") or ""), str(b.get("b64") or "")))
                if p == "/api/point-vu":
                    return self._send(200, ctx["point_vu"](str(b.get("cree") or ""), int(b.get("i") or 0), bool(b.get("vu"))))
                if p == "/api/brief-reg-options":
                    return self._send(200, ctx["brief_reg_options"](b.get("options")))
                if p == "/api/brief-mag-options":
                    return self._send(200, ctx["brief_mag_options"](b.get("options")))
                if p == "/api/apple-mag":
                    return self._send(200, ctx["apple_mag"](bool(b.get("auto"))))
                if p == "/api/focus-refresh":
                    return self._send(200, ctx["focus_refresh"]())
                if p == "/api/vg-refresh":
                    return self._send(200, ctx["vg_refresh"]())
                if p == "/api/apple-refresh":
                    return self._send(200, ctx["apple_refresh"]())
                if p == "/api/jour-exclu":
                    return self._send(200, ctx["jour_exclu"](str(b.get("jour") or ""), bool(b.get("on"))))
                if p == "/api/avis-refresh":
                    return self._send(200, ctx["avis_refresh"](str(b.get("depuis") or "")[:10] or None))
                if p == "/api/markread":
                    return self._send(200, ctx["markread"](str(b.get("id", ""))))
                if p == "/api/ctl":
                    return self._send(200, ctx["ctl"](str(b.get("mois", "")), bool(b.get("traite")), b.get("resolu"), str(b.get("note", ""))))
                if p == "/api/ev-masquer":
                    return self._send(200, ctx["masquer"](str(b.get("cle", "")), b.get("on", True) is not False))
                if p == "/api/prevenu":
                    return self._send(200, ctx["prevenu"](str(b.get("cle", "")), str(b.get("qui", ""))[:40], bool(b.get("on"))))
                if p == "/api/vu":
                    return self._send(200, ctx["vu"](str(b.get("id", ""))))
                if p == "/api/pdf":
                    return self._send(200, ctx["pdf_prepare"](str(b.get("html", ""))))
                if p == "/api/heures-refresh":
                    return self._send(200, ctx["heures_refresh"]())
                if p == "/api/teams-lu":
                    return self._send(200, ctx["teams_lu"](str(b.get("nom", ""))[:200]))
                if p == "/api/teams-read":
                    return self._send(200, {"ok": True, "messages": ctx["teams_read"](str(b.get("nom", "")))})
                if p == "/api/teams-send":
                    return self._send(200, ctx["teams_send"](str(b.get("email", "")), str(b.get("message", ""))))
                if p == "/api/tache":
                    return self._send(200, ctx["tache"](str(b.get("id", "")), str(b.get("mois", ""))[:7], bool(b.get("fait"))))
                if p == "/api/later":
                    return self._send(200, ctx["later"](str(b.get("id", "")), bool(b.get("on"))))
                if p == "/api/read":
                    return self._send(200, {"ok": True, "texte": ctx["read_mail"](str(b.get("id", "")))})
            except Exception as e:
                ctx["log"]("MyStore : erreur sur", p, ":", e)
                return self._send(200, {"ok": False, "error": "Erreur sur le mini PC : " + str(e)[:160]})
            self._send(404, {"ok": False})

        def _login(self):
            ip, now = self._ip(), time.time()
            with LOCK:
                ALL_FAILS[:] = [t for t in ALL_FAILS if now - t < 3600]
                mine = FAILS.setdefault(ip, [])
                mine[:] = [t for t in mine if now - t < 900]
                if now < LOCKED_UNTIL[0]:
                    return self._send(429, {"ok": False, "error": "Trop d'essais ratés : connexions bloquées pendant une heure."})
                if len(mine) >= 5:
                    return self._send(429, {"ok": False, "error": "Trop d'essais ratés : réessaie dans 15 minutes."})
            pw = str(self._body().get("password", ""))
            time.sleep(0.8)   # ralentit les essais en série
            if ctx["password"] and len(ctx["password"]) >= 6 and secrets.compare_digest(pw.encode(), ctx["password"].encode()):
                tok = secrets.token_urlsafe(32)
                with LOCK:
                    s = {k: v for k, v in _load().items() if v > now}
                    s[_h(tok)] = now + DAYS * 86400
                    _save(s)
                    FAILS.pop(ip, None)
                ctx["log"]("MyStore : nouvelle connexion depuis", ip)
                return self._send(200, {"ok": True}, extra={"Set-Cookie": f"tw_session={tok}; Path=/; Max-Age={DAYS * 86400}; Secure; HttpOnly; SameSite=Strict"})
            with LOCK:
                mine.append(now)
                ALL_FAILS.append(now)
                alarm = len(ALL_FAILS) >= 15 and now >= LOCKED_UNTIL[0]
                if alarm:
                    LOCKED_UNTIL[0] = now + 3600
            ctx["log"]("MyStore : mot de passe refusé depuis", ip)
            if alarm:
                ctx["notify"]("⚠️ MyStore", "Beaucoup d'essais de mot de passe ratés : l'appli est bloquée pendant 1 heure.")
            return self._send(403, {"ok": False, "error": "Mot de passe incorrect." if ctx["password"] else "Aucun mot de passe n'est encore défini dans les réglages du module."})

    return AppHandler
