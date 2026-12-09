#!/usr/bin/env python3
"""Tessmail Pro : la boîte mail pro Orange (Outlook) de Thomas, lue pour Claude.

- Un Chromium invisible garde la session Outlook ouverte (connexion faite une fois par
  Thomas depuis la page de l'appli, avec la validation sur son téléphone si besoin).
- Toutes les X minutes, la liste des derniers mails est relevée (sans les ouvrir).
- Port 8099 (page dans Home Assistant) : réservée au compte HA du propriétaire.
- Port 8100 : serveur MCP « Orange_Mail » pour Claude, protégé par une clé secrète
  dans l'adresse. Lecture seule : aucun envoi, déplacement ni suppression.
"""
import datetime as dt
import json
import os
import secrets
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import owa
import work
import app as appli

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = owa.DATA
os.makedirs(DATA, exist_ok=True)
DB_PATH = os.path.join(DATA, "mails.json")
KEY_PATH = os.path.join(DATA, "cle_mcp.txt")
LOCK = threading.RLock()
VERSION = "0.6.0"


def _options():
    try:
        with open("/data/options.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


OPT = _options()
OWNER = (OPT.get("owner_user_id") or "").strip()
EVERY = int(OPT.get("check_minutes") or 15)
EMAIL = (OPT.get("email") or "").strip()
PASSWORD = OPT.get("password") or ""
NOTIFY = (OPT.get("notify_service") or "").strip().removeprefix("notify.")
HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
LAST_AUTO = [0.0]
PLAN_KEY = (OPT.get("cle_tessplanning") or "").strip()
APP_PASSWORD = OPT.get("app_password") or ""


def _key():
    k = (OPT.get("mcp_key") or "").strip()
    if k:
        return k
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            k = f.read().strip()
    except OSError:
        k = ""
    if len(k) < 24:
        k = secrets.token_urlsafe(32)
        with open(KEY_PATH, "w", encoding="utf-8") as f:
            f.write(k)
    return k


KEY = _key()
BROWSER = owa.Browser()


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def now_s():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def notify(title, msg):
    log("Notification :", msg)
    if not NOTIFY or not HA_TOKEN:
        return
    try:
        r = urllib.request.Request("http://supervisor/core/api/services/notify/" + NOTIFY,
                                   data=json.dumps({"title": title, "message": msg}).encode(),
                                   headers={"Authorization": "Bearer " + HA_TOKEN, "Content-Type": "application/json"})
        urllib.request.urlopen(r, timeout=15).read()
    except Exception as e:
        log("notification impossible :", e)


def login(force=False):
    """Connexion automatique (au plus une tentative par heure, sauf demande manuelle)."""
    if not EMAIL:
        raise owa.NeedLogin("Session Outlook fermée : renseigne l'e-mail dans les réglages de l'appli, ou connecte-toi depuis la page Mail pro")
    if not force and time.time() - LAST_AUTO[0] < 3600:
        raise owa.NeedLogin("Session Outlook fermée : nouvelle tentative de connexion automatique dans moins d'une heure")
    LAST_AUTO[0] = time.time()
    BROWSER.call(owa.auto_login, EMAIL, PASSWORD, notify, timeout=300)


def collect():
    try:
        return BROWSER.call(owa.collect, timeout=240)
    except owa.NeedLogin:
        login()
        return BROWSER.call(owa.collect, timeout=240)


# ---------------------------------------------------------------- stockage
def load():
    try:
        with open(DB_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("mails", [])       # du plus récent au plus ancien
    d.setdefault("bodies", {})      # textes déjà lus, par id
    d.setdefault("last_check", "")
    d.setdefault("last_ok", "")
    d.setdefault("last_error", "")
    return d


def save(d):
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DB_PATH)


def refresh(reason="programmé"):
    with LOCK:
        d = load()
        d["last_check"] = now_s()
        save(d)
    try:
        items = collect()
    except Exception as e:
        log("Relevé", reason, ":", e)
        with LOCK:
            d = load()
            d["last_error"] = str(e)
            save(d)
        return {"ok": False, "error": str(e)}
    with LOCK:
        d = load()
        old = {m["id"]: m for m in d["mails"]}
        stamp = now_s()
        for m in items:
            m["vu_le"] = old.get(m["id"], {}).get("vu_le", stamp)
        ids = {m["id"] for m in items}
        # garde aussi les anciens mails déjà relevés (jusqu'à 400)
        merged = items + [m for m in d["mails"] if m["id"] not in ids]
        d["mails"] = merged[:400]
        keep = {m["id"] for m in d["mails"]}
        d["bodies"] = {k: v for k, v in d["bodies"].items() if k in keep}
        d["last_ok"] = stamp
        d["last_error"] = ""
        save(d)
    new = sum(1 for m in items if m["id"] not in old)
    log("Relevé", reason, ":", len(items), "mails,", new, "nouveaux")
    return {"ok": True, "mails": len(items), "nouveaux": new}


def read_mail(mid):
    with LOCK:
        d = load()
        if mid in d["bodies"]:
            return d["bodies"][mid]
        m = next((x for x in d["mails"] if x["id"] == mid), None)
    if not m:
        raise RuntimeError("Identifiant de mail inconnu (fais d'abord mails_recents)")
    text = BROWSER.call(owa.read, mid, m.get("dossier", ""), timeout=150)
    with LOCK:
        d = load()
        d["bodies"][mid] = text
        save(d)
    return text


def work_payload(public=False):
    with LOCK:
        d = load()
    mails = [work.classify(m) for m in d["mails"][:120]]
    mails.sort(key=lambda m: m["iso"], reverse=True)
    plan, perr = work.fetch_planning(PLAN_KEY)
    out = {"etat": _status(), "mails": mails, "resume": work.digest(mails), "categories": work.categories(),
           "planning": plan, "planning_erreur": perr, "lus": list(d["bodies"].keys())}
    if not public:
        out.update(cle=KEY, navigateur=BROWSER.error or None)
    return out


def loop():
    BROWSER.ready.wait(120)
    time.sleep(10)
    while True:
        try:
            refresh()
        except Exception as e:
            log("boucle :", e)
        time.sleep(EVERY * 60)


# ---------------------------------------------------------------- outils MCP pour Claude
TOOLS = [
    {"name": "mails_recents",
     "description": "Liste les derniers mails de la boîte pro Orange de Thomas (thomas.tesson@orange-store.com) : "
                    "expéditeur, objet, date, aperçu, non lu, dossier (Prioritaire/Autres). Lecture seule.",
     "inputSchema": {"type": "object", "properties": {
         "limite": {"type": "integer", "description": "Nombre de mails (défaut 30, max 200)"},
         "non_lus_seulement": {"type": "boolean", "description": "Seulement les non lus"},
         "depuis_heures": {"type": "integer", "description": "Seulement les mails apparus dans la boîte depuis N heures"}}}},
    {"name": "lire_mail",
     "description": "Donne le texte complet d'un mail (id venant de mails_recents). Un mail non lu reste non lu.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "chercher_mails",
     "description": "Cherche un mot dans l'expéditeur, l'objet ou l'aperçu des mails déjà relevés.",
     "inputSchema": {"type": "object", "properties": {"texte": {"type": "string"}, "limite": {"type": "integer"}},
                     "required": ["texte"]}},
    {"name": "planning_travail",
     "description": "Planning de travail de Thomas (Flexiplanning) : aujourd'hui, demain, semaines à venir, "
                    "et la partie Temps d'ADP (compteurs de congés, congés posés). Lecture seule.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "actualiser",
     "description": "Relève la boîte tout de suite (sinon c'est fait automatiquement toutes les quelques minutes).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "etat_connexion",
     "description": "Dit si la session Outlook est ouverte et quand la boîte a été relevée pour la dernière fois.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def _status():
    with LOCK:
        d = load()
    return {"dernier_releve_reussi": d["last_ok"], "derniere_tentative": d["last_check"],
            "erreur": d["last_error"] or None, "mails_en_memoire": len(d["mails"]),
            "intervalle_minutes": EVERY}


def tool_call(name, args):
    args = args or {}
    if name == "mails_recents":
        lim = max(1, min(int(args.get("limite") or 30), 200))
        with LOCK:
            d = load()
        ms = d["mails"]
        if args.get("non_lus_seulement"):
            ms = [m for m in ms if m.get("non_lu")]
        if args.get("depuis_heures"):
            cut = (dt.datetime.now() - dt.timedelta(hours=int(args["depuis_heures"]))).strftime("%Y-%m-%d %H:%M")
            ms = [m for m in ms if m.get("vu_le", "") >= cut]
        return {"etat": _status(), "mails": ms[:lim]}
    if name == "lire_mail":
        return {"id": args.get("id"), "texte": read_mail(str(args.get("id") or ""))}
    if name == "chercher_mails":
        t = str(args.get("texte") or "").lower()
        with LOCK:
            d = load()
        res = [m for m in d["mails"] if t in (m["expediteur"] + " " + m["objet"] + " " + m["apercu"]).lower()]
        return {"mails": res[:max(1, min(int(args.get("limite") or 30), 200))]}
    if name == "planning_travail":
        data, err = work.fetch_planning(PLAN_KEY)
        if not data:
            raise RuntimeError(err or "Planning indisponible")
        return {"aujourdhui": data.get("today"), "demain": data.get("tomorrow"),
                "semaines": [w for w in data.get("weeks", []) if w.get("known")][:6],
                "adp": {k: v for k, v in (data.get("adp") or {}).items() if k in ("balances", "requests", "last_ok")},
                "derniers_changements": (data.get("history") or [])[:10], "dernier_releve": data.get("last_ok")}
    if name == "actualiser":
        return refresh("demande de Claude")
    if name == "etat_connexion":
        st = _status()
        try:
            st.update(BROWSER.call(owa.state, timeout=30))
        except Exception as e:
            st["navigateur"] = str(e)
        return st
    raise ValueError("Outil inconnu : " + str(name))


def mcp_handle(msg):
    mid, method = msg.get("id"), msg.get("method", "")
    if mid is None:
        return None     # notification
    if method == "initialize":
        pv = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
        res = {"protocolVersion": pv, "capabilities": {"tools": {}},
               "serverInfo": {"name": "Orange_Mail", "version": VERSION},
               "instructions": "Boîte mail pro Orange de Thomas, en lecture seule. Commence par mails_recents."}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        try:
            out = tool_call(p.get("name"), p.get("arguments"))
            res = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1)}]}
        except Exception as e:
            res = {"content": [{"type": "text", "text": "Erreur : " + str(e)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Méthode inconnue"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


class McpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj=None, extra=None):
        b = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _ok_path(self):
        return secrets.compare_digest(urlparse(self.path).path.rstrip("/"), "/mcp/" + KEY)

    def do_GET(self):
        self._send(405 if self._ok_path() else 404, None, {"Allow": "POST"})

    def do_DELETE(self):
        self._send(200 if self._ok_path() else 404)

    def do_POST(self):
        if not self._ok_path():
            return self._send(404, {"error": "introuvable"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200000:
            return self._send(413)
        try:
            msg = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON invalide"}})
        hdr = {"Mcp-Session-Id": self.headers.get("Mcp-Session-Id") or secrets.token_hex(8)}
        if isinstance(msg, list):
            out = [r for r in (mcp_handle(m) for m in msg) if r]
            return self._send(200, out, hdr) if out else self._send(202, None, hdr)
        r = mcp_handle(msg)
        return self._send(200, r, hdr) if r else self._send(202, None, hdr)


# ---------------------------------------------------------------- page dans Home Assistant (propriétaire seulement)
class PageHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _allowed(self):
        if self.client_address[0] not in ("172.30.32.2", "127.0.0.1"):
            return False
        allowed = {u.strip() for u in OWNER.split(",") if u.strip()}
        return not allowed or self.headers.get("X-Remote-User-Id", "") in allowed

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}") if n < 20000 else {}
        except ValueError:
            return {}

    def do_GET(self):
        if not self._allowed():
            return self._send(403, "<h2 style='font-family:sans-serif'>🔒 Boîte mail privée</h2>".encode(), "text/html; charset=utf-8")
        p = urlparse(self.path).path.rstrip("/") or "/"
        if p in ("/", "/index.html"):
            with open(os.path.join(BASE, "web", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if p == "/api/view":
            with LOCK:
                d = load()
            return self._send(200, {"etat": _status(), "mails": d["mails"][:40], "cle": KEY,
                                    "navigateur": BROWSER.error or None})
        if p == "/api/work":
            return self._send(200, work_payload())
        if p == "/api/pay-raw":
            return self._send(200, work.fetch_pay_raw(PLAN_KEY) or {})
        if p == "/api/screen":
            try:
                return self._send(200, BROWSER.call(owa.screenshot, timeout=30), "image/jpeg")
            except Exception as e:
                return self._send(503, {"ok": False, "error": str(e)})
        self._send(404, {"ok": False})

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {"ok": False})
        p = urlparse(self.path).path.rstrip("/")
        b = self._body()
        try:
            if p == "/api/click":
                BROWSER.call(owa.click, float(b["x"]), float(b["y"]), timeout=20)
            elif p == "/api/type":
                BROWSER.call(owa.type_text, str(b.get("text", ""))[:500], timeout=40)
            elif p == "/api/key":
                k = str(b.get("key", ""))
                if k not in ("Enter", "Tab", "Backspace", "Escape", "ArrowDown", "ArrowUp", "Space"):
                    return self._send(400, {"ok": False})
                BROWSER.call(owa.press, k, timeout=20)
            elif p == "/api/home":
                BROWSER.call(owa.goto_mail, timeout=90)
            elif p == "/api/read":
                return self._send(200, {"ok": True, "texte": read_mail(str(b.get("id", "")))})
            elif p == "/api/login":
                login(force=True)
                return self._send(200, refresh("après connexion"))
            elif p == "/api/refresh":
                return self._send(200, refresh("manuel"))
            else:
                return self._send(404, {"ok": False})
        except Exception as e:
            return self._send(200, {"ok": False, "error": str(e)})
        self._send(200, {"ok": True})


def main():
    BROWSER.start()
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=lambda: ThreadingHTTPServer(("0.0.0.0", 8100), McpHandler).serve_forever(), daemon=True).start()
    ctx = {"password": APP_PASSWORD, "work_payload": work_payload, "refresh": refresh, "read_mail": read_mail,
           "notify": notify, "log": log}
    threading.Thread(target=lambda: ThreadingHTTPServer(("0.0.0.0", 8101), appli.make_handler(ctx)).serve_forever(), daemon=True).start()
    log("Tesswork", VERSION, "démarré — relevé toutes les", EVERY, "min")
    ThreadingHTTPServer(("0.0.0.0", 8099), PageHandler).serve_forever()


if __name__ == "__main__":
    main()
