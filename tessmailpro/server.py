#!/usr/bin/env python3
"""MyStore (ex-Tessmail Pro) : la boîte mail pro Orange (Outlook) de Thomas, lue pour Claude.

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
import signal
import sys
import threading
import re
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
VERSION = "0.62.0"


def _options():
    try:
        with open("/data/options.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


OPT = _options()
OWNER = (OPT.get("owner_user_id") or "").strip()
EVERY = int(OPT.get("check_minutes") or 15)
RELEVES = ["07:45", "12:00", "15:30", "19:15"]   # 4 relevés de la boîte par jour (+ bouton Actualiser)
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


# ---------- pastille et notifications de l'appli (Web Push, iPhone 16.4+ avec l'appli sur l'écran d'accueil) ----------
VAPID_FILE = os.path.join(DATA, "vapid.json")


def vapid():
    """Clés de l'appli pour les notifications (créées une fois, gardées sur le mini PC)."""
    try:
        with open(VAPID_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    pub = k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    v = {"private_pem": pem, "public": base64.urlsafe_b64encode(pub).decode().rstrip("=")}
    with open(VAPID_FILE, "w") as f:
        json.dump(v, f)
    os.chmod(VAPID_FILE, 0o600)
    return v


def badge_count(d=None):
    """Nombre affiché sur l'icône : plus rien à compter (Mails, Teams et WhatsApp ont été retirés)."""
    return 0


def push(title, body, badge=None, sec="", tag="tesswork"):
    with LOCK:
        subs = list(load().get("push_subs", []))
    if not subs:
        return 0
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        return 0
    v = vapid()
    sent, dead = 0, []
    for sub in subs:
        try:
            pem = os.path.join(DATA, "vapid_private.pem")
            if not os.path.exists(pem):
                with open(pem, "w") as fh:
                    fh.write(v["private_pem"])
                os.chmod(pem, 0o600)
            webpush(sub, json.dumps({"title": title, "body": body, "badge": badge_count() if badge is None else badge, "sec": sec, "tag": tag}),
                    vapid_private_key=pem, vapid_claims={"sub": "mailto:tesswork@tesswoods.fr"}, ttl=3600)
            sent += 1
        except WebPushException as e:
            if getattr(e, "response", None) is not None and e.response.status_code in (404, 410):
                dead.append(sub.get("endpoint"))
            log("push :", str(e)[:150])
        except Exception as e:
            log("push :", str(e)[:150])
    if dead:
        with LOCK:
            d = load()
            d["push_subs"] = [x for x in d.get("push_subs", []) if x.get("endpoint") not in dead]
            save(d)
    return sent


def push_sub(sub):
    if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://"):
        return {"ok": False, "error": "Abonnement invalide"}
    with LOCK:
        d = load()
        L = [x for x in d.get("push_subs", []) if x.get("endpoint") != sub["endpoint"]]
        d["push_subs"] = (L + [sub])[-5:]
        save(d)
    push("Notifications activées ✅", "Tu verras la pastille sur l'icône MyStore quand il y a du nouveau.", tag="test")
    return {"ok": True}


def push_after_refresh():
    """Après un relevé : notification seulement s'il y a plus de nouveautés qu'avant."""
    with LOCK:
        d = load()
        n, last = badge_count(d), int(d.get("badge_last") or 0)
        d["badge_last"] = n
        save(d)
    if n > last:
        push("Du nouveau dans MyStore", "%d WhatsApp non lu%s" % (n, "s" if n > 1 else ""), badge=n, sec="wa", tag="releve")


def notify(title, msg):
    push(title, msg)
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


owa.CREDS.update(email=EMAIL, password=PASSWORD, notify=notify)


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
FOCUS_SEED_1512 = {'Acq BB': {'ro': 40.2, 'raf': -43, 'reel': 29}, 'Acq Mobile': {'ro': 47.3, 'raf': -63, 'reel': 57}, 'Toute MEV BB': {'ro': 131.2, 'raf': 11, 'reel': 46}, 'MEV Mobile': {'ro': 53.4, 'raf': -35, 'reel': 40}, 'Pro BB': {'ro': 130.1, 'raf': 1, 'reel': 6}, 'Pro Mobile': {'ro': 49.7, 'raf': -7, 'reel': 7}, 'Terminaux': {'ro': 30.7, 'raf': -280, 'reel': 124}, 'Commandes OMP': {'ro': 99.8, 'raf': 0, 'reel': 12}, 'Cybersécurité': {'ro': 46.0, 'raf': -15, 'reel': 13}, 'Accessoires Mobiles': {'ro': 38.4, 'raf': -647, 'reel': 403}, 'Accessoires Home': {'ro': 45.7, 'raf': -28, 'reel': 24}, 'Assurances': {'ro': 40.8, 'raf': -81, 'reel': 56}, 'Services Pro': {'ro': 154.7, 'raf': 10, 'reel': 28}, 'Divertissement': {'ro': 28.6, 'raf': -37, 'reel': 15}, 'Photo': {'ro': 44.8, 'raf': -182, 'reel': 148}, 'IA': {'ro': 28.5, 'raf': -1373, 'reel': 548}, 'Total Pro': {'ro': 110.4, 'raf': 4, 'reel': 41}}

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
    d.setdefault("avis", {})        # avis clients lus dans les mails « La voix du client »
    if "jours_exclus" not in d:
        d["jours_exclus"] = ["2026-12-31"]   # demandé par Thomas le 23/12 : journée exceptionnelle
    for k in ("essai", "en_cours", "error", "maj", "items", "equipe", "lus", "depuis"):   # nettoyage du 21/12 (avis Google rangés à part)
        if not isinstance(d["avis"].get(k, {}), dict) or k in ("items", "equipe"):
            d["avis"].pop(k, None)
    d.setdefault("plus_tard", {})   # mails mis de côté pour plus tard
    d.setdefault("controles", [])
    d.setdefault("agenda", {"events": [], "last_ok": "", "error": ""})   # calendrier Outlook pro
    d.setdefault("teams", {"chats": [], "last_ok": "", "error": ""})
    d.setdefault("whatsapp", {"chats": [], "connecte": False, "last_ok": "", "error": ""})
    d.setdefault("briefs", [])      # briefs Apple de la semaine pour la Team Apple #GoOuest
    d.setdefault("focus", {"data": None, "last_ok": "", "last_try": "", "error": ""})   # Focus SAP (Business Live)
    if not d.get("focus_hist"):
        d["focus_hist"] = {"2026-12-15": {"releve": "2026-12-15 14:00", "partiel": True, "tuiles": FOCUS_SEED_1512}}
    d.setdefault("vg", {"data": None, "last_ok": "", "last_try": "", "error": ""})   # Ventes Gagnantes
    d.setdefault("capinfo", {"editions": [], "textes": {}, "resumes": {}, "periodes": [], "last_ok": "", "error": ""})
    d.setdefault("lancements", {})  # « Lancement de semaine » : message + PDF joints résumés
    d.setdefault("vus", [])         # mails « lus » retirés du résumé
    d.setdefault("vus_sig", [])     # mêmes mails, par expéditeur + objet + date (l'id Outlook peut changer)
    vs = set(d["vus_sig"])
    for m in d.get("mails", []):
        if m.get("id") in d["vus"] and mail_sig(m) not in vs:
            vs.add(mail_sig(m))
            d["vus_sig"].append(mail_sig(m))
    d.setdefault("taches", {})      # tâches récurrentes faites : {"activite_mensuelle": {"2026-12": "2026-12-03 10:12"}}
    d.setdefault("ev_masques", {})  # événements que Thomas a marqués « lu » : ne plus les afficher
    d.setdefault("prevenus", {})    # réunions : qui a été prévenu (Ludovic / organisateur), clé jour|heure|titre
    d.setdefault("dates", {})       # dates relevées dans les mails (communication interne, équipe…)   # contrôles planning ↔ bulletin faits par Claude
    return d


def save(d):
    tmp = DB_PATH + ".tmp"
    txt = json.dumps(d, ensure_ascii=False, indent=1)
    # un emoji « cassé » (demi-caractère) dans un texte lu empêchait tout l'enregistrement : on le remplace
    txt = txt.encode("utf-8", "replace").decode("utf-8")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(txt)
    os.replace(tmp, DB_PATH)


# ---------- Onglet Automatisations : chaque tâche automatique peut être activée ou mise en pause (demandé par Thomas le 31/12/2026)
OUVRES, TOUS = (1, 2, 3, 4, 5), (0, 1, 2, 3, 4, 5, 6)
AUTOS = [   # clé, groupe, emoji, nom, quand, ce que ça fait, jours, heures
    ("incentive", "Messages Teams envoyés tout seuls", "🏅", "Coefficient incentive", "Jours d’ouverture à 9h", "Envoyé au groupe MAGASIN si le coefficient a changé.", OUVRES, ("09:00",)),
    ("relances", "Messages Teams envoyés tout seuls", "📋", "Relances PREDY", "Mardi à 8h30", "Chaque conseiller reçoit en privé la liste de ses commandes sans questionnaire.", (1,), ("08:30",)),
    ("avis", "Messages Teams envoyés tout seuls", "⭐", "Nouveaux avis Google", "Jours d’ouverture à 9h45, 11h30, 14h, 16h30 et 18h30", "Lit les avis Google et publie chaque nouvel avis dans le groupe MAGASIN.", OUVRES, ("09:45", "11:30", "14:00", "16:30", "18:30")),
    ("focus_matin", "Relevés des chiffres", "📊", "Focus et Business Live, le matin", "Lundi au samedi à 8h30", "Met à jour les onglets Focus et Objectif individuel.", (0, 1, 2, 3, 4, 5), ("08:30",)),
    ("focus_midi", "Relevés des chiffres", "📊", "Focus et Business Live, le midi", "Lundi au samedi à 13h", "Met à jour les onglets Focus et Objectif individuel.", (0, 1, 2, 3, 4, 5), ("13:00",)),
    ("apple", "Relevés des chiffres", "🍏", "Ventes Apple", "Tous les jours à 9h", "Met à jour les Briefs Apple (mon magasin et ma région).", TOUS, ("09:00",)),
    ("vg", "Relevés des chiffres", "🏆", "Ventes Gagnantes", "Mardi au samedi à 7h", "Challenges en cours et classements.", OUVRES, ("07:00",)),
    ("agenda", "Agenda et infos", "📅", "Agenda pro", "Tous les jours à 7h45, 12h, 15h30 et 19h15", "Lit le calendrier Outlook (onglet Agenda).", TOUS, ("07:45", "12:00", "15:30", "19:15")),
    ("capinfo", "Agenda et infos", "📰", "Cap Info", "Jeudi à 19h", "Lit la nouvelle édition (promos Apple du brief).", (3,), ("19:00",)),
    ("google", "Agenda et infos", "⭐", "Connexion Google (avis)", "Tous les jours à 7h20 et 21h", "Garde le mini PC connecté à Google pour lire les avis, et te prévient si Google le déconnecte.", TOUS, ("07:20", "21:00")),
    ("equipe", "Agenda et infos", "👥", "Planning de l’équipe", "Une fois par jour", "Heures de chacun (Objectif individuel), qui ouvre et ferme, lundis exceptionnellement ouverts.", TOUS, ()),
]


def auto_on(cle, d=None):
    """Vrai si l'automatisation est active (toutes le sont au départ)."""
    if d is None:
        with LOCK:
            d = load()
    if cle == "incentive":
        return (d.get("incentive_auto") or {}).get("actif", True)
    if cle == "relances":
        return (d.get("relances") or {}).get("actif", True)
    return cle not in (d.get("autos_off") or [])


def auto_actif(cle, on):
    """Interrupteur. Réactiver un envoi Teams après son heure n'envoie rien le jour même : il reprend au passage suivant."""
    on = bool(on)
    if cle not in [a[0] for a in AUTOS]:
        return {"ok": False, "error": "Automatisation inconnue"}
    t = dt.datetime.now()
    jour, hm = t.date().isoformat(), t.strftime("%H:%M")
    with LOCK:
        d = load()
        avant = auto_on(cle, d)
        if cle == "incentive":
            R = d.setdefault("incentive_auto", {})
            R["actif"] = on
            if on and not avant and hm >= "09:00" and not (R.get("jour") == jour and R.get("fini")):
                R.update(jour=jour, fini=now_s(), etat="réactivé, reprend au prochain passage", erreur="")
        elif cle == "relances":
            R = d.setdefault("relances", {})
            R["actif"] = on
            if on and not avant and t.weekday() == 1 and hm >= "08:30" and not (R.get("jour") == jour and R.get("fini")):
                if R.get("jour") != jour:
                    R.update(jour=jour, envois={})
                R.update(fini=now_s(), erreur="Réactivé après 8 h 30 : reprend mardi prochain.")
        else:
            if cle == "avis" and on and not avant:   # les avis arrivés pendant la pause ne partent pas
                d.setdefault("avis_google", {})["annonce_depuis"] = now_s()
            off = set(d.get("autos_off") or [])
            (off.discard if on else off.add)(cle)
            d["autos_off"] = sorted(off)
        save(d)
        log("Automatisation", cle, ":", "activée" if on else "en pause")
        return {"ok": True, "actif": on, "automatisations": autos_page(d)}


def autos_page(d):
    """Liste affichée dans l'onglet : état, dernier passage, prochain passage, dernière erreur."""
    t = dt.datetime.now()
    I, R, F, A, V = (d.get(k) or {} for k in ("incentive_auto", "relances", "focus", "apple_mag", "vg"))
    G, C, H = (d.get(k) or {} for k in ("agenda", "capinfo", "heures_equipe"))
    der = {"incentive": (I.get("fini"), I.get("erreur"), I.get("etat")), "relances": (R.get("fini"), R.get("erreur"), None),
           "focus_matin": (F.get("last_ok"), F.get("error"), None), "focus_midi": (F.get("last_ok"), F.get("error"), None),
           "apple": (A.get("maj"), A.get("error"), None), "vg": (V.get("last_ok"), V.get("error"), None),
           "agenda": (G.get("last_ok"), G.get("error"), None),
           "capinfo": (C.get("last_ok"), C.get("error"), None), "equipe": (H.get("maj"), None, None),
           "avis": tuple((d.get("avis_google") or {}).get(k) for k in ("auto_maj", "auto_erreur", "auto_etat")),
           "google": ((d.get("avis_google") or {}).get("garde"), (d.get("avis_google") or {}).get("error"), None)}
    lun, out = _lundis_ouverts(d), []
    for cle, groupe, e, nom, quand, quoi, jours, heures in AUTOS:
        proch = ""
        for i in range(15 if heures else 0):
            j = t.date() + dt.timedelta(days=i)
            if not (magasin_ouvert(j, lun) if cle in ("incentive", "avis") else j.weekday() in jours):
                continue
            h = next((h for h in heures if i or h > t.strftime("%H:%M")), None)
            if h:
                proch = "%s %s" % (j.isoformat(), h)
                break
        fait, err, etat = der[cle]
        out.append({"cle": cle, "groupe": groupe, "e": e, "nom": nom, "quand": quand, "quoi": quoi, "actif": auto_on(cle, d), "prochain": proch,
                    "dernier": fait or "", "etat": etat or "", "erreur": str(err or "")[:200]})
    return out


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
        anciens = [m for m in d["mails"] if m["id"] not in ids]
        if len(items) < 55:
            # le relevé a vu toute la boîte : un mail qui n'y est plus a été lu, rangé ou supprimé
            # → il ne doit plus compter comme non lu
            for m in anciens:
                m["non_lu"] = False
        # garde aussi les anciens mails déjà relevés (jusqu'à 400)
        merged = items + anciens
        d["mails"] = merged[:400]
        keep = {m["id"] for m in d["mails"]}
        d["bodies"] = {k: v for k, v in d["bodies"].items() if k in keep}
        d["last_ok"] = stamp
        d["last_error"] = ""
        save(d)
    new = sum(1 for m in items if m["id"] not in old)
    log("Relevé", reason, ":", len(items), "mails,", new, "nouveaux")
    read_avis()
    read_dates()
    read_lancements()
    refresh_agenda()
    refresh_capinfo()
    refresh_vg()
    refresh_focus()
    try:
        refresh_heures()
    except Exception as e:
        log("heures équipe :", e)
    return {"ok": True, "mails": len(items), "nouveaux": new}


def read_avis(limit=5):
    """Lit les mails d'avis clients pas encore analysés : note + commentaire du client."""
    with LOCK:
        d = load()
        todo = [m for m in d["mails"] if work.is_avis(m) and m["id"] not in d["avis"]][:limit]
    for m in todo:
        try:
            a = work.parse_avis(read_mail(m["id"]))
        except Exception as e:
            log("Avis illisible :", e)
            continue
        with LOCK:
            d = load()
            d["avis"][m["id"]] = a
            save(d)


def read_lancements(limit=2):
    with LOCK:
        d = load()
        todo = [m for m in d["mails"] if work.LANCEMENT_RX.search(m.get("objet", "")) and m["id"] not in d["lancements"]][:limit]
    for m in todo:
        try:
            body = work.clean_body(read_mail(m["id"]))
            pjs = BROWSER.call(owa.read_attachments, m["id"], m.get("dossier", ""), timeout=200) if m.get("pj") else []
            res = {"texte": body, "pj": [{"nom": p["nom"], "points": work.pdf_points(p["texte"]), "texte": p["texte"][:4000]} for p in pjs]}
        except Exception as e:
            log("Lancement de semaine :", e)
            continue
        with LOCK:
            d = load()
            d["lancements"][m["id"]] = res
            save(d)


_MOIS_CI = {m: i + 1 for i, m in enumerate(["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                                              "septembre", "octobre", "novembre", "décembre"])}


def ed_date(x):
    m = re.search(r"(\d{1,2})\s+(\w+)\s+(\d{4})", x.get("date", "") + " " + x.get("titre", ""))
    try:
        return dt.date(int(m.group(3)), _MOIS_CI[m.group(2).lower()], int(m.group(1))) if m else None
    except (KeyError, ValueError):
        return None


def cap_cleanup(ci):
    """Garde 4 semaines de Cap Info, plus les éditions dont une période commerciale est encore en cours."""
    today = dt.date.today()
    iso_t = today.isoformat()
    dates = {str(x["e"]): ed_date(x) for x in ci.get("editions", [])}
    def alive(p):
        if p.get("fin"):
            return p["fin"] >= iso_t
        d0 = dates.get(str(p.get("e")))
        return d0 is None or (today - d0).days <= 56
    ci["periodes"] = [p for p in ci.get("periodes", []) if alive(p)]
    live_e = {str(p.get("e")) for p in ci["periodes"]}
    keep = {e for e, d0 in dates.items() if d0 is None or (today - d0).days <= 28 or e in live_e}
    ci["editions"] = [x for x in ci.get("editions", []) if str(x["e"]) in keep]
    for key in ("textes", "resumes"):
        ci[key] = {k: v for k, v in ci.get(key, {}).items() if k in keep}
    try:
        for f in os.listdir(owa.CAP_IMG_DIR):
            if f.split("_")[0] not in keep:
                os.remove(os.path.join(owa.CAP_IMG_DIR, f))
    except OSError:
        pass
    return ci


def refresh_vg(force=False):
    """Ventes Gagnantes : une fois par jour, du mardi au samedi, à partir de 7 h (nouvel essai toutes les heures si échec)."""
    with LOCK:
        v = load()["vg"]
    t = dt.datetime.now()
    if not force:
        if not auto_on("vg") or t.weekday() in (0, 6) or t.hour < 7 or v.get("last_try", "")[:10] == t.date().isoformat():
            return
    o = _options()
    em, pw = (o.get("ventes_gagnantes_identifiant") or "").strip(), o.get("ventes_gagnantes_mot_de_passe") or ""
    if not em or not pw:
        return {"ok": False, "error": "Identifiants Ventes Gagnantes absents de la configuration"}
    with LOCK:
        d = load()
        d["vg"]["last_try"] = now_s()
        save(d)
    try:
        res = BROWSER.call(owa.vg_collect, em, pw, timeout=3000)
        err = ""
    except Exception as e:
        log("Ventes Gagnantes :", e)
        res, err = None, str(e)[:300]
    with LOCK:
        d = load()
        if res:
            d["vg"]["data"] = res
            d["vg"]["last_ok"] = now_s()
        d["vg"]["error"] = err
        save(d)
    return {"ok": not err, "error": err}


FOCUS_LOCK = threading.Lock()
FOCUS_AUTO = (("08:30", "10:30"), ("13:00", "14:30"))   # relevés automatiques du lundi au samedi (demandé par Thomas le 31/12/2026) : heure, fin des nouveaux essais


def focus_creneau(last_ok, t):
    """Créneau à relever maintenant (« 2026-12-31 13:00 »), ou None s'il n'y en a pas ou s'il a déjà été relevé depuis cette heure."""
    if t.weekday() == 6:
        return None
    for a, b in FOCUS_AUTO:
        k = t.strftime("%Y-%m-%d ") + a
        if a <= t.strftime("%H:%M") < b and (last_ok or "") < k:
            return k
    return None


def focus_loop():
    """Relevé Focus + Business Live à 8 h 30 et 13 h ; 3 essais au maximum par créneau, à 10 min d'écart."""
    BROWSER.ready.wait(120)
    creneau, essais, suivant = "", 0, 0
    while True:
        try:
            t = dt.datetime.now()
            with LOCK:
                d = load()
            k = focus_creneau(d["focus"].get("last_ok"), t)
            if k and not auto_on("focus_matin" if k.endswith("08:30") else "focus_midi", d):
                k = None
            if k and k != creneau:
                creneau, essais, suivant = k, 0, 0
            # le mardi, les relances PREDY de 8 h 30 passent d'abord (un seul navigateur pour tout)
            if k and essais < 3 and time.time() >= suivant and not relance_a_faire(d.get("relances") or {}, t):
                essais, suivant = essais + 1, time.time() + 600
                r = refresh_focus(force=True) or {}
                log("Focus, relevé automatique de", k[11:], ":", "OK" if r.get("ok") else r.get("error"))
        except Exception as e:
            log("Focus, relevé automatique :", e)
        time.sleep(20)


def refresh_focus(force=False):
    """Un seul relevé à la fois : une demande faite pendant un relevé attend la fin et reprend son résultat."""
    if not force:
        return
    if FOCUS_LOCK.acquire(blocking=False):
        try:
            return _refresh_focus(True)
        finally:
            FOCUS_LOCK.release()
    with FOCUS_LOCK:
        with LOCK:
            err = load()["focus"].get("error") or ""
    return {"ok": not err, "error": err}


def _refresh_focus(force=False):
    """Relevé Focus + Business Live du magasin."""
    with LOCK:
        f = load()["focus"]
    t = dt.datetime.now()
    if not force:
        # relevés : focus_loop (8 h 30 et 13 h) et bouton « Mettre à jour Focus »
        return
    o = _options()
    ident = ((o.get("focus_identifiant") or "").strip(), o.get("focus_mot_de_passe") or "")
    with LOCK:
        d = load()
        d["focus"]["last_try"] = now_s()
        save(d)
    try:
        try:
            res, err = BROWSER.call(owa.focus_business_live, ident, timeout=900), ""
        except Exception as e:
            # Business Live indisponible : on garde les derniers chiffres du magasin et on continue avec Focus
            log("Business Live :", e)
            with LOCK:
                prev = (load()["focus"].get("data") or {})
            res, err = {k: prev.get(k) for k in ("maj", "colonnes", "magasin")}, ""
            res["bl_erreur"] = str(e)[:200]
        try:
            res["resultats"] = BROWSER.call(owa.focus_tuiles, ident, timeout=400)
        except Exception as e:
            log("Focus résultats :", e)
            res["resultats_erreur"] = str(e)[:200]
        try:
            res["extra"] = focus_extra()
        except Exception as e:
            log("Focus extra :", e)
        try:
            refresh_bl_collab(force=True)
        except Exception as e:
            log("BL conseillers :", e)
    except Exception as e:
        log("Focus :", e)
        res, err = None, str(e)[:300]
    with LOCK:
        d = load()
        if res:
            d["focus"]["data"] = res
            d["focus"]["last_ok"] = now_s()
            # historique : un instantané par jour (le dernier relevé du jour), sur ~2 semaines
            tu = (res.get("resultats") or {}).get("tuiles") or {}
            if tu:
                h = d.setdefault("focus_hist", {})
                h[t.date().isoformat()] = {"releve": now_s(), "tuiles": {n: {k: v.get(k) for k in ("ro", "raf", "reel")} for n, v in tu.items()},
                                           "bl": {"maj": res.get("maj"), "colonnes": res.get("colonnes"), "valeurs": (res.get("magasin") or {}).get("valeurs")},
                                           "extra": res.get("extra")}
                for k in sorted(h)[:-16]:
                    h.pop(k)
        d["focus"]["error"] = err
        d["focus"]["last_end"] = now_s()
        save(d)
    return {"ok": not err, "error": err}


FOCUS_KPI_NOMS = {"Accessoires Mobiles": "Accessoires Mobiles", "2025 Voix Mobile": "Pro Mobile", "2025 Services Pro": "Services Pro",
                  "Studio": "Photo", "2025 Acquisition Mobile": "Acq Mobile", "2025 Assurances": "Assurances", "2025 MEV Mobile": "MEV Mobile",
                  "Accessoires Home": "Accessoires Home", "2025 Pro Acq BB": "Pro BB", "2025 Broadband": "Acq BB",
                  "Maison Protégée": "Commandes OMP", "Terminaux hors Prepaid hors Pro": "Terminaux", "2025 Divertissement": "Divertissement",
                  "2025 Autres MEV": "Toute MEV BB", "2025 Pro": "Total Pro", "2025 Cybersécurité": "Cybersécurité"}


def _kpi_nom(k):
    if k in FOCUS_KPI_NOMS:
        return FOCUS_KPI_NOMS[k]
    for a, b in (("MEV Mobile", "MEV Mobile"), ("Maison Protégée", "Commandes OMP")):
        if a in k:
            return b
    return k


def _focus_modele():
    """Requête « tuiles » de Focus capturée (copiée à part pour ne pas être écrasée par d'autres captures)."""
    m = os.path.join(DATA, "focus_modele.json")
    if not os.path.exists(m):
        src = os.path.join(DATA, "explore", "ina_14.json")
        with open(src, encoding="utf-8") as fh:
            req = json.load(fh)["requete"]
        if "Studio" not in req:
            raise RuntimeError("modèle de requête Focus introuvable")
        with open(m, "w", encoding="utf-8") as fh:
            fh.write(req)
    with open(m, encoding="utf-8") as fh:
        return json.loads(fh.read())


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def focus_periode(debut, fin):
    """Chiffres Focus de G587 entre deux dates (volume, CA, RAF, R/O) par objectif : {nom: {compte: valeur}}."""
    body = _focus_modele()
    body.pop("AsyncResponseRequest", None)
    noms = []
    for it in body.get("Batch", []):
        kpi = ""
        for o in _walk(it):
            if o.get("Comparison") == "BETWEEN" and "High" in o and re.match(r"\d{4}-\d{2}-\d{2}$", str(o.get("Low", ""))):
                o["Low"], o["High"] = debut, fin
            if o.get("FieldName") == "[SousKPI_LBH].key" and not kpi:
                for e in o.get("Elements") or []:
                    m = re.findall(r"\[([^\]]+)\]", str(e.get("Low", "")))
                    if m:
                        kpi = m[-1]
                        break
            if o.get("FieldName") == "[Account].key" and isinstance(o.get("Elements"), list):
                els = o["Elements"]
                lows = [str(e.get("Low")) for e in els]
                if "[Account].[parentId].&[VolReel]" in lows:
                    ref = els[lows.index("[Account].[parentId].&[VolReel]")]
                    for acc in ("CAReel", "CAObj", "VolObj"):
                        u = "[Account].[parentId].&[%s]" % acc
                        if u not in lows:
                            e2 = dict(ref)
                            e2["Low"] = u
                            els.append(e2)
        noms.append(_kpi_nom(kpi))
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=300)
    st, _, txt = t.partition(" ")
    if st != "200":
        raise RuntimeError("Focus a répondu " + st)
    rep = json.loads(txt)
    out = {}
    for nom, b in zip(noms, rep.get("Batch", [])):
        for g in b.get("Grids") or []:
            vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
            cols = next((a for a in g.get("Axes", []) if a.get("Name") == "COLUMNS"), {})
            dims = [x.get("Name") for x in cols.get("Dimensions", [])]
            if "Account" not in dims or not vals:
                continue
            ids = cols["Tuples"][dims.index("Account")]["TupleElementIds"]["Values"]
            r = {}
            for i, v in zip(ids, vals):
                k = re.sub(r".*&\[(.*)\]$", r"\1", i)
                try:
                    r[k] = round(float(v), 4)
                except (TypeError, ValueError):
                    pass
            if r and nom not in out:
                out[nom] = r
    return out


def focus_par_cc(debut, fin, hier=False, essai=False):
    """Résultats Focus par conseiller (niveau CC sous G587) : {kpi: {conseiller: {compte: valeur}}}."""
    body = _focus_modele()
    body.pop("AsyncResponseRequest", None)
    dim = {"Name": "HIER", "Axis": "Rows", "Attributes": [{"Name": "[HIER].key", "Obtainability": "Always"}, {"Name": "[HIER].description", "Obtainability": "Always"}],
           "ReadMode": "BookedAndSpaceAndState"}
    if hier:
        dim["Hierarchy"] = {"Name": "HIER_OS"}
    if essai:
        body["Batch"] = body["Batch"][:1]
    noms = []
    for it in body.get("Batch", []):
        kpi = ""
        for o in _walk(it):
            if o.get("Comparison") == "BETWEEN" and "High" in o and re.match(r"\d{4}-\d{2}-\d{2}$", str(o.get("Low", ""))):
                o["Low"], o["High"] = debut, fin
            if o.get("FieldName") == "[SousKPI_LBH].key" and not kpi:
                for e in o.get("Elements") or []:
                    m = re.findall(r"\[([^\]]+)\]", str(e.get("Low", "")))
                    if m:
                        kpi = m[-1]
                        break
            if o.get("FieldName") == "[Account].key" and isinstance(o.get("Elements"), list):
                els = o["Elements"]
                lows = [str(e.get("Low")) for e in els]
                if "[Account].[parentId].&[VolReel]" in lows:
                    ref = els[lows.index("[Account].[parentId].&[VolReel]")]
                    for acc in ("CAReel",):
                        u = "[Account].[parentId].&[%s]" % acc
                        if u not in lows:
                            e2 = dict(ref)
                            e2["Low"] = u
                            els.append(e2)
        a = (it.get("Analytics") or {}).get("Definition") or {}
        if isinstance(a.get("Dimensions"), list):
            a["Dimensions"].append(json.loads(json.dumps(dim)))
        noms.append(_kpi_nom(kpi))
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=300)
    st, _, txt = t.partition(" ")
    if st != "200":
        return {"erreur": st, "texte": txt[:1500]}
    rep = json.loads(txt)
    out = {}
    for nom, b in zip(noms, rep.get("Batch", [])):
        if "Messages" in b and not b.get("Grids"):
            out[nom] = {"messages": b.get("Messages")}
            continue
        for g in b.get("Grids") or []:
            vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
            ax = {a.get("Name"): a for a in g.get("Axes", [])}
            cols, rows = ax.get("COLUMNS", {}), ax.get("ROWS", {})
            cd = [x.get("Name") for x in cols.get("Dimensions", [])]
            if "Account" not in cd:
                continue
            ids = cols["Tuples"][cd.index("Account")]["TupleElementIds"]["Values"]
            accs = [re.sub(r".*&\[(.*)\]$", r"\1", i) for i in ids]
            rd = rows.get("Dimensions") or []
            lib = []
            if rd:
                at = {x.get("Name"): x.get("Values") for x in rd[0].get("Attributes", [])}
                keys = at.get("[HIER].key") or []
                desc = at.get("[HIER].description") or keys
                idx = rows["Tuples"][0]["MemberIndexes"]["Values"] if rows.get("Tuples") else []
                lib = [(desc[i] if i < len(desc) else "?") + " | " + (keys[i] if i < len(keys) else "") for i in idx]
            nc = len(accs)
            r = {}
            for ri, l in enumerate(lib or ["total"]):
                row = {}
                for ci, acc in enumerate(accs):
                    k = ri * nc + ci
                    if k < len(vals):
                        try:
                            row[acc] = round(float(vals[k]), 4)
                        except (TypeError, ValueError):
                            pass
                r[l] = row
            out[nom] = r
            break
    return out


def _bl_modele():
    """Requête du tableau Business Live (une ligne par magasin), copiée à part."""
    m = os.path.join(DATA, "bl_modele.json")
    if not os.path.exists(m):
        for f in sorted(os.listdir(os.path.join(DATA, "explore"))):
            if not f.startswith("ina_"):
                continue
            try:
                with open(os.path.join(DATA, "explore", f), encoding="utf-8") as fh:
                    req = json.load(fh).get("requete") or ""
            except Exception:
                continue
            if "C62LRHLGMPTO48723PB8W51JWG" in req and '"Name":"Magasin"' in req and '"Axis":"Rows"' in req and len(req) > 50000:
                with open(m, "w", encoding="utf-8") as fh:
                    fh.write(req)
                break
        else:
            raise RuntimeError("modèle Business Live introuvable : ouvre Business Live avec explorer_page")
    with open(m, encoding="utf-8") as fh:
        return json.loads(fh.read())


def _bl_colonnes():
    """Nom technique de chaque colonne du Business Live → libellé affiché (Placements, Acq BB…), d'après le tableau des magasins."""
    f = os.path.join(DATA, "bl_colonnes.json")
    if os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            return json.load(fh)
    body = _bl_modele()
    body.pop("AsyncResponseRequest", None)
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=300)
    st, _, txt = t.partition(" ")
    rep = json.loads(txt) if st == "200" else {}
    m = {}
    for b in rep.get("Batch", []):
        for g in b.get("Grids") or []:
            ax = {x.get("Name"): x for x in g.get("Axes", [])}
            rd = (ax.get("ROWS") or {}).get("Dimensions") or []
            if not rd or rd[0].get("Name") != "Magasin":
                continue
            cd = (ax.get("COLUMNS") or {}).get("Dimensions") or []
            ci = next((k for k, x in enumerate(cd) if x.get("Name") == "Account"), None)
            if ci is None:
                continue
            names = {x.get("Name"): x.get("Values") for x in cd[ci].get("Attributes", [])}.get("[Account].name") or []
            idx = ax["COLUMNS"]["Tuples"][ci]["MemberIndexes"]["Values"]
            if len(idx) == len(owa.BL_COLS):
                m = {names[j]: owa.BL_COLS[c] for c, j in enumerate(idx) if j < len(names)}
    if m:
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(m, fh, ensure_ascii=False)
    return m


def bl_par_collab(mag="G587 Guérande"):
    """Business Live du jour, une ligne par collaborateur du magasin : {nom: {colonne: valeur}}."""
    colmap = _bl_colonnes()
    body = _bl_modele()
    body.pop("AsyncResponseRequest", None)
    libs = {}      # identifiant de colonne → libellé (« Acq BB », « Terminaux »…) : membres de la dimension Account seulement
    for it in body.get("Batch", []):
        for d in ((it.get("Analytics") or {}).get("Definition") or {}).get("Dimensions") or []:
            if d.get("Name") != "Account":
                continue
            for m in d.get("Members") or []:
                n = m.get("Name") or ""
                if n.startswith("[Account].[parentId].&[") and m.get("Description"):
                    libs.setdefault(re.sub(r".*&\[(.*)\]$", r"\1", n), m["Description"])
    for it in body.get("Batch", []):
        a = (it.get("Analytics") or {}).get("Definition") or {}
        dims = a.get("Dimensions")
        if not isinstance(dims, list) or not any(d.get("Name") == "Magasin" and d.get("Axis") == "Rows" for d in dims):
            continue
        for i, d in enumerate(dims):
            if d.get("Name") == "Magasin":
                dims[i] = {"Name": "Collaborateur", "Axis": "Rows", "ReadMode": "Booked",
                           "Attributes": [{"Name": "Collaborateur.ID", "Obtainability": "Always"}, {"Name": "Collaborateur.Description", "Obtainability": "Always"}],
                           "ResultStructure": [{"Result": "Members", "Visibility": "Visible"}]}
        filt = {"SetOperand": {"Elements": [{"Comparison": "=", "Low": mag}], "FieldName": "Magasin.ID"}}
        df = a.setdefault("DynamicFilter", {})
        if df.get("Selection"):
            df["Selection"] = {"Operator": {"Code": "And", "SubSelections": [df["Selection"], filt]}}
        else:
            df["Selection"] = filt
        a.pop("Sort", None)
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=300)
    try:
        with open(os.path.join(DATA, "explore", "bl_debug.json"), "w", encoding="utf-8") as fh:
            json.dump({"requete": json.dumps(body, ensure_ascii=False), "reponse": t}, fh, ensure_ascii=False)
    except OSError:
        pass
    st, _, txt = t.partition(" ")
    if st != "200":
        return {"erreur": st, "texte": txt[:1500]}
    rep = json.loads(txt)
    out = {}
    for b in rep.get("Batch", []):
        if b.get("Messages") and not b.get("Grids"):
            out["_messages"] = b.get("Messages")
        for g in b.get("Grids") or []:
            ax = {x.get("Name"): x for x in g.get("Axes", [])}
            rows, cols = ax.get("ROWS", {}), ax.get("COLUMNS", {})
            rd = rows.get("Dimensions") or []
            if not rd or rd[0].get("Name") != "Collaborateur":
                continue
            at = {x.get("Name"): x.get("Values") for x in rd[0].get("Attributes", [])}
            desc = at.get("Collaborateur.Description") or at.get("Collaborateur.ID") or []
            ids = at.get("Collaborateur.ID") or desc
            ridx = rows["Tuples"][0]["MemberIndexes"]["Values"]
            cd = cols.get("Dimensions") or []
            ci = next((k for k, x in enumerate(cd) if x.get("Name") == "Account"), None)
            if ci is None:
                continue
            cat = {x.get("Name"): x.get("Values") for x in cd[ci].get("Attributes", [])}
            cdesc = [libs.get(x, "") for x in (cat.get("[Account].name") or [])]
            cidx = cols["Tuples"][ci]["MemberIndexes"]["Values"]
            vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
            nc = len(cidx)
            for r, mi in enumerate(ridx):
                nom = (desc[mi] if mi < len(desc) and desc[mi] else (ids[mi] if mi < len(ids) else "?")).strip()
                row = {}
                # même ordre de colonnes que le tableau Business Live affiché (Placements, Acq BB, …)
                anames = cat.get("[Account].name") or []
                noms_col = [colmap.get(anames[cj], "") if cj < len(anames) else "" for cj in cidx]
                for c, cj in enumerate(cidx):
                    k = r * nc + c
                    if k < len(vals) and noms_col[c]:
                        try:
                            row[noms_col[c]] = round(float(vals[k]), 4)
                        except (TypeError, ValueError):
                            pass
                out[nom] = row
    return out


def bl_comptes(mag="G587 Guérande", attrs=None):
    """Diagnostic : tous les comptes (Account) et familles du Business Live du jour pour le magasin, avec leurs valeurs."""
    body = _bl_modele()
    body.pop("AsyncResponseRequest", None)
    garde = None
    for it in body.get("Batch", []):
        a = (it.get("Analytics") or {}).get("Definition") or {}
        dims = a.get("Dimensions")
        if not isinstance(dims, list) or not any(d.get("Name") == "Magasin" and d.get("Axis") == "Rows" for d in dims):
            continue
        autres = [d for d in dims if d.get("Name") not in ("Magasin", "Account")]
        acc = {"Name": "Account", "Axis": "Rows", "ReadMode": "Booked", "Hierarchy": {"Name": "parentId"},
               "Attributes": [{"Name": x, "Obtainability": "Always"} for x in (attrs or ["[Account].name", "[Account].description"])],
               "ResultStructure": [{"Result": "Members", "Visibility": "Visible"}]}
        sf = {"Name": "SousFamille", "Axis": "Rows", "ReadMode": "Booked",
              "Attributes": [{"Name": "SousFamille.ID", "Obtainability": "Always"}],
              "ResultStructure": [{"Result": "Members", "Visibility": "Visible"}]}
        a["Dimensions"] = [acc, sf] + autres
        filt = {"SetOperand": {"Elements": [{"Comparison": "=", "Low": mag}], "FieldName": "Magasin.ID"}}
        df = a.setdefault("DynamicFilter", {})
        df["Selection"] = {"Operator": {"Code": "And", "SubSelections": [df["Selection"], filt]}} if df.get("Selection") else filt
        a.pop("Sort", None)
        garde = it
        break
    if not garde:
        return {"erreur": "pas de requête magasin dans le modèle"}
    body["Batch"] = [garde]
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=300)
    st, _, txt = t.partition(" ")
    if st != "200":
        return {"erreur": st, "texte": txt[:2000]}
    rep = json.loads(txt)
    out = []
    for b in rep.get("Batch", []):
        if b.get("Messages"):
            out.append({"messages": b.get("Messages")})
        for g in b.get("Grids") or []:
            ax = {x.get("Name"): x for x in g.get("Axes", [])}
            rows = ax.get("ROWS", {})
            rd = rows.get("Dimensions") or []
            vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
            cols = len(((ax.get("COLUMNS") or {}).get("Tuples") or [{}])[0].get("MemberIndexes", {}).get("Values") or [0]) or 1
            att = [{x.get("Name"): x.get("Values") for x in d.get("Attributes", [])} for d in rd]
            tup = [t0["MemberIndexes"]["Values"] for t0 in rows.get("Tuples", [])]
            for r in range(len(tup[0]) if tup else 0):
                lab = []
                for di, d in enumerate(att):
                    mi = tup[di][r]
                    lab.append(" | ".join(str((v or [""])[mi]) if mi < len(v or []) else "" for v in d.values()))
                out.append({"ligne": lab, "valeurs": vals[r * cols:(r + 1) * cols]})
    return out or {"brut": txt[:4000], "requete": json.dumps(garde, ensure_ascii=False)[:3000]}


def focus_noeud(chemin, debut, fin):
    """Un nœud de la hiérarchie des objectifs Focus (ex. « 2025 Toute MEV].[2025 MEV ») : {VolReel, VolObj, …} pour G587."""
    body = _focus_modele()
    body.pop("AsyncResponseRequest", None)
    it = body["Batch"][3]
    for o in _walk(it):
        if o.get("Comparison") == "BETWEEN" and "High" in o:
            o["Low"], o["High"] = debut, fin
        if o.get("FieldName") == "[SousKPI_LBH].key":
            for e in o.get("Elements") or []:
                e["Low"] = "[SousKPI_LBH].[Hier_KPI].[(all)].[Focus].[%s]" % chemin
        if o.get("FieldName") == "[Account].key" and isinstance(o.get("Elements"), list):
            ref = o["Elements"][0]
            lows = [e.get("Low") for e in o["Elements"]]
            for acc in ("VolReel", "VolObj"):
                u = "[Account].[parentId].&[%s]" % acc
                if u not in lows:
                    e2 = dict(ref)
                    e2["Low"] = u
                    o["Elements"].append(e2)
    body["Batch"] = [it]
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=200)
    st, _, txt = t.partition(" ")
    if st != "200":
        return {}
    for g in (json.loads(txt).get("Batch") or [{}])[0].get("Grids") or []:
        vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
        cols = next((a for a in g.get("Axes", []) if a.get("Name") == "COLUMNS"), {})
        dims = [x.get("Name") for x in cols.get("Dimensions", [])]
        if "Account" not in dims:
            continue
        ids = cols["Tuples"][dims.index("Account")]["TupleElementIds"]["Values"]
        r = {}
        for i, v in zip(ids, vals):
            try:
                r[re.sub(r".*&\[(.*)\]$", r"\1", i)] = round(float(v), 4)
            except (TypeError, ValueError):
                pass
        return r
    return {}


# coefficient incentive : les 7 indicateurs (objectif « à date » = cumul des objectifs jour par jour)
INC_KPI = ["Acq BB", "Acq Mobile", "Pro BB", "Pro Mobile", "Assurances", "Terminaux", "Commandes OMP"]
INC_MEV = "2025 Toute MEV].[2025 MEV"   # MEV Mobile et Broadband GP


def focus_incentive(v):
    """Objectifs à date (jusqu'à la veille v, et jusqu'à ce soir) et MEV GP pour le coefficient incentive."""
    j = dt.date.today()
    d0 = j.replace(day=1)
    fm = (j.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    garde = lambda r: {k: {c: (r.get(k) or {}).get(c) for c in ("VolReel", "VolObj")} for k in INC_KPI}
    res = {"veille": v.isoformat()}
    res["a_date"] = garde(focus_periode(d0.isoformat(), v.isoformat())) if v >= d0 else {}
    res["a_auj"] = garde(focus_periode(d0.isoformat(), j.isoformat()))
    res["mev"] = {"mois": focus_noeud(INC_MEV, d0.isoformat(), fm.isoformat()),
                  "a_date": focus_noeud(INC_MEV, d0.isoformat(), v.isoformat()) if v >= d0 else {},
                  "a_auj": focus_noeud(INC_MEV, d0.isoformat(), j.isoformat())}
    return res


def focus_id(kid, debut, fin):
    """Un objectif Focus par son identifiant (ex. IA) : {VolReel, VolObj, CAReel, …} pour G587 entre deux dates."""
    body = _focus_modele()
    body.pop("AsyncResponseRequest", None)
    it = body["Batch"][3]
    for o in _walk(it):
        if o.get("Comparison") == "BETWEEN" and "High" in o:
            o["Low"], o["High"] = debut, fin
        if o.get("FieldName") == "[SousKPI_LBH].key":
            o.clear()
            o.update({"Elements": [{"Comparison": "=", "Low": kid}], "FieldName": "SousKPI_LBH.ID"})
        if o.get("FieldName") == "[Account].key" and isinstance(o.get("Elements"), list):
            ref = o["Elements"][0]
            lows = [e.get("Low") for e in o["Elements"]]
            for acc in ("VolReel", "VolObj", "CAReel", "CAObj", "RAF"):
                u = "[Account].[parentId].&[%s]" % acc
                if u not in lows:
                    e2 = dict(ref)
                    e2["Low"] = u
                    o["Elements"].append(e2)
    body["Batch"] = [it]
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=200)
    st, _, txt = t.partition(" ")
    if st != "200":
        return {}
    for g in (json.loads(txt).get("Batch") or [{}])[0].get("Grids") or []:
        vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
        cols = next((a for a in g.get("Axes", []) if a.get("Name") == "COLUMNS"), {})
        dims = [x.get("Name") for x in cols.get("Dimensions", [])]
        if "Account" not in dims:
            continue
        ids = cols["Tuples"][dims.index("Account")]["TupleElementIds"]["Values"]
        r = {}
        for i, v in zip(ids, vals):
            try:
                r[re.sub(r".*&\[(.*)\]$", r"\1", i)] = round(float(v), 4)
            except (TypeError, ValueError):
                pass
        return r
    return {}


FOCUS_IA = "Focus-2025 Protection et Sécurité-IA-IA"


def _indiv(brut):
    """Résultats Focus par conseiller → {NOM PRENOM: {objectif: {VolReel, CAReel, C4A#CALC0}}}."""
    ind = {}
    for kpi, rows in (brut or {}).items():
        if not isinstance(rows, dict):
            continue
        for lib, v in rows.items():
            nom = lib.split(" | ")[0].strip()
            if not isinstance(v, dict) or not re.search(r"\| G\d+-\d+", lib):
                continue
            ind.setdefault(nom, {})[kpi] = {k: v[k] for k in ("VolReel", "CAReel", "C4A#CALC0") if k in v}
    return ind


def focus_extra():
    """Mois en cours + trimestre en cours (CA accessoires, retard trimestriel Photo…)."""
    j = dt.date.today()
    fm = (j.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    q0 = j.replace(month=3 * ((j.month - 1) // 3) + 1, day=1)
    res = {"mois": focus_periode(j.replace(day=1).isoformat(), fm.isoformat()), "trim_debut": q0.isoformat(), "trim_fin": fm.isoformat() if j.month % 3 == 0 else None}
    res["trim"] = focus_periode(q0.isoformat(), fm.isoformat()) if q0.month != j.month else res["mois"]
    try:   # IA : pas dans la requête des tuiles, lu à part
        res["mois"]["IA"] = focus_id(FOCUS_IA, j.replace(day=1).isoformat(), fm.isoformat())
    except Exception as e:
        log("Focus IA :", e)
    try:
        # résultats de chaque conseiller sur le mois (niveau CC de Focus)
        res["indiv"] = _indiv(focus_par_cc(j.replace(day=1).isoformat(), fm.isoformat()))
    except Exception as e:
        log("Focus par conseiller :", e)
    try:
        # Focus est mis à jour la nuit : on lit les ventes exactes de la veille (dernier jour d'ouverture)
        v = j - dt.timedelta(days=1)
        while v.weekday() == 6:
            v -= dt.timedelta(days=1)
        res["jour"] = focus_periode(v.isoformat(), v.isoformat())
        res["jour_date"] = v.isoformat()
        try:   # qui a fait quoi la veille (chiffres exacts de Focus, par conseiller)
            res["indiv_jour"] = _indiv(focus_par_cc(v.isoformat(), v.isoformat()))
        except Exception as e:
            log("Focus par conseiller (veille) :", e)
        try:
            res["jour"]["IA"] = focus_id(FOCUS_IA, v.isoformat(), v.isoformat())
        except Exception as e:
            log("Focus IA jour :", e)
    except Exception as e:
        log("Focus jour :", e)
    try:
        v = j - dt.timedelta(days=1)
        while v.weekday() == 6:
            v -= dt.timedelta(days=1)
        res["incentive"] = focus_incentive(v)
    except Exception as e:
        log("Focus incentive :", e)
    return res


def refresh_heures(force=False):
    """Heures de présence de chaque conseiller sur le mois (planning équipe Flexiplanning), pour les objectifs individuels."""
    t = dt.datetime.now()
    with LOCK:
        h = load().get("heures_equipe") or {}
    mois = t.strftime("%Y-%m")
    if not force and not auto_on("equipe"):
        return h
    if not force and h.get("v") == 2 and h.get("mois") == mois and h.get("maj", "")[:10] == t.date().isoformat():
        return h        # une fois par jour suffit
    j0 = t.date().replace(day=1)
    fin = (j0.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    jours = dict(h.get("jours") or {}) if h.get("mois") == mois and h.get("v") == 2 else {}
    j = j0
    while j < fin:
        k = j.isoformat()
        # les jours passés (avant hier) ne changent plus : on garde le cache
        if j.weekday() != 6 and (k not in jours or j >= t.date() - dt.timedelta(days=1)):
            m = work.minutes_jour(work.fetch_team(PLAN_KEY, k, max_age=3600))
            if m is not None:
                jours[k] = m
        j += dt.timedelta(days=1)
    pers = {}
    for k, m in jours.items():
        for nom, mn in m.items():
            p = pers.setdefault(nom, {"minutes": 0, "jours": 0, "fait": 0})
            p["minutes"] += mn
            p["jours"] += 1
            if k < t.date().isoformat():
                p["fait"] += mn
    h = {"v": 2, "mois": mois, "maj": now_s(), "jours": jours, "personnes": pers, "jours_lus": len(jours)}
    with LOCK:
        d = load()
        d["heures_equipe"] = h
        save(d)
    return h


def pdf_prepare(html):
    """PDF fabriqué sur le mini PC à partir du tableau envoyé par MyStore ; téléchargé ensuite par /api/pdf?id=…"""
    if not html or len(html) > 1400000:
        return {"ok": False, "error": "Contenu vide ou trop gros"}
    try:
        b = BROWSER.call(owa.html_pdf, html, timeout=120)
    except Exception as e:
        return {"ok": False, "error": "PDF impossible : " + str(e)[:200]}
    d = os.path.join(DATA, "pdf")
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):          # on ne garde que les derniers
        if time.time() - os.path.getmtime(os.path.join(d, f)) > 3600:
            os.remove(os.path.join(d, f))
    pid = secrets.token_hex(8)
    with open(os.path.join(d, pid + ".pdf"), "wb") as fh:
        fh.write(b)
    return {"ok": True, "id": pid}


def pdf_get(pid):
    if not re.fullmatch(r"[0-9a-f]{16}", pid or ""):
        return None
    f = os.path.join(DATA, "pdf", pid + ".pdf")
    if not os.path.exists(f):
        return None
    with open(f, "rb") as fh:
        return fh.read()


def refresh_bl_collab(force=False):
    """Ventes du jour de chaque conseiller (Business Live) : toutes les 30 min pendant l'ouverture du magasin."""
    t = dt.datetime.now()
    with LOCK:
        c = load().get("bl_collab") or {}
    # hors ouverture, le Business Live montre encore la veille : on ne relève pas (même sur demande)
    if t.weekday() == 6 or not (dt.time(9, 40) <= t.time() <= dt.time(20, 0)):
        return
    if not force:   # seulement à la demande (avec le relevé Focus)
        return
    try:
        r = bl_par_collab()
    except Exception as e:
        log("Business Live par conseiller :", e)
        return
    vend = {k: v for k, v in r.items() if isinstance(v, dict) and k != "Objectif" and not k.startswith("_")}
    if not vend:
        return
    with LOCK:
        d = load()
        d["bl_collab"] = {"maj": now_s(), "jour": t.date().isoformat(), "vendeurs": vend}
        h = (d.get("focus_hist") or {}).get(t.date().isoformat())
        if isinstance(h, dict):
            h["collab"] = vend          # dernier relevé par conseiller de la journée (pour revenir dessus avec le curseur)
        save(d)


def focus_refresh_bg():
    threading.Thread(target=refresh_focus, kwargs={"force": True}, daemon=True).start()
    return {"ok": True, "message": "Relevé Focus lancé (2-3 minutes)"}


def vg_refresh_bg():
    threading.Thread(target=refresh_vg, kwargs={"force": True}, daemon=True).start()
    return {"ok": True, "message": "Relevé Ventes Gagnantes lancé (quelques minutes)"}


def refresh_capinfo(force=False):
    """Une fois par jour : liste des Cap Info et texte des nouvelles éditions."""
    with LOCK:
        c = load()["capinfo"]
    if not force:
        t = dt.datetime.now()
        last = c.get("last_ok", "")
        # une seule fois par semaine : le jeudi à partir de 19 h (un seul essai)
        if not auto_on("capinfo") or t.weekday() != 3 or t.hour < 19 or c.get("last_try", "")[:10] == t.date().isoformat():
            return
        with LOCK:
            d = load()
            d["capinfo"]["last_try"] = now_s()
            save(d)
    try:
        eds = BROWSER.call(owa.capinfo_list, 8, timeout=200)
        if not eds:
            raise RuntimeError("Aucune édition trouvée sur l'intranet")
        new = [x for x in eds if str(x["e"]) not in c.get("textes", {})][:3]
        textes = {}
        for x in new:
            textes[str(x["e"])] = BROWSER.call(owa.capinfo_read, x["e"], timeout=300)
    except Exception as e:
        log("Cap Info :", e)
        with LOCK:
            d = load()
            d["capinfo"]["error"] = str(e)
            save(d)
        return
    with LOCK:
        d = load()
        ci = d["capinfo"]
        ci["editions"] = eds
        ci["textes"].update(textes)
        keep = {str(x["e"]) for x in eds}
        ci["textes"] = {k: v for k, v in ci["textes"].items() if k in keep}
        ci["last_ok"], ci["error"] = now_s(), ""
        cap_cleanup(ci)
        save(d)
    log("Cap Info :", len(eds), "éditions,", len(textes), "nouvelle(s)")


def releve_whatsapp():
    """Messages WhatsApp non lus, puis notification s'il y a du nouveau."""
    refresh_whatsapp()
    try:
        push_after_refresh()
    except Exception as e:
        log("pastille :", e)


def refresh_whatsapp():
    """WhatsApp Business : discussions non lues, avec les relevés de mails (4 fois par jour)."""
    try:
        chats = BROWSER.call(owa.wa_list, timeout=120)
        err, ok = "", True
    except Exception as e:
        chats, err, ok = None, str(e)[:200], False
    with LOCK:
        d = load()
        w = d["whatsapp"]
        if chats is not None:
            w["chats"], w["last_ok"] = chats, now_s()
            w["total"] = owa._WA.get("total", 0)
        w["connecte"], w["error"] = ok, err
        save(d)


def wa_link():
    """État de la liaison WhatsApp et QR code à scanner."""
    r = BROWSER.call(owa.wa_state, timeout=90)
    with LOCK:
        d = load()
        d["whatsapp"]["connecte"] = r.get("connecte", False)
        save(d)
    if r.get("connecte"):
        threading.Thread(target=refresh_whatsapp, daemon=True).start()
    return r


def refresh_teams():
    try:
        chats = BROWSER.call(owa.teams_list, timeout=180)
    except Exception as e:
        log("Teams :", e)
        with LOCK:
            d = load()
            d["teams"]["error"] = str(e)
            save(d)
        return
    with LOCK:
        d = load()
        d["teams"] = {"chats": chats, "last_ok": now_s(), "error": ""}
        save(d)


def teams_send(email, message):
    if not re.fullmatch(r"[\w.+-]+@orange-store\.com", email or ""):
        raise RuntimeError("Destinataire non autorisé (adresses @orange-store.com seulement)")
    if not (message or "").strip():
        raise RuntimeError("Message vide")
    log("Teams : envoi demandé à", email)
    try:
        BROWSER.call(owa.teams_send, email, message[:2000], timeout=240)
    except Exception as e:
        log("Teams : envoi échoué à", email, ":", e)
        raise
    log("Teams : message envoyé à", email)
    return {"ok": True}


BRIEF_CHAT = "Team Apple"


def sel_magasins():
    """Magasins de la région SEL lus dans le dernier fichier Excel de Fabien (onglets Synth Apple + KPI RR)."""
    try:
        with open(os.path.join(owa.DATA, "explore", "dernier_classeur.json"), encoding="utf-8") as f:
            F = json.load(f)["feuilles"]
    except Exception:
        return []
    noms = set()
    for l in F.get("Synth Apple", []):
        c = [x.strip() for x in l.split("|")]
        if len(c) > 3 and c[2] == "SEL" and c[3] and c[3] != "SEL":
            noms.add(c[3])
    num = lambda x: float(x) if re.fullmatch(r"-?[0-9.]+", x or "") else (0 if x == "" else None)
    if not noms:   # nouveau format (un seul onglet) : les magasins sont juste au-dessus de la ligne totale de leur région
        bloc = []
        for l in F.get("KPI RR", []):
            c0 = l.split("|")[0].strip()
            if re.match(r"[A-Z]\d{3}\b", c0):
                bloc.append(c0)
            elif re.fullmatch(r"[A-Z]{3}", c0) or re.match(r"(Total|Grand |Ile de)", c0):
                if c0 == "SEL":
                    noms.update(bloc)
                bloc = []
    out = []
    for l in F.get("KPI RR", []):
        c = [x.strip() for x in l.split("|")]
        if c and c[0] in noms and len(c) >= 9:
            out.append({"nom": c[0], "apple": num(c[4]), "tw": num(c[5]), "montres": num(c[6]), "tx": num(c[7]), "fsm": num(c[2]), "pdm": num(c[3]), "ca": num(c[8])})
    out.sort(key=lambda m: -(m["tx"] or 0))
    return out


def sel_resume():
    """Ligne totale SEL, rang de SEL parmi les régions (taux TW + montres) et total national, depuis « KPI RR »."""
    try:
        with open(os.path.join(owa.DATA, "explore", "dernier_classeur.json"), encoding="utf-8") as f:
            F = json.load(f)["feuilles"]
    except Exception:
        return {}
    num = lambda x: float(x) if re.fullmatch(r"-?[0-9.]+", x or "") else None
    lig = lambda c: {"apple": num(c[4]), "tw": num(c[5]), "montres": num(c[6]), "tx": num(c[7]), "fsm": num(c[2]), "pdm": num(c[3]), "ca": num(c[8])}
    regions, nat, sel = [], None, None
    for l in F.get("KPI RR", []):
        c = [x.strip() for x in l.split("|")]
        if len(c) < 9:
            continue
        if re.fullmatch(r"[A-Z]{3}", c[0]):
            regions.append((c[0], lig(c)))
            if c[0] == "SEL":
                sel = lig(c)
        elif nat is None and re.search(r"total|national|france", c[0], re.I):
            nat = lig(c)
    rk = sorted([r for r in regions if r[1]["tx"] is not None], key=lambda r: -r[1]["tx"])
    h = [x.strip() for x in (F.get("KPI RR") or [""])[0].split("|")]
    lib = h[2] if len(h) > 2 and h[2] and not re.match(r"-?[0-9.]+$", h[2]) else "FSM"
    rang = next((i + 1 for i, r in enumerate(rk) if r[0] == "SEL"), None)
    return {"sel": sel, "national": nat, "rang": rang, "nb_regions": len(rk), "lib_fsm": lib}


def apple_dl(lien):
    """Lien de partage SharePoint « /:x:/g/personal/<dossier>/<code> » → lien de téléchargement (lecture seule)."""
    m = re.match(r"(https://[a-z0-9-]+\.sharepoint\.com)/:x:/[a-z]/personal/([^/]+)/([^/?#]+)", lien or "")
    return "%s/personal/%s/_layouts/15/download.aspx?share=%s" % m.groups() if m else ""


def refresh_apple(force=False):
    """Tableau des résultats Apple de la région SEL : lit le dernier Excel de Fabien (groupe « Apple Champion »),
    téléchargé en mémoire et jamais modifié. Fait par le mini PC seul (aucun crédit Claude)."""
    with LOCK:
        A = load().get("apple_region") or {}
    t = dt.datetime.now()
    if not force:
        if not auto_on("apple"):
            return A
        if A.get("source") == "focus" and (A.get("maj") or "") > (t - dt.timedelta(days=3)).strftime("%Y-%m-%d %H:%M"):
            return A   # tableau déjà fait depuis Focus : le fichier de Fabien n'est plus nécessaire
        if A.get("depose") and (A.get("maj") or "") > (t - dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M"):
            return A   # Thomas vient de déposer le fichier lui-même : on n'y touche pas
        # automatique : le lundi après 19 h et le mardi matin, une seule fois par nouveau fichier
        if not ((t.weekday() == 0 and t.hour >= 19) or (t.weekday() == 1 and t.hour < 12)):
            return A
        if (A.get("essai") or "")[:10] == t.date().isoformat():   # un seul essai par jour (lundi soir, mardi matin)
            return A
    try:
        with LOCK:
            d = load()
            d.setdefault("apple_region", {})["essai"] = now_s()
            save(d)
        depuis = (t.date() - dt.timedelta(days=14)).isoformat()
        msgs = BROWSER.call(owa.teams_history, "Apple Champion", depuis, timeout=300)
        cand = []
        for m in msgs:
            for f in (m.get("fichiers") or []):
                u = re.search(r"https://[a-z0-9-]+\.sharepoint\.com/:x:/[^\s\"']+", (f.get("lien") or "") + " " + (f.get("nom") or ""))
                if u and apple_dl(u.group(0)):
                    cand.append((m, {"lien": u.group(0), "nom": (f.get("nom") or "").split("\n")[0].strip()}))
        if not cand:
            raise RuntimeError("Pas de fichier Excel publié dans « Apple Champion » depuis le " + depuis[8:10] + "/" + depuis[5:7])
        m, f = cand[-1]
        if not force and A.get("lien") == f["lien"] and A.get("magasins"):
            return A
        BROWSER.call(owa.web_explore, f["lien"], ["excel:" + apple_dl(f["lien"])], 5, ("", ""), timeout=600)
        mags = sel_magasins()
        if not mags:
            raise RuntimeError("Fichier lu mais aucun magasin SEL trouvé (onglets « KPI RR » / « Synth Apple »)")
        R = dict(sel_resume(), magasins=mags, maj=now_s(), essai=now_s(), lien=f["lien"], fichier=(f.get("nom") or "")[:120],
                 publie=m.get("heure") or "", auteur=m.get("auteur") or "", error="")
        with LOCK:
            d = load()
            R["precedent"] = apple_precedent(d.get("apple_region") or {}, R)
            d["apple_region"] = region_appliquer(R, region_codes(d))
            b = (d["briefs"] or [{}])[0]
            if b and not b.get("envoye"):   # le brouillon en cours prend le tableau à jour
                b["magasins"] = R["magasins"]
            save(d)
        log("Apple : tableau SEL lu (%d magasins) depuis %s" % (len(mags), R["fichier"]))
        return R
    except Exception as e:
        log("Apple : tableau SEL :", e)
        with LOCK:
            d = load()
            d.setdefault("apple_region", {})["error"] = str(e)[:300]
            save(d)
            return d["apple_region"]


MOIS_FICHIER = ("janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre", "novembre", "decembre")


def apple_precedent(avant, R):
    """Résultats du fichier précédent, gardés pour montrer les progressions : seulement si c'est le même mois et que le cumul a augmenté."""
    mois = lambda f: next((m for m in MOIS_FICHIER if m in _sans_accent(f)), "")
    tot = lambda M: sum(m.get("apple") or 0 for m in M or [])
    avm = avant.get("magasins_fichier") or avant.get("magasins")
    m0, m1 = mois(avant.get("fichier")), mois(R.get("fichier"))
    if not m0 or m0 != m1:
        return []
    if tot(avm) < tot(R["magasins"]):
        return [{k: m.get(k) for k in ("nom", "apple", "tw", "montres", "tx")} for m in avm or []]
    return avant.get("precedent") or []   # même fichier relu : on garde la comparaison déjà connue


def apple_depot(nom, b64):
    """Fichier Excel de Fabien glissé par Thomas dans l'onglet Brief Région : lu en mémoire, jamais modifié ni renvoyé."""
    import base64
    try:
        data = base64.b64decode(b64 or "", validate=True)
    except Exception:
        return {"ok": False, "error": "Fichier illisible"}
    if data[:2] != b"PK":
        return {"ok": False, "error": "Ce n'est pas un fichier Excel .xlsx"}
    f = os.path.join(owa.DATA, "explore", "dernier_classeur.json")
    os.makedirs(os.path.dirname(f), exist_ok=True)
    ancien = None
    if os.path.exists(f):
        with open(f, encoding="utf-8") as fh:
            ancien = fh.read()
    try:
        feuilles = owa.classeur_feuilles(data)
        with open(f, "w", encoding="utf-8") as fh:
            json.dump({"url": "", "lu": now_s(), "feuilles": feuilles}, fh, ensure_ascii=False)
        mags = sel_magasins()
        if not mags:
            raise RuntimeError("aucun magasin SEL trouvé (onglets « KPI RR » / « Synth Apple »)")
        R = dict(sel_resume(), magasins=mags, maj=now_s(), essai=now_s(), lien="", fichier=str(nom or "Excel de Fabien")[:120],
                 publie="", auteur="", error="", depose=True)
    except Exception as e:
        if ancien is not None:   # on remet le tableau d'avant
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(ancien)
        elif os.path.exists(f):
            os.remove(f)
        return {"ok": False, "error": "Fichier non reconnu : " + str(e)[:200]}
    with LOCK:
        d = load()
        R["precedent"] = apple_precedent(d.get("apple_region") or {}, R)
        d["apple_region"] = region_appliquer(R, region_codes(d))
        b = (d["briefs"] or [{}])[0]
        if b and not b.get("envoye"):
            b["magasins"] = R["magasins"]
        save(d)
    log("Apple : fichier déposé par Thomas (%d magasins)" % len(mags))
    return {"ok": True, "magasins": len(R["magasins"])}


# ---------- Brief Apple Magasin : ventes Apple de chaque conseiller de Guérande, lues dans Focus
APPLE_KPI = {"Focus-Accessoires Mobiles-Montre-Apple": "w", "Focus-Accessoires Mobiles-True wireless-Apple": "a",
             "Focus-Téléphones Mobiles-Téléphones Neufs-Apple": "i"}
INA_CAPS = ["SP9", "HierarchyDataAndExcludingFilters", "HierarchyPath", "HierarchyPathUniqueName", "HierarchyNavigationDeltaMode", "CustomDimension2",
            "CustomDimension2MemberMetadata", "NamedCustomDimensionMember", "AttributeHierarchy", "AttributeHierarchyUniqueFields",
            "AttributeHierarchyHierarchyFields", "SupportsSetOperand", "SupportsComplexFilters", "SupportsExtendedSort", "SupportsEncodedResultSet",
            "SupportsEncodedResultSet2", "ReadMode", "MasterReadModeByDimensionGrouping", "UniqueAttributeNames", "Obtainability", "MetadataDataCategory",
            "MetadataIsDisplayAttribute", "MetadataHierarchyUniqueName", "SupportsHierarchySelectionAsFlatSelection", "FlatKeyOnHierarchicalDisplay",
            "ExtHierarchy", "HierarchyKeyTextName", "Totals", "CustomDimensionFilterCapabilities", "FilterCapabilityExtended"]


def apple_vendeurs(debut, fin, mag="G587"):
    """Ventes par conseiller seulement (voir apple_ventes)."""
    return apple_ventes(debut, fin, mag)[0]


def _ina(body):
    t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=300)
    st, _, txt = t.partition(" ")
    if st != "200" or not txt.lstrip().startswith("{"):
        raise RuntimeError("Focus n'a pas répondu (session à reconnecter ?)")
    return json.loads(txt)


def apple_ventes(debut, fin, mag="G587"):
    """Renvoie (conseillers, marques) : marques = téléphones neufs vendus par marque dans le magasin. Conseillers : Apple Watch (w), AirPods (a), iPhone neufs (i) et CA montres + AirPods (ca) de chaque conseiller d'un magasin entre deux dates."""
    return apple_vendeurs_lire(_ina(_apple_corps(debut, fin, mag)))


def _apple_corps(debut, fin, noeud):
    """Requête Focus : ventes Apple par conseiller sous un magasin (G587) ou une région (SEL)."""
    eq = lambda champ, vals: {"SetOperand": {"Elements": [{"Comparison": "=", "Low": v} for v in vals], "FieldName": champ}}
    dim = lambda n, axe, attrs: {"Name": n, "Axis": axe, "ReadMode": "Booked", "Attributes": [{"Name": a, "Obtainability": "Always"} for a in attrs]}
    mes = dim("CustomDimension1", "Columns", ["[Measures].[Measures]"])
    mes["Members"] = [{"MemberName": "SignedData", "Visibility": "Visible"}]
    src = "C74bngliq4gc4nj9le5f93t2qa"
    return {"Analytics": {"Capabilities": INA_CAPS, "Language": "FR",
        "DataSource": {"ObjectName": "/t.3.%s/%s_qs" % (src, src), "SchemaName": "TENANT_3", "Type": "Planning"},
        "Definition": {
            "Dimensions": [mes, dim("Account.ID", "Columns", ["Account.ID"]), dim("SousKPI_LBH", "Rows", ["SousKPI_LBH.ID"]),
                           dim("HIER", "Rows", ["HIER.ID", "HIER.Description"])],
            "DynamicFilter": {"Selection": {"Operator": {"Code": "And", "SubSelections": [
                eq("Account.ID", ["VolReel", "CAReel"]),
                {"Operator": {"Code": "Or", "SubSelections": [eq("SousKPI_LBH.ID", list(APPLE_KPI)), eq("SousKPI_LBH.Famille", ["Téléphones Neufs"])]}}, eq("Version.ID", ["public.Actual"]),
                {"SetOperand": {"Elements": [{"Comparison": "BETWEEN", "Low": debut, "High": fin}], "FieldName": "Date.DATE"}},
                {"SetOperand": {"ConvertToFlatSelection": True, "FieldName": "[HIER].key", "Hierarchy": {"Name": "HIER_OS"},
                                "Elements": [{"Comparison": "=", "Hierarchy": {"Name": "HIER_OS"}, "Low": "[HIER].[HIER_OS].&[%s]" % noeud}]}}]}}},
            "ResultSetFeatureRequest": {"ResultEncoding": "None", "ResultFormat": "Version2",
                                        "SubSetDescription": {"ColumnFrom": 0, "ColumnTo": 100, "RowFrom": 0, "RowTo": 5000}}}}}



def _ina_lignes(rep):
    """Réponse Focus → [({attribut: valeur} de la ligne, {compte: valeur})]."""
    if not rep.get("Grids"):
        raise RuntimeError("Focus : " + "; ".join(str(m.get("Text")) for m in rep.get("Messages") or [])[:200])
    g = rep["Grids"][0]
    ax = {a.get("Name"): a for a in g.get("Axes") or []}

    def tuples(a):
        cols = []
        for d, t in zip(a.get("Dimensions") or [], a.get("Tuples") or []):
            at = {x["Name"]: x.get("Values") or [] for x in d.get("Attributes") or []}
            cols.append([{k: (v[i] if 0 <= i < len(v) else "") for k, v in at.items()} for i in t["MemberIndexes"]["Values"]])
        return [dict(kv for c in r for kv in c.items()) for r in zip(*cols)]
    rows, cols = tuples(ax.get("ROWS") or {}), tuples(ax.get("COLUMNS") or {})
    vals = ((g.get("Cells") or {}).get("Values") or {}).get("Values") or []
    out = []
    for r, row in enumerate(rows):
        v = {}
        for c, col in enumerate(cols):
            n = r * len(cols) + c
            if n < len(vals) and vals[n] is not None:
                v[col.get("Account.ID")] = float(vals[n])
        out.append((row, v))
    return out


NEUFS = "Focus-Téléphones Mobiles-Téléphones Neufs-"


def apple_vendeurs_lire(rep):
    out, marques = {}, {}
    for row, v in _ina_lignes(rep):
        kpi, nom = row.get("SousKPI_LBH.ID") or "", (row.get("HIER.Description") or "").strip()
        if not nom or str(row.get("HIER.ID") or "").endswith("#"):   # « Objectif et N-1 »
            continue
        vol = int(round(v.get("VolReel") or 0))
        if kpi.startswith(NEUFS):
            marques[kpi[len(NEUFS):]] = marques.get(kpi[len(NEUFS):], 0) + vol
        k = APPLE_KPI.get(kpi)
        if k:
            o = out.setdefault(nom, {"w": 0, "a": 0, "i": 0, "ca": 0})
            o[k] += vol
            if k in ("w", "a"):
                o["ca"] = round(o["ca"] + (v.get("CAReel") or 0), 2)
    return {n: o for n, o in out.items() if any(o.values())}, {m: v for m, v in marques.items() if v}


# ---------- Région de Sébastien Le Bris : magasins (lus dans Focus) et ventes Apple de tous les conseillers
REGION_NOEUD = "SEL"


def region_magasins():
    """Magasins rangés sous la région SEL dans Focus : {code: nom}. C'est la liste de référence, toujours à jour."""
    src = "C74bngliq4gc4nj9le5f93t2qa"
    body = {"Analytics": {"Capabilities": [c for c in INA_CAPS if c not in ("SupportsExtendedSort", "Totals")], "Language": "FR",
        "DataSource": {"ObjectName": "/t.3.%s/%s_qs" % (src, src), "SchemaName": "TENANT_3", "Type": "Planning"},
        "Definition": {
            "Dimensions": [{"Name": "HIER", "Axis": "Rows", "ReadMode": "Master", "Hierarchy": {"Name": "HIER_OS", "InitialDrillLevel": 1},
                            "Attributes": [{"Name": a, "Obtainability": "Always"} for a in ("[HIER].key", "[HIER].description")]}],
            "DynamicFilter": {"Selection": {"SetOperand": {"FieldName": "[HIER].key", "Hierarchy": {"Name": "HIER_OS"},
                                                           "Elements": [{"Comparison": "=", "Low": "[HIER].[HIER_OS].&[%s]" % REGION_NOEUD}]}}},
            "ResultSetFeatureRequest": {"ResultEncoding": "None", "ResultFormat": "Version2",
                                        "SubSetDescription": {"ColumnFrom": 0, "ColumnTo": 10, "RowFrom": 0, "RowTo": 500}}}}}
    return region_magasins_lire(_ina(body))


def region_magasins_lire(rep):
    out = {}
    for row, _ in _ina_lignes(rep):
        m = re.search(r"&\[([A-Z]\d{3})\]$", row.get("[HIER].key") or "")
        if m:
            out[m.group(1)] = re.sub(r"^[A-Z]\d{3}\s+", "", (row.get("[HIER].description") or "").strip())
    if len(out) < 3:
        raise RuntimeError("Focus : liste des magasins de la région illisible")
    return out


def region_vendeurs_lire(rep):
    """Ventes Apple de chaque conseiller de la région ; un conseiller passé par plusieurs magasins est compté une seule fois (même matricule)."""
    V = {}
    for row, v in _ina_lignes(rep):
        kpi, hid = row.get("SousKPI_LBH.ID") or "", str(row.get("HIER.ID") or "")
        m = re.fullmatch(r"([A-Z]\d{3})-(\d+)", hid)
        k = APPLE_KPI.get(kpi)
        if not m or not k:
            continue
        vol = int(round(v.get("VolReel") or 0))
        o = V.setdefault(m.group(2), {"nom": (row.get("HIER.Description") or "").strip(), "w": 0, "a": 0, "i": 0, "par": {}})
        o[k] += vol
        q = o["par"].setdefault(m.group(1), {"w": 0, "a": 0, "i": 0})
        q[k] += vol
    out = []
    for o in V.values():
        o["par"] = {c: q for c, q in o["par"].items() if any(q.values())}
        if o["par"]:
            o["mag"] = max(o["par"], key=lambda c: (sum(o["par"][c].values()), c))
            out.append(o)
    return out


def region_appliquer(R, codes):
    """Ne garde dans le tableau de Fabien que les magasins encore dans la région ; les totaux sont recalculés si des magasins sont sortis."""
    code = lambda m: (re.match(r"[A-Z]\d{3}", m.get("nom") or "") or [""])[0]
    brut = R.get("magasins_fichier") or R.get("magasins") or []
    sel = R.get("sel_fichier") or R.get("sel")
    garde = [m for m in brut if not code(m) or code(m) in codes] if codes else brut
    if len(garde) < 3:
        garde = brut
    R.update(magasins_fichier=brut, sel_fichier=sel, magasins=garde, sel=sel, recalcule=False,
             sortis=[re.sub(r"^[A-Z]\d{3}\s+", "", m["nom"]) for m in brut if m not in garde])
    if R["sortis"]:
        som = lambda k: sum(m.get(k) or 0 for m in garde)
        ap = som("apple")
        R.update(recalcule=True, sel={"apple": ap, "tw": som("tw"), "montres": som("montres"), "ca": som("ca"),
                                      "tx": round((som("tw") + som("montres")) / ap, 4) if ap else None, "fsm": None, "pdm": None})
    return R


def region_tableau_corps(debut, fin):
    """Requête Focus : les colonnes du tableau de Fabien (terminaux, FSM, PDM, iPhone, AirPods, montres, CA accessoires) pour toute la France."""
    eq = lambda champ, vals: {"SetOperand": {"Elements": [{"Comparison": "=", "Low": v} for v in vals], "FieldName": champ}}
    body = _apple_corps(debut, fin, "OS")
    D = body["Analytics"]["Definition"]
    D["Dimensions"][3] = {"Name": "HIER", "Axis": "Rows", "ReadMode": "Booked", "Hierarchy": {"Name": "HIER_OS", "InitialDrillLevel": 3},
                          "Attributes": [{"Name": a, "Obtainability": "Always"} for a in ("[HIER].key", "[HIER].description")]}
    D["DynamicFilter"] = {"Selection": {"Operator": {"Code": "And", "SubSelections": [
        eq("Account.ID", ["VolReel", "CAReel"]),
        {"Operator": {"Code": "Or", "SubSelections": [
            eq("SousKPI_LBH.ID", ["Focus-Accessoires Mobiles-Montre-Apple", "Focus-Accessoires Mobiles-True wireless-Apple", "Focus-2025 PXF-2025 PXF-2025 PXF"]),
            eq("SousKPI_LBH.Famille", ["Téléphones Neufs", "Terminaux hors Prepaid hors Pro"]), eq("SousKPI_LBH.KPI", ["Accessoires Mobiles"])]}},
        eq("Version.ID", ["public.Actual"]),
        {"SetOperand": {"Elements": [{"Comparison": "BETWEEN", "Low": debut, "High": fin}], "FieldName": "Date.DATE"}}]}}}
    D["ResultSetFeatureRequest"]["SubSetDescription"]["RowTo"] = 60000
    return body


def region_tableau_lire(rep):
    """{code: {nom, apple, tw, montres, tx, fsm, pdm, ca, terminaux}} pour les magasins, régions, territoires et la France (OS)."""
    N = {}
    for row, v in _ina_lignes(rep):
        m = re.search(r"&\[(.+)\]$", row.get("[HIER].key") or "")
        k = row.get("SousKPI_LBH.ID") or ""
        if not m:
            continue
        o = N.setdefault(m.group(1), {"nom": (row.get("[HIER].description") or "").strip(), "apple": 0, "tw": 0, "montres": 0, "ca": 0, "terminaux": 0, "neufs": 0, "pxf": 0})
        vol = v.get("VolReel") or 0
        if k == "Focus-Accessoires Mobiles-Montre-Apple":
            o["montres"] += vol
        elif k == "Focus-Accessoires Mobiles-True wireless-Apple":
            o["tw"] += vol
        elif k.startswith(NEUFS):
            o["neufs"] += vol
            if k == NEUFS + "Apple":
                o["apple"] += vol
        elif "PXF" in k:
            o["pxf"] += vol
        elif "-Terminaux hors Prepaid hors Pro-" in k:
            o["terminaux"] += vol
        if k.startswith("Focus-Accessoires Mobiles-"):
            o["ca"] += v.get("CAReel") or 0
    div = lambda a, b: round(a / b, 4) if b else None
    for o in N.values():
        o.update(tx=div(o["tw"] + o["montres"], o["apple"]), fsm=div(o["pxf"], o["terminaux"]), pdm=div(o["apple"], o["neufs"]), ca=round(o["ca"], 2))
        del o["pxf"], o["neufs"]
    return N


def place_magasin(N, mags, code="G587"):
    """Place du magasin dans sa région et en France : au taux (tx) et en nombre d'AOC (aoc) → [place, nombre de magasins]. Ex æquo : même place.
    En France, le taux ne compare que les magasins ayant vendu au moins 20 iPhone (sinon 1 vente fausse tout)."""
    moi = N.get(code)
    if not moi or not moi["apple"]:
        return {}
    F = {c: o for c, o in N.items() if re.fullmatch(r"[A-Z]\d{3}", c) and o["apple"] > 0}
    reg, mini = [o for c, o in F.items() if c in mags], min(20, moi["apple"])
    fr = list(F.values())
    aoc, tx = lambda o: o["tw"] + o["montres"], lambda o: o["tx"] or 0
    pl = lambda L, f: [1 + sum(1 for o in L if f(o) > f(moi)), len(L)]
    return {"tx": {"reg": pl(reg, tx), "fr": pl([o for o in fr if o["apple"] >= mini], tx)}, "aoc": {"reg": pl(reg, aoc), "fr": pl(fr, aoc)}}


def region_tableau(debut, fin, mags):
    """Le tableau de Fabien refait depuis Focus, avec l'évolution sur 7 jours (même mois seulement)."""
    N = region_tableau_lire(_ina(region_tableau_corps(debut, fin)))
    if REGION_NOEUD not in N or "OS" not in N:
        raise RuntimeError("Focus : tableau de la région incomplet")
    L = [dict(N[c], nom=c + " " + n) for c, n in mags.items() if c in N and N[c]["terminaux"]]
    if len(L) < 3:
        raise RuntimeError("Focus : tableau de la région incomplet")
    L.sort(key=lambda m: -(m["tx"] or 0))
    regions = {c: o for c, o in N.items() if re.fullmatch(r"[A-Z]{3}", c) and c not in ("GNE", "GSE", "GSO", "IDF") and o["tx"] is not None and o["apple"] >= 50}
    # place de la région parmi toutes les régions, pour chaque indicateur (à égalité : même place)
    ind = {"tx": lambda o: o["tx"], "montres": lambda o: o["montres"] / o["apple"], "tw": lambda o: o["tw"] / o["apple"], "pdm": lambda o: o["pdm"] or 0, "fsm": lambda o: o["fsm"] or 0}
    rangs = {k: 1 + sum(1 for o in regions.values() if f(o) > f(regions[REGION_NOEUD])) for k, f in ind.items()} if REGION_NOEUD in regions else {}
    avant = []
    j7 = (min(dt.date.fromisoformat(fin), dt.date.today()) - dt.timedelta(days=7)).isoformat()
    if j7 >= debut:
        try:
            P = region_tableau_lire(_ina(region_tableau_corps(debut, j7)))
            avant = [dict(P[c], nom=c + " " + n) for c, n in mags.items() if c in P]
        except Exception as e:
            log("Brief région, il y a 7 jours :", e)
    return {"magasins": L, "sel": N[REGION_NOEUD], "national": N["OS"], "grand_ouest": N.get("GO"), "lib_fsm": "FSM", "nb_regions": len(regions),
            "rang": rangs.get("tx"), "rangs": rangs, "place": place_magasin(N, mags), "precedent": avant, "depuis": j7 if avant else "",
            "source": "focus", "fichier": "Focus", "debut": debut, "fin": fin, "maj": now_s(), "essai": now_s(), "error": ""}


def region_codes(d):
    return set((d.get("region_sel") or {}).get("magasins") or {})


def refresh_region(debut, fin, auto=False):
    """Liste des magasins de la région + ventes Apple de tous leurs conseillers (deux lectures de Focus, aucun crédit Claude)."""
    try:
        mags = region_magasins()
        V = region_vendeurs_lire(_ina(_apple_corps(debut, fin, REGION_NOEUD)))
        T = region_tableau(debut, fin, mags)
    except Exception as e:
        log("Brief région, conseillers :", e)
        with LOCK:
            d = load()
            d.setdefault("region_vendeurs", {}).update(error=str(e)[:300], essai=now_s())
            save(d)
        return
    msg = ""
    with LOCK:
        d = load()
        G = d.setdefault("region_sel", {})
        av = G.get("magasins") or {}
        plus, moins = [mags[c] for c in mags if c not in av], [av[c] for c in av if c not in mags]
        if av and (plus or moins):
            msg = " · ".join(x for x in ("Nouveau : " + ", ".join(plus) if plus else "", "Sorti : " + ", ".join(moins) if moins else "") if x)
            G["changements"] = [{"date": now_s(), "entres": plus, "sortis": moins}] + (G.get("changements") or [])[:9]
        G.update(magasins=mags, maj=now_s())
        d["region_vendeurs"] = {"debut": debut, "fin": fin, "maj": now_s(), "essai": now_s(), "auto": auto, "error": "", "vendeurs": V}
        if T.get("magasins"):
            d["apple_region"] = T
            b = (d["briefs"] or [{}])[0]
            if b and not b.get("envoye"):
                b["magasins"] = d["apple_region"]["magasins"]
        save(d)
    log("Brief région : %d magasins, %d conseillers lus" % (len(mags), len(V)))
    if msg:
        notify("Région de Sébastien : la liste des magasins a changé", msg)


def set_point_vu(cree, i, vu):
    """Point clé du brief région coché « vu »."""
    with LOCK:
        d = load()
        b = (d["briefs"] or [{}])[0]
        if b and b.get("cree") == cree and 0 <= i < len(b.get("points_cles") or []):
            L = set(b.get("points_vus") or [])
            (L.add if vu else L.discard)(i)
            b["points_vus"] = sorted(L)
            save(d)
            return {"ok": True}
    return {"ok": False, "error": "Brief remplacé entre-temps"}


def vendeurs_france_corps(debut, fin):
    """Requête Focus : Apple Watch, AirPods et iPhone de chaque vendeur de France."""
    body = _apple_corps(debut, fin, "OS")
    D = body["Analytics"]["Definition"]
    S = D["DynamicFilter"]["Selection"]["Operator"]["SubSelections"]
    eq = lambda champ, vals: {"SetOperand": {"Elements": [{"Comparison": "=", "Low": v} for v in vals], "FieldName": champ}}
    S[0], S[1] = eq("Account.ID", ["VolReel"]), eq("SousKPI_LBH.ID", list(APPLE_KPI))
    D["ResultSetFeatureRequest"]["SubSetDescription"]["RowTo"] = 60000
    return body


def vendeurs_annee(F, mags):
    """Vendeurs de la région (ventes faites dans la région) avec leur place en France au nombre d'AOC. Seuls ceux de la région sont gardés."""
    aoc = lambda o: o["w"] + o["a"]
    T = sorted((aoc(v) for v in F), reverse=True)
    rang = {}
    for i, n in enumerate(T):
        rang.setdefault(n, i + 1)
    out = []
    for v in F:
        par = {c: q for c, q in v["par"].items() if c in mags}
        if par:
            som = {k: sum(q[k] for q in par.values()) for k in ("w", "a", "i")}
            out.append(dict(som, nom=v["nom"], par=par, mag=max(par, key=lambda c: (sum(par[c].values()), c)), fr=rang[aoc(v)]))
    return out


def refresh_annees(fin):
    """Résultats Apple depuis le 1er janvier (magasin et magasins de la région). En janvier, l'année précédente est encore relevée ; ensuite elle reste gardée."""
    t = dt.date.today()
    for an in sorted({t.year, dt.date.fromisoformat(fin).year} | ({t.year - 1} if t.month == 1 else set())):
        try:
            deb, f = "%d-01-01" % an, min(t, dt.date(an, 12, 31)).isoformat()
            with LOCK:
                mags = (load().get("region_sel") or {}).get("magasins") or {}
            mags = mags or region_magasins()
            L, _ = apple_ventes(deb, f)
            if not L:   # tout début d'année
                continue
            N = region_tableau_lire(_ina(region_tableau_corps(deb, f)))
            R = [dict(N[c], nom=c + " " + n) for c, n in mags.items() if c in N and N[c]["apple"]]
            if REGION_NOEUD not in N or len(R) < 3:
                raise RuntimeError("Focus : tableau de l'année incomplet")
            A = {"debut": deb, "fin": f, "maj": now_s(), "mag": L, "magasins": sorted(R, key=lambda m: -(m["tx"] or 0)), "sel": N[REGION_NOEUD], "national": N.get("OS"), "place": place_magasin(N, mags)}
            try:
                F = region_vendeurs_lire(_ina(vendeurs_france_corps(deb, f)))
                if len(F) < 500 and an < t.year:
                    raise RuntimeError("liste des vendeurs de France incomplète")
                A.update(vendeurs=vendeurs_annee(F, mags), nb_fr=len(F))
            except Exception as e:
                log("Vendeurs de France %d :" % an, e)
            with LOCK:
                d = load()
                V = (d.get("apple_annees") or {}).get(str(an)) or {}
                if "vendeurs" not in A and V.get("vendeurs"):   # en cas de panne, le dernier classement reste affiché
                    A.update(vendeurs=V["vendeurs"], nb_fr=V.get("nb_fr"))
                d.setdefault("apple_annees", {})[str(an)] = A
                save(d)
            log("Résultats Apple %d : %d conseillers, %d magasins" % (an, len(L), len(R)))
        except Exception as e:
            log("Résultats Apple %d :" % an, e)


def refresh_apple_mag(auto=False):
    t = dt.date.today()
    try:
        o = _options()
        if (o.get("focus_identifiant") or "").strip():
            owa._WEB["ident"] = (o["focus_identifiant"].strip(), o.get("focus_mot_de_passe") or "")
        deb = t.replace(day=1)
        fin = t
        mois, marques = apple_ventes(deb.isoformat(), fin.isoformat())
        if not mois:   # tout début de mois, rien de compté : bilan du mois terminé
            fin = deb - dt.timedelta(days=1)
            deb = fin.replace(day=1)
            mois, marques = apple_ventes(deb.isoformat(), fin.isoformat())
        maj = {"mois": mois, "marques": marques, "debut": deb.isoformat(), "fin": fin.isoformat(),
               "maj": now_s(), "auto": auto, "error": ""}
        log("Brief magasin : ventes Apple de %d conseillers lues" % len(mois))
    except Exception as e:
        log("Brief magasin :", e)
        maj = {"error": str(e)[:300]}
    with LOCK:
        d = load()
        d.setdefault("apple_mag", {}).update(maj, essai=now_s())
        save(d)
    try:
        A = load().get("apple_mag") or {}
        refresh_region(A.get("debut") or t.replace(day=1).isoformat(), A.get("fin") or t.isoformat(), auto)
        refresh_annees(A.get("fin") or t.isoformat())
    finally:
        with LOCK:
            d = load()
            d["apple_mag"]["en_cours"] = False
            save(d)
    return d["apple_mag"]


# ---------- Commandes fibre (« Commande parfaite » de Focus) : PTO, questionnaire PREDY, annulations, adresses. Lu seulement à la demande.
CMD_SRC = "Cpmkbd048vgf9hn2n1u3m4ct4t"
CMD_KPI = {"NbCmdeFibre": "fib", "NbCmdeEligiblePredy": "eli", "NbCmdeFormPrepRdvComplet": "com", "NbCmdePTO": "pto", "NbCmdePTONonIdentifiee": "non",
           "NbCmdeFibreAnnulAvantRdv": "ann", "NbCmdeFibrePbAdr": "adr", "NbCommandePTOPredy": "pp"}
CMD_DETAIL = {"NbCmdeEligiblePredyDetail": "eli", "NbCmdeFormPrepRdvCompletDetail": "com", "NbCmdePTONonIdentifieeDetail": "non",
              "NbCommandePTOPredyDetail": "pp", "NbCmdeFibrePbAdrDetail": "adr", "NbCmdeFibreAnnulAvantRdvDetail": "ann"}


def cmd_corps(lignes, filtres, mag="G587"):
    """Requête Focus sur les commandes fibre du magasin. lignes : [(dimension, [attributs])]."""
    dim = lambda n, axe, attrs: {"Name": n, "Axis": axe, "ReadMode": "Booked", "Attributes": [{"Name": a, "Obtainability": "Always"} for a in attrs]}
    mes = dim("CustomDimension1", "Columns", ["[Measures].[Measures]"])
    mes["Members"] = [{"MemberName": "SignedData", "Visibility": "Visible"}]
    noeud = {"SetOperand": {"ConvertToFlatSelection": True, "FieldName": "[HIER].key", "Hierarchy": {"Name": "HIER_OS"},
                            "Elements": [{"Comparison": "=", "Hierarchy": {"Name": "HIER_OS"}, "Low": "[HIER].[HIER_OS].&[%s]" % mag}]}}
    version = {"SetOperand": {"Elements": [{"Comparison": "=", "Low": "public.Actual"}], "FieldName": "Version.ID"}}
    return {"Analytics": {"Capabilities": INA_CAPS, "Language": "FR",
        "DataSource": {"ObjectName": "/t.3.%s/%s_qs" % (CMD_SRC, CMD_SRC), "SchemaName": "TENANT_3", "Type": "Planning"},
        "Definition": {
            "Dimensions": [mes, dim("Account.ID", "Columns", ["Account.ID"])] + [dim(n, "Rows", a) for n, a in lignes],
            "DynamicFilter": {"Selection": {"Operator": {"Code": "And", "SubSelections": [version, noeud] + filtres}}},
            "ResultSetFeatureRequest": {"ResultEncoding": "None", "ResultFormat": "Version2",
                                        "SubSetDescription": {"ColumnFrom": 0, "ColumnTo": 50, "RowFrom": 0, "RowTo": 20000}}}}}


def _cmd_cumul(o, row, v):
    """Ajoute une ligne « indicateur du mois » (grand public + pro)."""
    p = (row.get("SousKPI_LBH.ID") or "").split("-")
    k = CMD_KPI.get(p[1]) if len(p) == 3 else None
    n = int(round(v.get("VolReel") or 0))
    if k and n:
        m = o.setdefault(row.get("Date.CALMONTH") or "", {})
        m[k] = m.get(k, 0) + n


def cmd_fusion(ancien, lignes, jour):
    """Commandes du détail Focus (30 derniers jours glissants) ajoutées à celles déjà connues : le suivi reste même quand Focus ne les montre plus."""
    L = {n: dict(c, focus=False) for n, c in (ancien or {}).items()}
    for row, v in lignes:
        num = str(row.get("NumeroDeLaCommande.ID") or "").strip()
        if not num or num == "#":
            continue
        c = {k: 1 if (v.get(a) or 0) > 0 else 0 for a, k in CMD_DETAIL.items()}
        old = L.get(num) or {}
        c.update(d=str(row.get("Date.DATE") or "")[:10], c=(row.get("HIER.Description") or "").strip(), focus=True)
        if old.get("relance"):
            c["relance"] = old["relance"]
        if c["com"]:   # date à laquelle on a vu le questionnaire passer à « complété »
            if old.get("com_le"):
                c["com_le"] = old["com_le"]
            elif old and not old.get("com"):
                c["com_le"] = jour
        L[num] = c
    limite = (dt.date.fromisoformat(jour) - dt.timedelta(days=120)).isoformat()
    return {n: c for n, c in L.items() if (c.get("d") or "") >= limite}


def refresh_commandes():
    t = dt.date.today()
    maj = {}
    try:
        o = _options()
        if (o.get("focus_identifiant") or "").strip():
            owa._WEB["ident"] = (o["focus_identifiant"].strip(), o.get("focus_mot_de_passe") or "")
        eq = lambda champ, vals: {"SetOperand": {"Elements": [{"Comparison": "=", "Low": v} for v in vals], "FieldName": champ}}
        entre = lambda champ, a, b: {"SetOperand": {"Elements": [{"Comparison": "BETWEEN", "Low": a, "High": b}], "FieldName": champ}}
        vol, kpi, mois = eq("Account.ID", ["VolReel"]), ("SousKPI_LBH", ["SousKPI_LBH.ID"]), ("Date.CALMONTH", ["Date.CALMONTH"])
        M, C = {}, {}
        for row, v in _ina_lignes(_ina(cmd_corps([mois, kpi], [vol, entre("Date.CALMONTH", "%d01" % (t.year - 1), t.strftime("%Y%m"))]))):
            _cmd_cumul(M, row, v)
        if not M:
            raise RuntimeError("Focus : aucune commande fibre trouvée")
        prec = t.replace(day=1) - dt.timedelta(days=1)
        for row, v in _ina_lignes(_ina(cmd_corps([("HIER", ["HIER.ID", "HIER.Description"]), mois, kpi],
                                                 [vol, entre("Date.CALMONTH", min("%d01" % t.year, prec.strftime("%Y%m")), t.strftime("%Y%m"))]))):
            nom = (row.get("HIER.Description") or "").strip()
            if nom and re.fullmatch(r"[A-Z]\d{3}-\d+", str(row.get("HIER.ID") or "")):
                _cmd_cumul(C.setdefault(nom, {}), row, v)
        D = _ina_lignes(_ina(cmd_corps([("NumeroDeLaCommande", ["NumeroDeLaCommande.ID"]), ("Date.DATE", ["Date.DATE"]), ("HIER", ["HIER.Description"])],
                                       [eq("SousKPI_LBH.ID", ["#"]), entre("Date.DATE", (t - dt.timedelta(days=62)).isoformat(), t.isoformat())])))
        if not any(str(r.get("NumeroDeLaCommande.ID") or "#") != "#" for r, _ in D):
            raise RuntimeError("Focus : liste des commandes vide")
        au = ""
        try:   # date de remontée des données affichée par Focus
            R = cmd_corps([("DateRemonteeDonnees.DATE", ["DateRemonteeDonnees.DATE"])], [])
            R["Analytics"]["Definition"]["DynamicFilter"] = {"Selection": {"SetOperand": {"Elements": [{"Comparison": ">", "Low": "2020-01-01"}], "FieldName": "DateRemonteeDonnees.DATE"}}}
            au = max((str(r.get("DateRemonteeDonnees.DATE") or "")[:10] for r, _ in _ina_lignes(_ina(R))), default="")
        except Exception as e:
            log("Commandes (date des données) :", e)
        maj = {"mois": M, "conseillers": {n: c for n, c in C.items() if c}, "au": au, "maj": now_s(), "error": ""}
        log("Commandes fibre : %d commandes lues" % len(D))
    except Exception as e:
        log("Commandes fibre :", e)
        D, maj = None, {"error": str(e)[:300]}
    with LOCK:
        d = load()
        X = d.setdefault("commandes", {})
        if D is not None:
            X["liste"] = cmd_fusion(X.get("liste"), D, t.isoformat())
        X.update(maj, essai=now_s(), en_cours=False)
        save(d)
    return X


# ---------- Relances PREDY : chaque mardi à 8 h 30, un message privé Teams à chaque conseiller avec ses commandes (demandé par Thomas le 30/12/2026)
MOI = "TESSON THOMAS"


def relance_email(nom):
    """« GEFFROY NICOLAS » → nicolas.geffroy@orange-store.com (le titre de la conversation est vérifié avant d'écrire)."""
    p = [_sans_accent(x).lower() for x in str(nom).split()]
    return "%s.%s@orange-store.com" % (p[-1], "-".join(p[:-1])) if len(p) > 1 else ""


def relance_point(jour):
    """« Point du mardi 05/01 » : début du message, et preuve qu'il est bien arrivé dans la conversation."""
    d = dt.date.fromisoformat(jour)
    return "Point du %s %02d/%02d" % (("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")[d.weekday()], d.day, d.month)


def relance_messages(X, jour):
    """{conseiller: (message, nombre)} : commandes sans questionnaire PREDY complété. Un client coché « relancé » il y a moins de 7 jours n'est pas redemandé."""
    recent = (dt.date.fromisoformat(jour) - dt.timedelta(days=7)).isoformat()
    G = {}
    for num, c in (X.get("liste") or {}).items():
        if c.get("focus") and c.get("eli") and not c.get("com") and not c.get("ann") and c.get("c") and (c.get("relance") or "") <= recent:
            G.setdefault(c["c"], []).append((c["d"], num, c))
    j = lambda d: d[8:10] + "/" + d[5:7]
    out = {}
    for nom, L in G.items():
        L.sort(key=lambda x: x[:2])
        n, prenom = len(L), nom.split()[-1].capitalize()
        T = ["Bonjour %s 👋" % prenom, "",
             "%s : %s." % (relance_point(jour), "%d de tes commandes fibre n'ont pas encore leur questionnaire PREDY complété" % n if n > 1
                                           else "une de tes commandes fibre n'a pas encore son questionnaire PREDY complété"), ""]
        T += ["• %s du %s%s" % (num, j(d), " (sans PTO)" if c.get("non") and not c.get("pp") else "") for d, num, c in L[:35]]
        if n > 35:
            T.append("… et %d autres" % (n - 35))
        T += ["", "Si le rendez-vous du technicien n'est pas encore passé, peux-tu relancer %s ? Ça aide à bien préparer l'installation. Merci !" % ("ces clients" if n > 1 else "ce client"),
              "", "(Message automatique envoyé chaque mardi, données Focus%s)" % (" au " + j(X["au"]) if X.get("au") else "")]
        out[nom] = ("\n".join(T), n)
    return out


def relance_test_envoi(nom, encore=False):
    """Envoi réel, tout de suite, à une seule personne (à la demande de Thomas). Un seul essai, une seule fois par jour et par personne."""
    jour = dt.date.today().isoformat()
    with LOCK:
        d = load()
        T = d.setdefault("relances", {}).setdefault("tests", {})
        if T.get(nom, {}).get("jour") == jour and not (encore and T[nom].get("etat") not in ("envoyé", "en cours")):
            return T[nom]
        M = relance_messages(d.get("commandes") or {}, jour)
        if nom not in M or nom == MOI:
            return {"etat": "rien à envoyer"}
        T[nom] = {"jour": jour, "n": M[nom][1], "texte": M[nom][0], "etat": "en cours"}
        save(d)

    def go():
        try:
            BROWSER.call(owa.teams_send, relance_email(nom), M[nom][0], True, nom, relance_point(jour), timeout=300)
            etat = "envoyé"
        except Exception as e:
            etat = "à vérifier : " + str(e)[:200]
        with LOCK:
            d = load()
            d["relances"]["tests"][nom].update(etat=etat, heure=now_s())
            save(d)
        log("Relance PREDY, envoi à la demande", nom, ":", etat)
    threading.Thread(target=go, daemon=True).start()
    return {"etat": "en cours"}


def _relance_note(jour, **kv):
    with LOCK:
        d = load()
        R = d.setdefault("relances", {})
        if R.get("jour") != jour:
            R.update(jour=jour, envois={}, erreur="", fini="")
        for k, v in kv.items():
            if k == "envoi":
                R["envois"][v[0]] = v[1]
            else:
                R[k] = v
        save(d)
        return R


def relances_envoyer(jour):
    """Envoie les messages du jour. Chaque personne est notée AVANT l'envoi : en cas de doute ou de redémarrage, jamais de doublon."""
    with LOCK:
        d = load()
    M = relance_messages(d.get("commandes") or {}, jour)
    deja = (d.get("relances") or {}).get("envois") or {} if (d.get("relances") or {}).get("jour") == jour else {}
    for nom in sorted(M):
        if nom == MOI or nom in deja:
            continue
        with LOCK:
            if not (load().get("relances") or {}).get("actif", True):   # mis en pause pendant l'envoi
                break
        msg, n = M[nom]
        _relance_note(jour, envoi=(nom, {"n": n, "etat": "à vérifier", "heure": now_s()}))
        etat, err = "envoyé", ""
        for essai in (1, 2):
            try:
                BROWSER.call(owa.teams_send, relance_email(nom), msg, True, nom, relance_point(jour), timeout=300)
                err = ""
                break
            except Exception as e:
                err = str(e)[:200]
                log("Relance PREDY", nom, ":", err)
                # nouvel essai seulement si on est sûr que rien n'a été écrit
                if not re.search("introuvable|rien n'a été", err):
                    etat = "à vérifier"
                    break
                etat = "échec"
        if not err:
            etat = "envoyé"
        _relance_note(jour, envoi=(nom, {"n": n, "etat": etat, "erreur": err, "heure": now_s()}))
    E = _relance_note(jour, fini=now_s())["envois"]
    ok, ko = [n for n, e in E.items() if e["etat"] == "envoyé"], [n for n, e in E.items() if e["etat"] != "envoyé"]
    pr = lambda L: ", ".join(n.split()[-1].capitalize() for n in L)
    txt = "Envoyées à %d conseiller%s." % (len(ok), "s" if len(ok) > 1 else "")
    if ko:
        txt += " À vérifier dans Teams : %s." % pr(ko)
    if MOI in M:
        txt += " Pour toi : %d commande%s à relancer (onglet Commandes)." % (M[MOI][1], "s" if M[MOI][1] > 1 else "")
    notify("Relances PREDY du mardi", txt)


def relance_a_faire(R, t):
    """Mardi, entre 8 h 20 et 9 h 30, si l'envoi est actif et pas encore terminé aujourd'hui."""
    return t.weekday() == 1 and "08:20" <= t.strftime("%H:%M") < "09:30" and R.get("actif", True) and not (R.get("jour") == t.date().isoformat() and R.get("fini"))


def relances_loop():
    """8 h 20 : lecture de Focus (nouvel essai toutes les 5 min si besoin) ; 8 h 30 : envoi. Sans chiffres du jour, rien ne part et Thomas est prévenu."""
    BROWSER.ready.wait(120)
    suivant = 0
    while True:
        try:
            t = dt.datetime.now()
            jour = t.date().isoformat()
            with LOCK:
                d = load()
            R, X = d.get("relances") or {}, d.get("commandes") or {}
            if relance_a_faire(R, t):
                frais = not X.get("error") and (X.get("maj") or "") >= jour + " 08:00"
                if not frais and time.time() >= suivant:
                    suivant = time.time() + 300
                    refresh_commandes()
                elif frais and t.strftime("%H:%M") >= "08:30":
                    relances_envoyer(jour)
                elif not frais and t.strftime("%H:%M") >= "09:20":
                    _relance_note(jour, fini=now_s(), erreur="Focus n'a pas répondu : aucun message envoyé.")
                    notify("Relances PREDY non envoyées", "Focus n'a pas répondu ce matin : aucun message n'est parti.")
        except Exception as e:
            log("Relances PREDY :", e)
        time.sleep(20)


def relances_actif(on):
    return auto_actif("relances", on)


RELANCES_TEST = {}


def relances_test(noms):
    """Ouvre chaque conversation privée sans rien écrire, pour vérifier les adresses."""
    RELANCES_TEST.clear()
    for nom in noms:
        RELANCES_TEST[nom] = "en cours"
        try:
            RELANCES_TEST[nom] = "OK : " + str(BROWSER.call(owa.teams_send, relance_email(nom), "", False, nom, timeout=300).get("conversation"))
        except Exception as e:
            RELANCES_TEST[nom] = "ERREUR " + str(e)[:200]


def relances_page(d):
    """Ce que l'onglet Commandes affiche : état de l'envoi automatique et aperçu des messages du prochain mardi."""
    t = dt.datetime.now()
    R = d.get("relances") or {}
    j = t.date() + dt.timedelta(days=(1 - t.weekday()) % 7)
    if j == t.date() and (t.strftime("%H:%M") >= "09:30" or (R.get("jour") == j.isoformat() and R.get("fini"))):
        j += dt.timedelta(days=7)
    M = relance_messages(d.get("commandes") or {}, j.isoformat())
    return dict(R, actif=R.get("actif", True), prochain=j.isoformat(), apercu=[{"nom": n, "n": M[n][1], "texte": M[n][0]} for n in sorted(M, key=lambda n: (-M[n][1], n)) if n != MOI])


# ---------- Coefficient incentive : chaque matin à 9 h dans le groupe Teams du magasin, seulement s'il a changé (demandé par Thomas le 31/12/2026)
INC_GROUPE = "MAGASIN 🥇📶"
INC_NOMS = [("🏠", "Acquisitions Box"), ("📶", "Acquisitions Mobile"), ("📲", "MEV Mobile et Box"), ("🏢", "Pro (Box, Mobile, Multilignes)"),
            ("☂️", "Taux d’assurance"), ("📱", "Terminaux"), ("🔐", "Maison protégée")]
INC_TEST = {}


def _fr(v, n):
    """Nombre à la française, arrondi comme dans l'appli (0,5 vers le haut)."""
    return ("%.*f" % (n, int(v * 10 ** n + 0.5 + 1e-9) / 10 ** n)).replace(".", ",")


def magasin_ouvert(j, lundis=()):
    """Mardi → samedi, hors jours fériés ; un lundi seulement si le planning de l'équipe y met quelqu'un."""
    if j.weekday() == 6 or (j.weekday() == 0 and j.isoformat() not in lundis) or j.strftime("%m-%d") in ("01-01", "05-01", "05-08", "07-14", "08-15", "11-01", "11-11", "12-25"):
        return False
    y = j.year   # Ascension : 39 jours après Pâques
    a, b, c = y % 19, y // 100, y % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    l = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * l) // 451
    paq = dt.date(y, (h + l - 7 * m + 114) // 31, (h + l - 7 * m + 114) % 31 + 1)
    return j != paq + dt.timedelta(days=39)


def _lundis_ouverts(d):
    return {k for k, m in ((d.get("heures_equipe") or {}).get("jours") or {}).items() if sum((m or {}).values()) > 0 and dt.date.fromisoformat(k).weekday() == 0}


def incentive_calc(A, M, mev_a, mev_m):
    """Même calcul que la carte de l'onglet Focus, arrêté au soir. A : cumul à date ; M : mois entier (objectifs)."""
    g = lambda o, k, c="VolReel": float((o.get(k) or {}).get(c) or 0)
    pal = lambda r: 1.0 if r < 1 else 1.10 if r < 1.10 else 1.25 if r < 1.25 else 1.40
    te = g(A, "Terminaux")
    B = [(g(A, "Acq BB"), g(A, "Acq BB", "VolObj"), g(M, "Acq BB", "VolObj")),
         (g(A, "Acq Mobile"), g(A, "Acq Mobile", "VolObj"), g(M, "Acq Mobile", "VolObj")),
         (float(mev_a.get("VolReel") or 0), float(mev_a.get("VolObj") or 0), float(mev_m.get("VolObj") or 0)),
         (g(A, "Pro BB") + g(A, "Pro Mobile"), g(A, "Pro BB", "VolObj") + g(A, "Pro Mobile", "VolObj"), g(M, "Pro BB", "VolObj") + g(M, "Pro Mobile", "VolObj")),
         (g(A, "Assurances") / te if te else 0, 0.30, 0.30),
         (te, g(A, "Terminaux", "VolObj"), g(M, "Terminaux", "VolObj")),
         (g(A, "Commandes OMP"), g(A, "Commandes OMP", "VolObj"), g(M, "Commandes OMP", "VolObj"))]
    L = []
    for i, ((e, n), (r, o, om)) in enumerate(zip(INC_NOMS, B)):
        if not o:
            raise RuntimeError("Focus : objectif manquant (%s)" % n)
        L.append({"e": e, "n": n, "taux": i == 4, "r": r, "o": o, "om": om, "ro": r / o, "c": pal(r / o)})
    return int(sum(x["c"] for x in L) / len(L) * 100 + 0.5 + 1e-9) / 100, L


def incentive_lire(v):
    """Coefficient arrêté au soir du jour v (dernier jour d'ouverture), lu dans Focus."""
    o = _options()
    if (o.get("focus_identifiant") or "").strip():
        owa._WEB["ident"] = (o["focus_identifiant"].strip(), o.get("focus_mot_de_passe") or "")
    d0 = v.replace(day=1)
    fm = (v.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    J = focus_periode(v.isoformat(), v.isoformat())
    if not any((J.get(k) or {}).get("VolReel") for k in ("Terminaux", "Accessoires Mobiles", "Acq Mobile")):
        raise RuntimeError("Focus : les ventes du %s ne sont pas encore arrivées" % v.strftime("%d/%m"))
    P = [d0.isoformat(), v.isoformat()]
    coef, L = incentive_calc(focus_periode(*P), focus_periode(d0.isoformat(), fm.isoformat()), focus_noeud(INC_MEV, *P), focus_noeud(INC_MEV, d0.isoformat(), fm.isoformat()))
    return {"veille": v.isoformat(), "coef": coef, "lignes": L}


def incentive_message(X, ref, jours):
    """(texte, html, preuve). jours : jours d'ouverture restants, aujourd'hui compris (0 : le mois est terminé, résultat final)."""
    import html as _h
    v, coef, L = dt.date.fromisoformat(X["veille"]), X["coef"], X["lignes"]
    MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
    preuve = "Coefficient incentive · au %s au soir" % v.strftime("%d/%m")
    G, T = lambda x: (x, True), []
    T.append(G("🏅 " + preuve))
    if jours:
        T.append(("📅 Plus que %d jour%s d’ouverture ce mois-ci (aujourd’hui compris)" % (jours, "s" if jours > 1 else ""), False))
    else:
        T.append(("🏁 Résultat final de " + MOIS[v.month - 1], False))
    T.append(("", False))
    nouveau = not ref or ref["veille"][:7] != X["veille"][:7]
    suite = " (nouveau mois, les compteurs repartent de zéro)" if nouveau else "" if coef == ref["coef"] else " (%s avant : %s)" % ("⬆️" if coef > ref["coef"] else "⬇️", _fr(ref["coef"], 2))
    T += [G("Coefficient estimé : " + _fr(coef, 2) + suite), ("", False)]
    ro = lambda x: "%s %s : %s %%" % (x["e"], x["n"], _fr(x["ro"] * 100, 1))
    M, R = [x for x in L if x["c"] >= 1.40], [x for x in L if x["c"] < 1.40]
    if M:
        T += [G("🏆 Au palier maximum :")] + [("✅ " + ro(x), False) for x in M] + [("", False)]
    seuil = lambda x: {1.0: 1.0, 1.10: 1.10, 1.25: 1.25}[x["c"]]
    R.sort(key=lambda x: -x["ro"] / seuil(x))   # le plus proche du palier suivant d'abord
    if R:
        T.append(G("📈 Pour gagner du coefficient :" if jours else "📊 Les autres indicateurs :"))
        for x in R:
            t, s = "%s ➜ %s" % (ro(x), _fr(x["c"], 2)), seuil(x)
            if jours:
                sup = _fr({1.0: 1.10, 1.10: 1.25, 1.25: 1.40}[x["c"]], 2)
                if x["taux"]:
                    t += " · viser %s %% pour passer à %s" % (_fr(s * x["o"] * 100, 1), sup)
                else:
                    n = lambda q: -int(-(q - 1e-9) // 1)   # arrondi au-dessus
                    t += " · encore %d pour passer à %s" % (max(1, n(s * x["o"] - x["r"])), sup)
                    km = n(s * x["om"] - x["r"])
                    if km > 0:
                        t += ", soit %d par jour jusqu’à la fin du mois" % n(km / jours)
            T.append((t, False))
        T.append(("", False))
    T.append(("(Message automatique du matin, envoyé quand le coefficient change · données Focus)", False))
    corps = "".join("<p>%s</p>" % (("<strong>%s</strong>" if g else "%s") % _h.escape(t) if t else "&nbsp;") for t, g in T)
    return "\n".join(t for t, _ in T), corps, preuve


def incentive_preparer(d, jour):
    """Dernier jour d'ouverture avant « jour », et jours d'ouverture restants dans SON mois (0 si le mois est fini)."""
    lun, exc = _lundis_ouverts(d), set(d.get("jours_exclus") or [])
    v = jour - dt.timedelta(days=1)
    while not magasin_ouvert(v, lun):
        v -= dt.timedelta(days=1)
    n, j = 0, jour
    while (j.year, j.month) == (v.year, v.month):
        n += magasin_ouvert(j, lun) and j.isoformat() not in exc
        j += dt.timedelta(days=1)
    return v, max(1, n) if (jour.year, jour.month) == (v.year, v.month) else 0


def _incentive_note(**kv):
    with LOCK:
        d = load()
        d.setdefault("incentive_auto", {}).update(kv)
        save(d)
        return d["incentive_auto"]


def incentive_matin(jour, envoyer=True):
    """Lit le coefficient, le compare au précédent, et l'envoie au groupe s'il a changé. Le premier relevé sert seulement de point de départ."""
    with LOCK:
        d = load()
    ref = (d.get("incentive_auto") or {}).get("ref")
    v, jours = incentive_preparer(d, jour)
    X = incentive_lire(v)
    neuf = {"veille": X["veille"], "coef": X["coef"]}
    if not ref:
        _incentive_note(ref=neuf, jour=jour.isoformat(), fini=now_s(), etat="point de départ", erreur="")
        return {"coef": X["coef"], "etat": "point de départ"}
    msg, corps, preuve = incentive_message(X, ref, jours)
    change = ref["coef"] != X["coef"] or ref["veille"][:7] != X["veille"][:7]
    if not envoyer:
        return {"coef": X["coef"], "avant": ref, "change": change, "texte": msg}
    if not change:
        _incentive_note(ref=neuf, jour=jour.isoformat(), fini=now_s(), etat="inchangé", erreur="")
        return {"coef": X["coef"], "etat": "inchangé"}
    while dt.datetime.now().strftime("%H:%M") < "09:00":
        time.sleep(5)
    with LOCK:   # noté AVANT l'envoi : en cas de doute ou de redémarrage, jamais de doublon
        if not (load().get("incentive_auto") or {}).get("actif", True):
            return {"etat": "en pause"}
        _incentive_note(jour=jour.isoformat(), fini=now_s(), etat="à vérifier", erreur="", texte=msg)
    try:
        BROWSER.call(owa.teams_send, "", msg, True, None, preuve, INC_GROUPE, corps, timeout=420)
    except Exception as e:
        err = str(e)[:250]
        if re.search("rien n'a été|zone de saisie introuvable", err):   # sûr que rien n'est parti : nouvel essai possible
            _incentive_note(fini="", etat="échec", erreur=err)
        elif "déjà dans la conversation" in err:
            _incentive_note(ref=neuf, etat="déjà dans le groupe")
        else:
            _incentive_note(ref=neuf, erreur=err)
        raise
    _incentive_note(ref=neuf, fini=now_s(), etat="envoyé", erreur="")
    log("Coefficient incentive envoyé au groupe du magasin")
    return {"coef": X["coef"], "etat": "envoyé"}


def incentive_loop():
    """Jours d'ouverture : lecture de Focus dès 8 h 50, envoi à 9 h, nouvel essai toutes les 5 min jusqu'à 10 h 30. Jamais de notification à Thomas (sa demande)."""
    BROWSER.ready.wait(120)
    suivant = 0
    while True:
        try:
            t = dt.datetime.now()
            with LOCK:
                d = load()
            R = d.get("incentive_auto") or {}
            if "08:50" <= t.strftime("%H:%M") < "10:30" and R.get("actif", True) and time.time() >= suivant and magasin_ouvert(t.date(), _lundis_ouverts(d)) \
                    and not (R.get("jour") == t.date().isoformat() and R.get("fini")):
                suivant = time.time() + 300
                try:
                    incentive_matin(t.date())
                except Exception as e:
                    log("Coefficient incentive :", e)
                    _incentive_note(essai=now_s(), erreur=str(e)[:250])
        except Exception as e:
            log("Coefficient incentive :", e)
        time.sleep(20)


def incentive_actif(on):
    return auto_actif("incentive", on)


def incentive_envoi_test():
    """Envoi réel d'un message marqué TEST au groupe du magasin (à la demande de Thomas). Un seul par jour ; ne change pas le coefficient de référence."""
    jour = dt.date.today()
    with LOCK:
        d = load()
        T = (d.get("incentive_auto") or {}).get("test") or {}
        if T.get("jour") == jour.isoformat() and T.get("etat") != "échec":
            return T
        ref = (d.get("incentive_auto") or {}).get("ref")
        _incentive_note(test={"jour": jour.isoformat(), "etat": "en cours", "heure": now_s()})

    def go():
        etat, err, msg = "envoyé", "", ""
        try:
            v, jours = incentive_preparer(d, jour)
            msg, corps, _ = incentive_message(incentive_lire(v), ref, jours)
            tete = "🧪 TEST d’envoi automatique du %s : ne pas tenir compte de ce message" % jour.strftime("%d/%m")
            msg, corps = tete + "\n\n" + msg, "<p><strong>%s</strong></p><p>&nbsp;</p>%s" % (tete, corps)
        except Exception as e:
            etat, err = "échec", str(e)[:250]
        if not err:
            try:
                BROWSER.call(owa.teams_send, "", msg, True, None, "TEST d’envoi automatique du " + jour.strftime("%d/%m"), INC_GROUPE, corps, timeout=420)
            except Exception as e:
                err = str(e)[:250]
                etat = "échec" if re.search("rien n'a été|zone de saisie introuvable", err) else "à vérifier"
        _incentive_note(test={"jour": jour.isoformat(), "etat": etat, "heure": now_s(), "erreur": err, "texte": msg})
        log("Coefficient incentive, envoi de test :", etat, err)
    threading.Thread(target=go, daemon=True).start()
    return {"etat": "en cours"}


def incentive_essai(quoi):
    """Contrôle sans rien envoyer : « apercu » lit Focus et montre le message ; « test » ouvre le groupe et lit son titre."""
    INC_TEST.clear()
    INC_TEST.update(etat="en cours", quoi=quoi)

    def go():
        try:
            r = BROWSER.call(owa.teams_send, "", "", False, None, None, INC_GROUPE, timeout=420) if quoi == "test" else incentive_matin(dt.date.today(), False)
            INC_TEST.update(etat="OK", resultat=r)
        except Exception as e:
            INC_TEST.update(etat="erreur", erreur=str(e)[:300])
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True, "message": "Lancé"}


def commandes_bg(auto=False):
    """Bouton « Mettre à jour » de l'onglet Commandes (auto : première ouverture, tant qu'il n'y a encore rien)."""
    with LOCK:
        d = load()
        X = d.setdefault("commandes", {})
        recent = (dt.datetime.now() - dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")
        if (X.get("en_cours") and (X.get("lance") or "") > recent) or (auto and X.get("essai")):
            return {"ok": True, "deja": True}
        X.update(en_cours=True, lance=now_s())
        save(d)
    threading.Thread(target=refresh_commandes, daemon=True).start()
    return {"ok": True}


def commande_relance(num, on):
    """Client relancé pour son questionnaire : case cochée par Thomas, gardée sur le mini PC."""
    with LOCK:
        d = load()
        c = ((d.get("commandes") or {}).get("liste") or {}).get(num)
        if not c:
            return {"ok": False, "error": "Commande introuvable"}
        if on:
            c["relance"] = dt.date.today().isoformat()
        else:
            c.pop("relance", None)
        H = d["commandes"].setdefault("coches", [])   # historique de tout ce qui est coché ou décoché (le plus récent en premier)
        H.insert(0, {"t": now_s(), "num": num, "c": c.get("c"), "d": c.get("d"), "on": bool(on)})
        del H[500:]
        save(d)
        return {"ok": True, "relance": c.get("relance"), "coches": H}


def brief_mag_options(opts):
    """Éléments cochés pour le message du Brief Magasin (gardés sur le mini PC : mêmes choix sur le Mac et les iPhone)."""
    ok = {str(k)[:20]: bool(v) for k, v in list((opts if isinstance(opts, dict) else {}).items())[:20]}
    with LOCK:
        d = load()
        d.setdefault("apple_mag", {})["options"] = ok
        save(d)
    return {"ok": True}


def brief_reg_options(o):
    """Cases cochées du message région (gardées sur le mini PC)."""
    o = o if isinstance(o, dict) else {}
    cases = lambda x: {str(k)[:20]: bool(v) for k, v in list((x if isinstance(x, dict) else {}).items())[:30]}
    nb = lambda v, ok, df: v if v in ok else df
    r = {"mode": "lundi" if o.get("mode") == "lundi" else "carte", "carte": cases(o.get("carte")), "lundi": cases(o.get("lundi")),
         "nv": nb(o.get("nv"), (3, 5, 10), 10), "nm": nb(o.get("nm"), (3, 5), 3), "cv": "tx" if o.get("cv") == "tx" else "acc"}
    with LOCK:
        d = load()
        d["region_options"] = r
        save(d)
    return {"ok": True}


def apple_mag_bg(auto=False):
    """Relevé demandé par le bouton, ou une seule fois par jour à l'ouverture de l'onglet (auto)."""
    with LOCK:
        d = load()
        A = d.setdefault("apple_mag", {})
        t = dt.datetime.now()
        recent = (t - dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")
        if A.get("en_cours") and (A.get("lance") or "") > recent:
            return {"ok": True, "deja": True}
        if auto and (A.get("essai") or "")[:10] == t.date().isoformat():
            return {"ok": True, "deja": True}
        A.update(en_cours=True, lance=now_s())
        save(d)
    threading.Thread(target=refresh_apple_mag, daemon=True).start()
    return {"ok": True}


def apple_mag_a_faire(A, t):
    """Vrai s'il est 9 h passées et que les ventes n'ont pas encore été relevées depuis 9 h aujourd'hui."""
    return 9 <= t.hour < 21 and (A.get("maj") or "") < t.strftime("%Y-%m-%d 09:00")


def apple_mag_loop():
    """Brief Magasin : relevé automatique tous les matins à 9 h (nouvel essai toutes les 10 min si Focus ne répond pas, 6 au maximum)."""
    BROWSER.ready.wait(120)
    jour, essais, suivant = "", 0, 0
    while True:
        try:
            t = dt.datetime.now()
            if t.date().isoformat() != jour:
                jour, essais, suivant = t.date().isoformat(), 0, 0
            with LOCK:
                d = load()
                A = d.setdefault("apple_mag", {})
                recent = (t - dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")
                go = auto_on("apple", d) and (apple_mag_a_faire(A, t) or apple_mag_a_faire(d.get("region_vendeurs") or {}, t)) and essais < 6 and time.time() >= suivant and not (A.get("en_cours") and (A.get("lance") or "") > recent)
                if go:
                    A.update(en_cours=True, lance=now_s())
                    save(d)
            if go:
                essais, suivant = essais + 1, time.time() + 600
                refresh_apple_mag(auto=True)
        except Exception as e:
            log("Brief magasin (9 h) :", e)
        time.sleep(20)


AVIS_REQUETE = "Boutique Orange Guérande 3 rue de la Fuie 44350 Guérande"
AVIS_VARIANTES = {"Mikael": ["Mikael", "Mickael", "Mickaël", "Mikaël", "Mika", "Micka"], "Kevin": ["Kevin", "Kévin"],
                  "Chloe": ["Chloe", "Chloé"], "Roman": ["Roman"], "Nicolas": ["Nicolas", "Nico"], "Maxence": ["Maxence", "Max"]}


def _sans_accent(t):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t or "") if unicodedata.category(c) != "Mn").lower()


def avis_equipe():
    """Prénoms des conseillers du magasin (planning de l'équipe), avec leurs variantes d'écriture."""
    with LOCK:
        P = ((load().get("heures_equipe") or {}).get("personnes") or {})
    out = {}
    for nom in P:
        pr = nom.split()[-1].capitalize() if nom.split() else ""
        if pr:
            out[pr] = AVIS_VARIANTES.get(pr, [pr])
    out.setdefault("Thomas", ["Thomas"])
    return out


def avis_prenoms(texte, equipe):
    t = " " + _sans_accent(texte) + " "
    return sorted(p for p, vs in equipe.items() if any(re.search(r"(?<![a-z])" + re.escape(_sans_accent(v)) + r"(?![a-z])", t) for v in vs))


def refresh_avis(force=False, depuis=None):
    """Avis Google du magasin : relevé une fois par jour par le mini PC (aucun crédit Claude), gardés mois par mois."""
    t = dt.datetime.now()
    with LOCK:
        A = load().get("avis_google") or {}
    if not force:   # plus de relevé automatique par le navigateur (bloquait la boîte Outlook du mini PC)
        return A
    if not depuis:
        depuis = (t.date() - dt.timedelta(days=21)).isoformat() if A.get("items") else "2026-11-01"
    with LOCK:
        d = load()
        d.setdefault("avis_google", {})["essai"] = dt.datetime.now().isoformat(timespec="seconds")
        d["avis_google"].update(en_cours=True, error="")
        save(d)
    try:
        r = BROWSER.call(owa.google_avis, AVIS_REQUETE, depuis, timeout=900)
        eq = avis_equipe()
        with LOCK:
            d = load()
            A = d.setdefault("avis_google", {})
            items = A.setdefault("items", {})
            nouveaux = sum(1 for a in r["avis"] if a["id"] not in items)
            for a in r["avis"]:
                old = items.get(a["id"]) or {}
                if old.get("exacte") and not a.get("exacte"):
                    a["date"], a["exacte"] = old["date"], True   # on garde la date exacte déjà connue
                elif old.get("date") and not a.get("exacte"):
                    a["date"] = old["date"]                      # première date vue = la plus juste
                a["prenoms"] = avis_prenoms(a.get("texte"), eq)
                a["vu"] = old.get("vu") or now_s()
                items[a["id"]] = a
            if r.get("trie"):   # date affichée seulement si la liste a vraiment été lue du plus récent au plus ancien
                A.update(releve=now_s(), nouveaux=nouveaux, connexion=False)
            A.update(maj=now_s(), error="" if r.get("trie") else "Liste incomplète : Google n'a pas laissé trier les avis par date. Réessaie dans quelques minutes.", en_cours=False, equipe=sorted(eq), lus=len(r["avis"]), depuis=depuis,
                     fiche=r.get("fiche") or {}, reseau=r.get("reponses_reseau"))
            save(d)
        log("Avis Google : %d avis lus depuis le %s" % (len(r["avis"]), depuis))
        return A
    except Exception as e:
        log("Avis Google :", e)
        msg = str(e)[:300]
        if "CONNEXION_GOOGLE" in msg:
            msg = "Le mini PC n'est plus connecté à Google : sans connexion, Google cache les avis récents."
        with LOCK:
            d = load()
            d.setdefault("avis_google", {}).update(error=msg, connexion="CONNEXION_GOOGLE" in str(e), en_cours=False)
            save(d)
            return d["avis_google"]


# ---------- Nouveaux avis Google : publiés tout seuls dans le groupe Teams du magasin (demandé par Thomas le 31/12/2026)
AVIS_DEBUT = "2026-12-31 11:36"   # les avis déjà connus à la mise en place ne sont pas publiés
AVIS_AFFICHE = {"Chloe": "Chloé"}


def avis_message(a, fiche):
    """(texte, html, preuve) d'un avis : court, neutre à 3 étoiles ou moins."""
    import html as _h
    M = [re.sub(r"[^\w'’-]", "", x) for x in (a.get("auteur") or "").split()]
    M = [x for x in M if x]
    nom = (M[0].capitalize() + (" %s." % M[-1][0].upper() if len(M) > 1 and M[-1][0].isalpha() else "")) if M else "Un client"
    note, txt = int(a.get("note") or 0), re.sub(r"\s+", " ", a.get("texte") or "").strip()
    if len(txt) > 300:
        txt = txt[:300].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"
    preuve = "– %s, le %s/%s" % (nom, a["date"][8:10], a["date"][5:7])
    T = [("%s Nouvel avis Google : %d/5" % ("⭐" if note >= 4 else "📝", note), True), ("", False),
         ("« %s »" % txt if txt else "(sans commentaire)", False), (preuve, False), ("", False)]
    if note >= 4:
        P = [AVIS_AFFICHE.get(p, p) for p in a.get("prenoms") or []]
        T.append(("👏 Bravo à %s !" % (" et ".join([", ".join(P[:-1]), P[-1]] if len(P) > 1 else P) or "l’équipe"), False))
    m = re.match(r"\s*(\d[.,]\d)\s*\(([\d\s]+)\)", (fiche or {}).get("note") or "")
    if m:
        T.append(("📊 Note du magasin : %s/5 (%s avis)" % (m.group(1).replace(".", ","), " ".join(m.group(2).split())), False))
    corps = "".join("<p>%s</p>" % (("<strong>%s</strong>" if g else "%s") % _h.escape(t) if t else "&nbsp;") for t, g in T)
    return "\n".join(t for t, _ in T), corps, preuve


def avis_a_publier(A, jour):
    """Avis jamais publiés, vus depuis la mise en place et vraiment récents (un vieil avis qui réapparaît n'est pas annoncé)."""
    dep, vieux = max(AVIS_DEBUT, A.get("annonce_depuis") or ""), (jour - dt.timedelta(days=10)).isoformat()
    fait = A.get("annonces") or {}
    L = [a for i, a in (A.get("items") or {}).items() if (a.get("vu") or "") > dep and (a.get("date") or "") >= vieux and a.get("note")
         and re.search("il y a", a.get("date_rel") or "") and (fait.get(i) or {}).get("etat", "échec") == "échec" and (fait.get(i) or {}).get("essais", 0) < 3]
    return sorted(L, key=lambda a: (a["date"], a["vu"]))


def _avis_note(ident=None, **kv):
    with LOCK:
        d = load()
        A = d.setdefault("avis_google", {})
        (A.setdefault("annonces", {}).setdefault(ident, {}) if ident else A).update(kv)
        save(d)


def avis_publier(a, fiche):
    """Un avis = un message. Noté AVANT l'envoi : en cas de doute ou de redémarrage, jamais de doublon."""
    msg, corps, preuve = avis_message(a, fiche)
    with LOCK:
        d = load()
        if not auto_on("avis", d):
            return
        n = ((d["avis_google"].get("annonces") or {}).get(a["id"]) or {}).get("essais", 0) + 1
        _avis_note(a["id"], etat="à vérifier", essais=n, heure=now_s(), texte=msg)
    try:
        BROWSER.call(owa.teams_send, "", msg, True, None, preuve, INC_GROUPE, corps, timeout=420)
        etat, err = "envoyé", ""
    except Exception as e:
        err = str(e)[:250]
        etat = "échec" if re.search("rien n'a été|zone de saisie introuvable", err) else "déjà dans le groupe" if "déjà dans la conversation" in err else "à vérifier"
    _avis_note(a["id"], etat=etat, erreur=err, heure=now_s())
    _avis_note(auto_etat="dernier avis : " + etat, auto_erreur="" if etat in ("envoyé", "déjà dans le groupe") else err)
    log("Avis Google, publication :", etat, err)


def avis_loop():
    """Jours d'ouverture : lecture des avis aux heures de l'onglet Automatisations, puis publication de chaque nouvel avis (aussi après « Actualiser »)."""
    BROWSER.ready.wait(120)
    heures = next(a[7] for a in AUTOS if a[0] == "avis")
    essais, suivant, pause = {}, 0, 0
    while True:
        try:
            t = dt.datetime.now()
            hm = t.strftime("%H:%M")
            with LOCK:
                d = load()
            A = d.get("avis_google") or {}
            if "09:30" <= hm < "19:30" and auto_on("avis", d) and magasin_ouvert(t.date(), _lundis_ouverts(d)):
                h = max((x for x in heures if x <= hm), default="")
                k = t.date().isoformat() + " " + h
                if h and (A.get("auto_fait") or "") < k and essais.get(k, 0) < 3 and time.time() >= suivant:
                    essais, suivant, avant = {k: essais.get(k, 0) + 1}, time.time() + 600, bool(A.get("connexion"))
                    A = refresh_avis(force=True)
                    if A.get("error"):
                        _avis_note(auto_erreur=A["error"])
                        if A.get("connexion"):
                            _avis_note(auto_fait=k)   # inutile d'insister avant l'heure suivante
                            if not avant:
                                notify("⭐ Avis Google", "Google a déconnecté le mini PC : reconnecte-toi depuis MyStore dans Home Assistant, onglet Avis Google.")
                    else:
                        _avis_note(auto_fait=k, auto_maj=now_s(), auto_erreur="")
                if not A.get("en_cours") and time.time() >= pause:
                    L = avis_a_publier(A, t.date())
                    if L:
                        avis_publier(L[0], A.get("fiche"))
                        pause = time.time() + 60
        except Exception as e:
            log("Avis Google, publication :", e)
        time.sleep(20)


def google_loop():
    """Connexion Google des avis : entretenue à 7 h 20 et 21 h ; une seule notification si Google l'a coupée."""
    fait, essais, suivant, demarrage = "", 0, 0, True   # contrôle aussi à chaque démarrage
    while True:
        try:
            t = dt.datetime.now()
            h = max((x for x in ("07:20", "21:00") if x <= t.strftime("%H:%M")), default="")
            k = t.date().isoformat() + " " + h
            if (h or demarrage) and k != fait and time.time() >= suivant:
                with LOCK:
                    d = load()
                A = d.get("avis_google") or {}
                if (not demarrage and (A.get("garde") or "") >= k) or not A.get("releve") or not auto_on("google", d):
                    fait, essais, demarrage = k, 0, False
                else:
                    essais, suivant = essais + 1, time.time() + 600
                    if essais >= 3:   # trois essais au plus, puis on attend le prochain horaire
                        fait, essais, demarrage = k, 0, False
                    ok = BROWSER.call(owa.google_garder, timeout=600)
                    with LOCK:
                        d = load()
                        A = d.setdefault("avis_google", {})
                        avant = bool(A.get("connexion"))
                        A.update(garde=now_s(), connexion=not ok)
                        if not ok:
                            A["error"] = "Le mini PC n'est plus connecté à Google : sans connexion, Google cache les avis récents."
                        elif avant:
                            A["error"] = ""
                        save(d)
                    fait, essais, demarrage = k, 0, False
                    log("Connexion Google :", "OK" if ok else "coupée par Google")
                    if not ok and not avant:
                        notify("⭐ Avis Google", "Google a déconnecté le mini PC : reconnecte-toi depuis MyStore dans Home Assistant, onglet Avis Google.")
        except Exception as e:
            log("Connexion Google :", e)
        time.sleep(20)


def set_jour_exclu(jour, on):
    """Jour du mois retiré du calcul « reste à faire par jour » (journée exceptionnelle, ex. 31/12)."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", jour or ""):
        return {"ok": False, "error": "Date invalide"}
    with LOCK:
        d = load()
        J = set(d.get("jours_exclus") or [])
        (J.add if on else J.discard)(jour)
        d["jours_exclus"] = sorted(j for j in J if j >= (dt.date.today() - dt.timedelta(days=62)).isoformat())
        save(d)
        return {"ok": True, "jours_exclus": d["jours_exclus"]}


def avis_import(items):
    """Avis relevés ailleurs (Chrome de Thomas) : ajoutés ou complétés, sans écraser une date déjà connue."""
    eq = avis_equipe()
    n = 0
    with LOCK:
        d = load()
        A = d.setdefault("avis_google", {})
        its = A.setdefault("items", {})
        for a in (items or [])[:300]:
            if not isinstance(a, dict) or not a.get("id"):
                continue
            a = {k: a.get(k) for k in ("id", "auteur", "note", "date_rel", "texte")}
            if re.match(r"bonjour\s+" + re.escape((a.get("auteur") or "").lower()), (a.get("texte") or "").lower()):
                a["texte"] = ""   # pas de commentaire : c'était la réponse du magasin
            old = its.get(a["id"]) or {}
            a["date"] = old.get("date") or owa._date_rel(a.get("date_rel"))
            a["exacte"] = old.get("exacte") or bool(re.search(r"minute|heure|jour", a.get("date_rel") or ""))
            a["prenoms"] = avis_prenoms(a.get("texte"), eq)
            a["vu"] = old.get("vu") or now_s()
            n += not old
            its[a["id"]] = a
        for a in its.values():   # même correction pour les avis déjà enregistrés
            if a.get("texte") and re.match(r"bonjour\s+" + re.escape((a.get("auteur") or "").lower()), a["texte"].lower()):
                a["texte"], a["prenoms"] = "", []
        A.update(maj=now_s(), releve=now_s(), nouveaux=n, error="", equipe=sorted(eq))
        save(d)
    return {"ok": True, "nouveaux": n}


def avis_refresh_bg(depuis=None):
    threading.Thread(target=refresh_avis, kwargs={"force": True, "depuis": depuis}, daemon=True).start()
    return {"ok": True, "message": "Lecture des avis Google lancée (2 à 5 minutes)"}


def brief_save(texte, nouveau=False):
    with LOCK:
        d = load()
        b = (d["briefs"] or [{}])[0]
        if nouveau and (not b or b.get("envoye")):   # le dernier est déjà parti : on ouvre un nouveau brouillon
            t = dt.date.today()
            b = {"semaine": (t - dt.timedelta(days=t.weekday())).isoformat(), "points_cles": [], "cree": now_s(), "envoye": "",
                 "sources": ["Tableau SEL de MyStore"], "magasins": (d.get("apple_region") or {}).get("magasins") or []}
            d["briefs"] = [b] + d["briefs"][:7]
        if d["briefs"]:
            if "texte_prepare" not in d["briefs"][0]:   # le brief du lundi reste disponible à côté du brief composé
                d["briefs"][0]["texte_prepare"] = d["briefs"][0].get("texte") or ""
            d["briefs"][0]["texte"] = (texte or "")[:6000]
            d["briefs"][0]["modifie"] = now_s()
            if nouveau:
                d["briefs"][0]["perso"] = dt.date.today().isoformat()
        save(d)
    return {"ok": True}


def mail_sig(m):
    return "|".join([(m.get("expediteur") or m.get("de") or m.get("nom") or "").lower().strip(),
                     re.sub(r"\s+", " ", (m.get("objet") or "")).strip().lower(), (m.get("date") or "")[:16]])


def is_vu(d, m):
    return m.get("id") in d.get("vus", []) or mail_sig(m) in d.get("vus_sig", [])


def set_vu(mid):
    with LOCK:
        d = load()
        if mid not in d["vus"]:
            d["vus"] = (d["vus"] + [mid])[-500:]
        m = next((x for x in d["mails"] if x["id"] == mid), None)
        if m:
            sg = mail_sig(m)
            if sg not in d["vus_sig"]:
                d["vus_sig"] = (d["vus_sig"] + [sg])[-800:]
        save(d)
    if m and m.get("non_lu"):
        try:
            mark_read(mid)
        except Exception as e:
            log("lu Outlook :", e)
    return {"ok": True}


def refresh_agenda(force=False):
    with LOCK:
        last = load()["agenda"].get("last_ok", "")
    if not force and last and last > (dt.datetime.now() - dt.timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M"):
        return
    try:
        try:
            evs = BROWSER.call(owa.calendar, 3, timeout=240)
        except owa.NeedLogin:
            login()
            evs = BROWSER.call(owa.calendar, 3, timeout=240)
    except Exception as e:
        log("Agenda :", e)
        with LOCK:
            d = load()
            d["agenda"]["error"] = str(e)
            save(d)
        return
    with LOCK:
        d = load()
        d["agenda"] = {"events": evs, "last_ok": now_s(), "error": ""}
        save(d)
    log("Agenda :", len(evs), "événement(s)")


def read_dates(limit=4):
    """Lit les mails internes / équipe récents pour en tirer les dates à retenir."""
    cut = (dt.datetime.now() - dt.timedelta(days=21)).isoformat()
    with LOCK:
        d = load()
        if d.get("dates_v") != 3:            # nouvelle lecture (images, en-tête ignoré)
            d["dates"], d["dates_v"] = {}, 3
            d["bodies"] = {}
            save(d)
        todo = [work.classify(m) for m in d["mails"] if m["id"] not in d["dates"] and not work.ignored(m)]
    todo = [m for m in todo if work.wants_dates(m) and m["iso"] >= cut][:limit]
    for m in todo:
        try:
            ref = dt.date.fromisoformat(m["iso"][:10]) if m["iso"] else dt.date.today()
            found = work.extract_dates(read_mail(m["id"]), ref)
        except Exception as e:
            log("Dates illisibles :", e)
            continue
        with LOCK:
            d = load()
            d["dates"][m["id"]] = found
            save(d)


def mark_read(mid):
    with LOCK:
        d = load()
        m = next((x for x in d["mails"] if x["id"] == mid), None)
    if not m:
        raise RuntimeError("Mail inconnu")
    BROWSER.call(owa.mark_read, mid, m.get("dossier", ""), timeout=120)
    with LOCK:
        d = load()
        for x in d["mails"]:
            if x["id"] == mid:
                x["non_lu"] = False
        if mid not in d["vus"]:
            d["vus"] = (d["vus"] + [mid])[-500:]
        sg = mail_sig(m)
        if sg not in d["vus_sig"]:
            d["vus_sig"] = (d["vus_sig"] + [sg])[-800:]
        save(d)
    return {"ok": True}


def set_ctl(mois, traite, resolu=None, note=""):
    """traite : mail envoyé à la paie ; resolu : réponse reçue, dossier clos (avec une note)."""
    with LOCK:
        d = load()
        for c in d["controles"]:
            if c.get("mois") == mois:
                if resolu is None:
                    c["traite"] = now_s() if traite else None
                else:
                    c["resolu"] = now_s() if resolu else None
                    c["note"] = (note or "")[:400] if resolu else ""
                    if resolu and not c.get("traite"):
                        c["traite"] = now_s()
        save(d)
    return {"ok": True}


def set_masque(key, on=True):
    with LOCK:
        d = load()
        if on:
            d["ev_masques"][key[:300]] = now_s()
        else:
            d["ev_masques"].pop(key[:300], None)
        # on oublie les événements passés depuis plus d'un mois
        lim = (dt.date.today() - dt.timedelta(days=31)).isoformat()
        d["ev_masques"] = {k: v for k, v in d["ev_masques"].items() if (k.split("|")[0] if k[:4].isdigit() else k.split("|")[2] if k.startswith("mail|") else "9") >= lim}
        save(d)
    return {"ok": True}


def set_prevenu(key, who, on):
    with LOCK:
        d = load()
        cur = d["prevenus"].setdefault(key, {})
        if on:
            cur[who] = now_s()
        else:
            cur.pop(who, None)
        if not cur:
            d["prevenus"].pop(key, None)
        save(d)
    return {"ok": True}


TACHES = [{"id": "activite_mensuelle", "titre": "Activité mensuelle", "jour": 1,
           "detail": "À faire à partir du 1er du mois"}]


def set_tache(tid, mois, fait):
    with LOCK:
        d = load()
        t = d["taches"].setdefault(tid, {})
        if fait:
            t[mois] = now_s()
        else:
            t.pop(mois, None)
        save(d)
    return {"ok": True}


def set_later(mid, on):
    with LOCK:
        d = load()
        if on:
            d["plus_tard"][mid] = {"depuis": now_s()}
        else:
            d["plus_tard"].pop(mid, None)
        save(d)
    return {"ok": True}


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


BINOMES = {}
JOBS = {}


def _my_slots(k):
    """Mes créneaux du jour k (planning perso, sans appel au site)."""
    plan, _ = work.fetch_planning(PLAN_KEY)
    for w in (plan or {}).get("weeks", []):
        for x in w["days"]:
            if x["day"] == k and x.get("known"):
                return "v2" + json.dumps(x["slots"], sort_keys=True)
    return None


def team_loop():
    """Qui ouvre / ferme avec Thomas aujourd'hui et demain : calculé UNE fois par jour,
    puis recalculé seulement si son propre planning de ce jour change. Gardé sur disque."""
    time.sleep(60)
    while True:
        try:
            now = dt.datetime.now()
            with LOCK:
                d = load()
                saved = dict(d.get("binomes") or {})
            changed = False
            for i in (0, 1) if auto_on("equipe", d) else ():
                k = (now.date() + dt.timedelta(days=i)).isoformat()
                sig = _my_slots(k)
                if sig is None:          # planning pas encore publié
                    continue
                if k in saved and saved[k].get("sig") == sig:
                    continue
                b = work.binomes(work.fetch_team(PLAN_KEY, k, max_age=0))
                if b is not None:
                    saved[k] = dict(b, sig=sig)
                    changed = True
            keep = {k: v for k, v in saved.items() if k >= now.date().isoformat()}
            if changed or len(keep) != len(saved):
                with LOCK:
                    d = load()
                    d["binomes"] = keep
                    save(d)
            BINOMES.clear()
            BINOMES.update({k: {x: y for x, y in v.items() if x != "sig"} for k, v in keep.items()})
        except Exception as e:
            print("Équipe :", e, flush=True)
        time.sleep(900)


def team_api(day):
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        return {"ok": False, "error": "Date invalide"}
    return work.fetch_team(PLAN_KEY, day, max_age=600)


def work_payload(public=False):
    with LOCK:
        d = load()
    mails = []
    for m in d["mails"][:150]:
        if work.ignored(m):
            continue
        c = work.classify(m)
        if m["id"] in d["avis"]:
            c["avis"] = d["avis"][m["id"]]
        if m["id"] in d["lancements"]:
            c["lancement"] = d["lancements"][m["id"]]
        if is_vu(d, m):
            c["vu"] = True
        if m["id"] in d["plus_tard"]:
            c["plus_tard"] = d["plus_tard"][m["id"]]["depuis"]
        mails.append(c)
    mails.sort(key=lambda m: m["iso"], reverse=True)
    plan, perr = work.fetch_planning(PLAN_KEY)
    paie, _ = work.fetch_paie(PLAN_KEY)
    jours = dict((paie or {}).get("planning") or {})
    for w in (plan or {}).get("weeks", []):
        for x in w["days"]:
            if x.get("known"):
                jours[x["day"]] = x["slots"]
    P = (paie or {}).get("paie") or {}
    bulletins = [{k: v for k, v in b.items() if k != "lignes"} for b in P.get("bulletins", [])]
    today = dt.date.today().isoformat()
    by_id = {m["id"]: m for m in mails}
    dates = sorted(({"date": x["date"], "texte": x["texte"], "id": mid, "qui": by_id[mid]["qui"], "objet": by_id[mid]["objet_net"]}
                    for mid, lst in d["dates"].items() if mid in by_id for x in lst if x["date"] >= today), key=lambda x: x["date"])
    evs = []
    for e in d["agenda"].get("events", []):
        if e["jour"] < today or re.search(r"activit[ée]s?\s+mensuelles?", e["titre"], re.I):   # faite en autonomie : rappel le 1er, pas dans l'agenda
            continue
        t = e["titre"].lower()
        link = next((m for m in mails if len(t) > 4 and t in (m.get("objet", "") + " " + m.get("objet_net", "")).lower()), None)
        chk = work.check_event(e, jours, ((plan or {}).get("adp") or {}).get("requests"))
        key = f'{e["jour"]}|{e["debut"]}|{e["titre"]}'
        if key in d["ev_masques"]:
            continue
        evs.append(dict(e, type="agenda", mail=link["id"] if link else None, planning=chk, cle=key,
                        prevenu=d["prevenus"].get(key, {})))
    for x in dates:
        if re.search(r"activit[ée]s?\s+mensuelles?", x["texte"], re.I):
            continue
        cle = f'mail|{x["id"]}|{x["date"]}|{x["texte"][:80]}'
        if cle in d["ev_masques"]:
            continue
        evs.append({"jour": x["date"], "debut": "", "fin": "", "titre": x["texte"], "organisateur": x["qui"],
                    "type": "mail", "mail": x["id"], "objet": x["objet"], "cle": cle})
    evs.sort(key=lambda e: (e["jour"], e.get("debut") or "99"))
    mois = dt.date.today().strftime("%Y-%m")
    taches = [dict(t, mois=mois, fait=d["taches"].get(t["id"], {}).get(mois),
                   historique=dict(sorted(d["taches"].get(t["id"], {}).items(), reverse=True)[:6]))
              for t in TACHES if dt.date.today().day >= t["jour"]]
    out = {"version": VERSION, "etat": _status(), "taches": taches, "vg": d["vg"], "focus": d["focus"], "focus_hist": d.get("focus_hist", {}), "heures_equipe": {k: v for k, v in (d.get("heures_equipe") or {}).items() if k != "jours"}, "bl_collab": d.get("bl_collab") or {}, "briefs": d["briefs"][:4], "apple_region": d.get("apple_region") or {}, "apple_mag": d.get("apple_mag") or {}, "region_sel": d.get("region_sel") or {}, "apple_annees": d.get("apple_annees") or {}, "region_options": d.get("region_options") or {}, "region_vendeurs": d.get("region_vendeurs") or {}, "jours_exclus": d.get("jours_exclus") or [], "lundis_ouverts": sorted(k for k, m in ((d.get("heures_equipe") or {}).get("jours") or {}).items()
                                 if dt.date.fromisoformat(k).weekday() == 0 and sum((m or {}).values()) > 0), "avis_google": d.get("avis_google") or {}, "commandes": d.get("commandes") or {}, "relances": relances_page(d), "automatisations": autos_page(d), "incentive_auto": dict({"actif": True}, **(d.get("incentive_auto") or {})), "whatsapp": d["whatsapp"], "badge": badge_count(d), "push_actif": bool(d.get("push_subs")), "mails": mails, "resume": work.digest(mails), "categories": work.categories(), "dates": dates[:12],
           "agenda": {"events": evs[:80], "last_ok": d["agenda"].get("last_ok"), "error": d["agenda"].get("error")},
           "planning": plan, "planning_erreur": perr, "lus": list(d["bodies"].keys()),
           "jours": jours, "heures": work.activity_hours(jours), "binomes": BINOMES,
           "salaire": {"bulletins": bulletins, "releve": P.get("last_ok"), "erreur": P.get("error"),
                       "controles": d["controles"][:12]}}
    if not public:
        out.update(cle=KEY, navigateur=BROWSER.error or None)
    return out


def loop():
    BROWSER.ready.wait(120)
    time.sleep(10)
    done = set()
    while True:
        t = dt.datetime.now()
        try:
            slot = max((h for h in RELEVES if t.strftime("%H:%M") >= h), default=None)
            key = t.date().isoformat() + " " + (slot or "")
            if slot and key not in done:
                done.add(key)
                if auto_on("agenda"):   # mails et WhatsApp : plus de relevé automatique (demandé par Thomas le 31/12/2026)
                    refresh_agenda()
            else:   # entre deux relevés : seulement les tâches à heure fixe (Cap Info jeudi, VG matin, Focus soir)
                refresh_capinfo()
                refresh_vg()
                refresh_focus()
                refresh_apple()
                refresh_avis()
                try:
                    refresh_bl_collab()
                except Exception as e:
                    log("BL conseillers :", e)
                try:
                    refresh_heures()
                except Exception as e:
                    log("heures équipe :", e)
        except Exception as e:
            log("boucle :", e)
        time.sleep(300)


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
    {"name": "paie_et_planning",
     "description": "Pour contrôler la paie de Thomas : bulletins de salaire ADP (net, brut, lignes de gains et retenues, "
                    "texte des lignes du bulletin), planning Flexiplanning jour par jour avec les heures par activité, "
                    "pointages ADP et congés posés, pour les mois demandés (format AAAA-MM).",
     "inputSchema": {"type": "object", "properties": {"mois": {"type": "array", "items": {"type": "string"},
                     "description": "Mois à fournir, ex. [\"2026-10\", \"2026-11\"]. Par défaut les 7 derniers."}}}},
    {"name": "enregistrer_controle",
     "description": "Enregistre dans MyStore le résultat d'un contrôle planning ↔ bulletin de salaire "
                    "(texte court en français, lisible par Thomas), pour un mois donné.",
     "inputSchema": {"type": "object", "properties": {"mois": {"type": "string"}, "texte": {"type": "string"},
                     "statut": {"type": "string", "enum": ["ok", "a_verifier", "erreur"]}}, "required": ["mois", "texte"]}},
    {"name": "agenda_pro",
     "description": "Événements à venir du calendrier Outlook pro de Thomas (réunions, invitations) et dates "
                    "relevées dans ses mails pro, avec le mail lié quand il existe.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "teams_conversations",
     "description": "Conversations Teams pro de Thomas (nom, dernier message, heure, non lu), relevées par le mini PC.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "teams_lire",
     "description": "Derniers messages d'une conversation Teams (nom exact venant de teams_conversations). Attention : Teams la marque alors comme lue.",
     "inputSchema": {"type": "object", "properties": {"nom": {"type": "string"}}, "required": ["nom"]}},
    {"name": "capinfo_liste",
     "description": "Éditions du Cap Info (actualité commerciale hebdo de l'intranet Orange Store) relevées par le mini PC, avec celles déjà résumées.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "capinfo_lire",
     "description": "Texte complet d'une édition du Cap Info (rubriques Le mot de…, Business, Vie du magasin, Check-list DM).",
     "inputSchema": {"type": "object", "properties": {"e": {"type": "integer", "description": "Numéro d'édition (champ e de capinfo_liste)"},
                     "rafraichir": {"type": "boolean", "description": "Relire la page sur l'intranet"}}, "required": ["e"]}},
    {"name": "enregistrer_capinfo",
     "description": "Enregistre dans MyStore le résumé d'une édition du Cap Info. resume : texte court. "
                    "titres : gros titres de la semaine [{titre, detail, marque, offre (true si c'est un prix ou une promo), debut, fin (AAAA-MM-JJ, "
                    "vide si le Cap Info ne la donne pas), images}] (toutes les petites infos importantes, ex. retour en stock). "
                    "periodes : offres et périodes commerciales [{marque (Apple, Samsung, Google, Xiaomi, FSM, Accessoires, Orange, Pro, "
                    "Divertissement, Reconditionné…), operation, debut AAAA-MM-JJ, fin AAAA-MM-JJ ou vide, details, mecanique (comment "
                    "l'offre fonctionne : remise, ODR, codes, conditions), concomitances (achats associés : téléphone + montre, écouteurs, "
                    "accessoires, forfait…), exemples (cas chiffrés concrets), images (ids d'images de capinfo_lire)}]. "
                    "Remplace ce qui était enregistré pour la même édition.",
     "inputSchema": {"type": "object", "properties": {"e": {"type": "integer"}, "resume": {"type": "string"},
                     "titres": {"type": "array", "items": {"type": "object"}},
                     "periodes": {"type": "array", "items": {"type": "object"}}}, "required": ["e", "resume"]}},
    {"name": "ventes_gagnantes_explorer",
     "description": "Le mini PC se connecte à Ventes Gagnantes (identifiants de la configuration) et renvoie le texte, les liens et les réponses de l'API des pages demandées (chemins comme « #/fil-info/ »). Captures visibles via /capimg/vg_N.png.",
     "inputSchema": {"type": "object", "properties": {"chemins": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "ventes_gagnantes",
     "description": "Résultats Ventes Gagnantes relevés par le mini PC : challenges en cours, classement de Thomas (conseiller) et du magasin G587 Guérande, fil d'info. rafraichir: true pour relever tout de suite (long).",
     "inputSchema": {"type": "object", "properties": {"rafraichir": {"type": "boolean"}}}},
    {"name": "explorer_page",
     "description": "Le mini PC ouvre une page (ex. Focus SAP Analytics Cloud, intranet) avec sa session Microsoft et renvoie texte, captures (/capimg/0_9_N.png) et appels réseau. etapes : « clic:Texte », « attendre:N », « touche:Enter », « saisir:texte », « texte ».",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}, "etapes": {"type": "array", "items": {"type": "string"}}, "attente": {"type": "integer"}}}},
    {"name": "teams_historique",
     "description": "Messages d'une conversation Teams (ex. « Apple Champion », « Team Apple ») depuis une date AAAA-MM-JJ, avec pièces jointes (Excel…) et images. Ouvre la conversation (marquée lue).",
     "inputSchema": {"type": "object", "properties": {"nom": {"type": "string"}, "depuis": {"type": "string"}}, "required": ["nom", "depuis"]}},
    {"name": "ventes_apple", "description": "Apple Watch, AirPods et iPhone neufs vendus par chaque conseiller d'un magasin (Focus). magasin : code, ex. G587 (défaut), G532 = Luçon. rafraichir: true sans dates = met à jour l'onglet Brief Magasin.",
     "inputSchema": {"type": "object", "properties": {"debut": {"type": "string"}, "fin": {"type": "string"}, "magasin": {"type": "string"}, "rafraichir": {"type": "boolean"}}}},
    {"name": "enregistrer_brief",
     "description": "Enregistre dans MyStore le brouillon du brief Apple de la semaine pour la Team Apple #GoOuest. Thomas le relit, le modifie et l'envoie lui-même depuis l'appli. texte : le brief prêt à envoyer (emojis OK, lignes courtes) ; points_cles : 3 à 6 points clés pour Thomas ; sources : d'où viennent les infos.",
     "inputSchema": {"type": "object", "properties": {"semaine": {"type": "string", "description": "Lundi de la semaine AAAA-MM-JJ"}, "texte": {"type": "string"},
                     "points_cles": {"type": "array", "items": {"type": "string"}}, "sources": {"type": "array", "items": {"type": "string"}},
                     "magasins": {"type": "array", "description": "Résultats Apple de chaque magasin SEL : {nom, apple, tw, montres, tx (0-1), fsm (0-1), pdm (0-1), ca}", "items": {"type": "object"}}}, "required": ["texte"]}},
    {"name": "teams_images",
     "description": "Capture les images (tableaux, visuels) d'un message Teams contenant un texte donné. Images visibles via /capimg/<nom>.",
     "inputSchema": {"type": "object", "properties": {"nom": {"type": "string"}, "contient": {"type": "string"}, "prefixe": {"type": "string"}}, "required": ["nom", "contient"]}},
    {"name": "lire_image",
     "description": "Lit le texte d'une image capturée (ex. tableau de résultats posté sur Teams, nom venant de teams_images) par reconnaissance de caractères, agrandie pour les petits chiffres.",
     "inputSchema": {"type": "object", "properties": {"nom": {"type": "string"}}, "required": ["nom"]}},
    {"name": "focus",
     "description": "Chiffres Focus (SAP) Business Live du mois relevés par le mini PC : G587 Guérande uniquement (placements, acquisitions, MEV, terminaux, taux…). rafraichir: true pour relever maintenant.",
     "inputSchema": {"type": "object", "properties": {"rafraichir": {"type": "boolean"}}}},
    {"name": "lire_capture",
     "description": "Lit un morceau d'une requête/réponse InA capturée par explorer_page (fichier ina_N.json).",
     "inputSchema": {"type": "object", "properties": {"fichier": {"type": "string"}, "partie": {"type": "string", "description": "requete ou reponse"}, "debut": {"type": "integer"}, "longueur": {"type": "integer"}}}},
    {"name": "heures_equipe", "description": "Heures de présence de chaque conseiller du magasin ce mois-ci (planning équipe). rafraichir: true pour relire.",
     "inputSchema": {"type": "object", "properties": {"rafraichir": {"type": "boolean"}}}},
    {"name": "focus_periode", "description": "Chiffres Focus de Guérande (volume, CA, RAF, R/O par objectif) entre deux dates AAAA-MM-JJ.",
     "inputSchema": {"type": "object", "properties": {"debut": {"type": "string"}, "fin": {"type": "string"}}, "required": ["debut", "fin"]}},
    {"name": "requete_focus",
     "description": "Rejoue une requête InA (JSON) sur Focus depuis l'onglet connecté du mini PC.",
     "inputSchema": {"type": "object", "properties": {"corps": {"type": "string"}, "fichier_modele": {"type": "string"}, "remplacer": {"type": "object"}, "debut": {"type": "integer"}, "longueur": {"type": "integer"}}}},
    {"name": "ventes_gagnantes_api",
     "description": "Appelle l'API Ventes Gagnantes (requêtes « rub=29&p=3&… ») avec la session du mini PC.",
     "inputSchema": {"type": "object", "properties": {"requetes": {"type": "array", "items": {"type": "string"}}, "max": {"type": "integer"},
                     "extraire": {"type": "string", "description": "Expression JS appliquée à la réponse JSON d (côté mini PC) pour ne renvoyer que l'utile"}}}},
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
            "releves": RELEVES}


def ocr_capimg(n):
    """Texte d'une image capturée (agrandie ×3 pour les petits chiffres)."""
    n = os.path.basename(str(n or ""))
    if not re.fullmatch(r"[0-9_]+\.png", n):
        raise ValueError("nom d'image invalide")
    src = os.path.join(owa.CAP_IMG_DIR, n)
    if not os.path.exists(src):
        raise ValueError("image introuvable : " + n)
    from PIL import Image
    import tempfile
    im = Image.open(src).convert("L")
    w, h = im.size
    im = im.resize((w * 3, h * 3), Image.LANCZOS)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        im.save(f.name)
        tmp = f.name
    try:
        return {"image": n, "taille": [w, h], "texte": owa._tess(tmp, "6")}
    finally:
        os.unlink(tmp)


def tool_call(name, args):
    args = args or {}
    if name == "mails_recents":
        lim = max(1, min(int(args.get("limite") or 30), 200))
        with LOCK:
            d = load()
        ms = [m for m in d["mails"] if not work.ignored(m)]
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
        res = [m for m in d["mails"] if not work.ignored(m) and t in (m["expediteur"] + " " + m["objet"] + " " + m["apercu"]).lower()]
        return {"mails": res[:max(1, min(int(args.get("limite") or 30), 200))]}
    if name == "planning_travail":
        data, err = work.fetch_planning(PLAN_KEY)
        if not data:
            raise RuntimeError(err or "Planning indisponible")
        return {"aujourdhui": data.get("today"), "demain": data.get("tomorrow"),
                "semaines": [w for w in data.get("weeks", []) if w.get("known")
                             and (dt.date.fromisoformat(w["monday"]) + dt.timedelta(days=6)).isoformat() >= dt.date.today().isoformat()][:6],
                "adp": {k: v for k, v in (data.get("adp") or {}).items() if k in ("balances", "requests", "last_ok")},
                "derniers_changements": (data.get("history") or [])[:10], "dernier_releve": data.get("last_ok")}
    if name == "paie_et_planning":
        paie, err = work.fetch_paie(PLAN_KEY)
        if not paie:
            raise RuntimeError(err or "Paie indisponible")
        P = paie.get("paie") or {}
        want = args.get("mois") or sorted({(b.get("date") or "")[:7] for b in P.get("bulletins", [])}, reverse=True)[:7]
        heures = work.activity_hours(paie.get("planning") or {})
        res = {"releve": P.get("last_ok"), "erreur": P.get("error"), "mois": {}}
        for mo in want:
            res["mois"][mo] = {
                "bulletins": [b for b in P.get("bulletins", []) if (b.get("date") or "")[:7] == mo
                              or ((b.get("periode") or {}).get("startDate") or "")[:7] == mo],
                "planning": {k: v for k, v in sorted((paie.get("planning") or {}).items()) if k[:7] == mo},
                "heures_par_activite": heures["mois"].get(mo),
                "pointages": {k: v for k, v in sorted((P.get("pointages") or {}).items()) if k[:7] == mo},
                "conges": [c for c in paie.get("conges") or [] if c.get("start", "")[:7] <= mo <= c.get("end", "")[:7]],
            }
        return res
    if name == "enregistrer_controle":
        with LOCK:
            d = load()
            old_c = next((c for c in d["controles"] if c.get("mois") == args.get("mois")), {})
            d["controles"] = [c for c in d["controles"] if c.get("mois") != args.get("mois")]
            d["controles"].insert(0, {"mois": str(args.get("mois")), "texte": str(args.get("texte"))[:6000],
                                      "statut": args.get("statut") or "ok", "le": now_s(),
                                      "traite": old_c.get("traite") if old_c.get("texte") == str(args.get("texte"))[:6000] else None})
            d["controles"] = sorted(d["controles"], key=lambda c: c["mois"], reverse=True)[:36]
            save(d)
        return {"ok": True}
    if name == "agenda_pro":
        return work_payload(public=True)["agenda"]
    if name == "teams_conversations":
        refresh_teams()   # lu seulement quand Claude le demande
        with LOCK:
            return load()["teams"]
    if name == "teams_lire":
        return {"nom": args.get("nom"), "messages": BROWSER.call(owa.teams_read, str(args.get("nom") or ""), timeout=120)}
    if name == "capinfo_liste":
        with LOCK:
            ci = load()["capinfo"]
        return {"editions": [dict(x, texte_disponible=str(x["e"]) in ci["textes"], resume_fait=str(x["e"]) in ci["resumes"]) for x in ci["editions"]],
                "last_ok": ci["last_ok"], "erreur": ci["error"]}
    if name == "capinfo_lire":
        e = str(int(args.get("e")))
        with LOCK:
            t = load()["capinfo"]["textes"].get(e)
        if not t or args.get("rafraichir") or "_images" not in t:
            t = BROWSER.call(owa.capinfo_read, int(e), timeout=300)
            with LOCK:
                d = load()
                d["capinfo"]["textes"][e] = t
                save(d)
        return {"e": int(e), "rubriques": t}
    if name == "enregistrer_capinfo":
        e = str(int(args.get("e")))
        txt = lambda v, n: str(v or "")[:n]
        per = []
        for p in args.get("periodes") or []:
            if isinstance(p, dict) and p.get("operation"):
                per.append({"marque": txt(p.get("marque") or "Autre", 40), "operation": txt(p["operation"], 200),
                            "debut": txt(p.get("debut"), 10), "fin": txt(p.get("fin"), 10), "details": txt(p.get("details"), 800),
                            "mecanique": txt(p.get("mecanique"), 1200), "concomitances": txt(p.get("concomitances"), 1200),
                            "exemples": txt(p.get("exemples"), 1200),
                            "images": [str(i)[:40] for i in (p.get("images") or [])][:4], "e": int(e)})
        titres = [{"titre": txt(t.get("titre"), 160), "detail": txt(t.get("detail"), 500), "marque": txt(t.get("marque"), 40),
                   "offre": bool(t.get("offre")), "debut": txt(t.get("debut"), 10), "fin": txt(t.get("fin"), 10),
                   "images": [str(i)[:40] for i in (t.get("images") or [])][:2]}
                  for t in (args.get("titres") or []) if isinstance(t, dict) and t.get("titre")]
        with LOCK:
            d = load()
            d["capinfo"]["resumes"][e] = {"texte": txt(args.get("resume"), 8000), "titres": titres[:25], "le": now_s()}
            d["capinfo"]["periodes"] = [p for p in d["capinfo"]["periodes"] if str(p.get("e")) != e] + per
            cap_cleanup(d["capinfo"])
            save(d)
        return {"ok": True, "periodes": len(per), "titres": len(titres)}
    if name == "ventes_gagnantes_explorer":
        o = _options()
        return BROWSER.call(owa.vg_explore, (o.get("ventes_gagnantes_identifiant") or "").strip(),
                            o.get("ventes_gagnantes_mot_de_passe") or "", list(args.get("chemins") or [])[:6], timeout=300)
    if name == "ventes_gagnantes":
        if args.get("rafraichir"):
            refresh_vg(force=True)
        with LOCK:
            return load()["vg"]
    if name == "ventes_apple":
        if args.get("rafraichir"):
            return refresh_apple_mag()
        t, mag = dt.date.today(), str(args.get("magasin") or "G587")
        deb, fin = str(args.get("debut") or t.replace(day=1).isoformat()), str(args.get("fin") or t.isoformat())
        if not re.fullmatch(r"[A-Z]\d{3}", mag) or not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", x) for x in (deb, fin)):
            return {"ok": False, "error": "Magasin ou dates invalides"}
        return {"magasin": mag, "debut": deb, "fin": fin, "vendeurs": apple_vendeurs(deb, fin, mag)}
    if name == "enregistrer_brief":
        b = {"semaine": str(args.get("semaine") or "")[:10], "texte": str(args.get("texte") or "")[:6000],
             "points_cles": [str(x)[:300] for x in (args.get("points_cles") or [])][:8],
             "sources": [str(x)[:200] for x in (args.get("sources") or [])][:8], "cree": now_s(), "envoye": "",
             "magasins": [m for m in (args.get("magasins") or []) if isinstance(m, dict)][:20] or sel_magasins()}
        with LOCK:
            d = load()
            if (d["briefs"] or [{}])[0].get("perso") == dt.date.today().isoformat():
                return {"ok": False, "error": "Thomas a déjà préparé son brief aujourd'hui dans MyStore : on ne le remplace pas."}
            b["texte_prepare"] = b["texte"]
            F = region_appliquer({"magasins": sel_magasins() or b["magasins"]}, region_codes(d))
            A = d.get("apple_region") or {}
            if A.get("source") == "focus":
                F.update(magasins=A["magasins"], sel=A["sel"])
            cites = [n for n in F["sortis"] if _sans_accent(n) in _sans_accent(b["texte"])]
            if cites:
                S = F["sel"]
                return {"ok": False, "error": "Brief non enregistré : %s ne fait plus partie de la région de Sébastien Le Bris (liste Focus). Réécris le texte sans le(s) citer. "
                        "Nos magasins : %s. Totaux de la région sans les magasins sortis : %d Apple, %d AirPods, %d montres, taux AOC %.1f %%."
                        % (" et ".join(cites), ", ".join(sorted(d["region_sel"]["magasins"].values())), S["apple"], S["tw"], S["montres"], (S["tx"] or 0) * 100)}
            b["magasins"] = F["magasins"]
            d["briefs"] = [b] + [x for x in d["briefs"] if x.get("semaine") != b["semaine"]][:7]
            save(d)
        notify("Brief Apple prêt", "Le brouillon du brief de la semaine est dans MyStore, à relire et envoyer.")
        return {"ok": True}
    if name == "teams_test_ouverture":
        return BROWSER.call(owa.teams_send, str(args.get("email")), "", False, timeout=240)
    if name == "wa_debug":
        return BROWSER.call(owa.wa_debug, timeout=120)
    if name == "teams_images":
        pre = re.sub(r"[^0-9_]", "", str(args.get("prefixe") or "0_7"))[:8] or "0_7"
        imgs = BROWSER.call(owa.teams_images, str(args.get("nom")), str(args.get("contient"))[:80], pre, timeout=300)
        out = []
        for n in (imgs.get("images") if isinstance(imgs, dict) else imgs) or []:
            try:
                o = ocr_capimg(n)
            except Exception as e:
                o = {"image": n, "texte": "", "erreur": str(e)}
            out.append(o)
        return {"images": out, "infos": imgs.get("infos") if isinstance(imgs, dict) else None}
    if name == "lire_image":
        return ocr_capimg(args.get("nom"))
    if name == "teams_historique":
        return BROWSER.call(owa.teams_history, str(args.get("nom")), str(args.get("depuis"))[:10], timeout=300)
    if name == "focus":
        if args.get("rafraichir"):
            refresh_focus(force=True)
        with LOCK:
            return load()["focus"]
    if name == "lire_capture" and str(args.get("fichier", "")).startswith("focus_cc"):
        j = dt.date.today()
        r = focus_par_cc(j.replace(day=1).isoformat(), j.isoformat(), hier="hier" in args["fichier"], essai="essai" in args["fichier"])
        t = json.dumps(r, ensure_ascii=False)
        a = int(args.get("debut") or 0)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 4000)]}
    if name == "lire_capture" and str(args.get("fichier", "")).startswith("focus_kpi_liste"):
        filtre = str(args["fichier"])[len("focus_kpi_liste"):].lstrip(":") or r"IA|Apple|Studio"
        # liste des objectifs (membres SousKPI) qui ont des ventes ce mois-ci à G587
        body = _focus_modele()
        body.pop("AsyncResponseRequest", None)
        it = body["Batch"][3]
        j = dt.date.today()
        a = it["Analytics"]["Definition"]
        a["Dimensions"].append({"Name": "SousKPI_LBH", "Axis": "Rows", "ReadMode": "Booked",
                                "Attributes": [{"Name": "SousKPI_LBH.ID", "Obtainability": "Always"}, {"Name": "SousKPI_LBH.Description", "Obtainability": "Always"}],
                                "ResultStructure": [{"Result": "Members", "Visibility": "Visible"}]})
        for o in _walk(it):
            if o.get("Comparison") == "BETWEEN" and "High" in o:
                o["Low"], o["High"] = j.replace(day=1).isoformat(), j.isoformat()
            if o.get("FieldName") == "[SousKPI_LBH].key":
                o["Elements"] = [{"Comparison": "=", "Hierarchy": {"Name": "Hier_KPI"}, "Low": "[SousKPI_LBH].[Hier_KPI].[(all)].[Focus]"}]
            if o.get("FieldName") == "[Account].key" and isinstance(o.get("Elements"), list):
                ref = o["Elements"][0]
                e2 = dict(ref); e2["Low"] = "[Account].[parentId].&[VolReel]"
                o["Elements"] = [e2]
        body["Batch"] = [it]
        t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=200)
        n = re.search(r'"Name":"SousKPI_LBH\.Description"[^\]]*"Values":\[([^\]]*)\]', t)
        i = re.search(r'"Name":"SousKPI_LBH\.ID"[^\]]*"Values":\[([^\]]*)\]', t)
        try:
            ds, ids = json.loads("[" + n.group(1) + "]"), json.loads("[" + i.group(1) + "]")
            paires = [[a, b] for a, b in zip(ids, ds) if re.search(filtre, a + " " + b, re.I)]
        except Exception:
            paires = None
        return {"statut": t[:3], "paires": paires}
    if name == "lire_capture" and str(args.get("fichier", "")).startswith("focus_kpi:"):
        # essai : un objectif Focus par son nom de membre (ex. focus_kpi:IA)
        membre = args["fichier"].split(":", 1)[1]
        body = _focus_modele()
        body.pop("AsyncResponseRequest", None)
        it = body["Batch"][3]   # requête de la tuile Photo/Studio (comptes CA + volume)
        j = dt.date.today()
        for o in _walk(it):
            if o.get("Comparison") == "BETWEEN" and "High" in o:
                o["Low"], o["High"] = j.replace(day=1).isoformat(), j.isoformat()
            if o.get("FieldName") == "[SousKPI_LBH].key":
                if membre.startswith("ID="):
                    o.clear()
                    o.update({"Elements": [{"Comparison": "=", "Low": membre[3:]}], "FieldName": "SousKPI_LBH.ID"})
                else:
                    for e in o.get("Elements") or []:
                        e["Low"] = "[SousKPI_LBH].[Hier_KPI].[(all)].[Focus].[%s]" % membre
            if o.get("FieldName") == "[Account].key" and isinstance(o.get("Elements"), list):
                ref = o["Elements"][0]
                for acc in ("VolReel", "VolObj", "CAReel", "CAObj", "RAF"):
                    e2 = dict(ref); e2["Low"] = "[Account].[parentId].&[%s]" % acc
                    o["Elements"].append(e2)
        body["Batch"] = [it]
        t = BROWSER.call(owa.ina_query, json.dumps(body, ensure_ascii=False), timeout=200)
        m = re.search(r'"Cells":\{"Values":\{"Encoding":"None","Values":\[([^\]]*)\]', t)
        n = re.search(r'"Name":"\[Account\]\.name"[^\]]*"Values":\[([^\]]*)\]', t)
        return {"statut": t[:3], "comptes": n.group(1) if n else None, "valeurs": m.group(1) if m else None, "debut": t[:600] if not m else ""}
    if name == "lire_capture" and str(args.get("fichier", "")).startswith("bl_comptes"):
        at = str(args.get("fichier"))[len("bl_comptes"):].lstrip(":")
        t = json.dumps(bl_comptes(attrs=at.split(",") if at else None), ensure_ascii=False)
        a = int(args.get("debut") or 0)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 6000)]}
    if name == "lire_capture" and str(args.get("fichier", "")).startswith("classeur"):
        with open(os.path.join(DATA, "explore", "dernier_classeur.json"), encoding="utf-8") as fh:
            F = json.load(fh)["feuilles"]
        q = str(args["fichier"])[len("classeur"):].lstrip(":")
        if q in F:
            a0 = int(args.get("debut") or 0)
            return {"feuille": q, "lignes": len(F[q]), "texte": F[q][a0:a0 + int(args.get("longueur") or 60)]}
        return {"feuilles": {k: len(v) for k, v in F.items()}, "lignes_sel": {k: [l for l in v if re.search(q or "SEL", l)][:25] for k, v in F.items()}}
    if name == "lire_capture" and str(args.get("fichier", "")).startswith("avis_google"):
        dep = str(args["fichier"])[len("avis_google"):].lstrip(":") or None
        A = refresh_avis(force=True, depuis=dep)
        its = sorted((A.get("items") or {}).values(), key=lambda a: a.get("date") or "", reverse=True)
        return {k: v for k, v in A.items() if k != "items"} | {"nb": len(its), "exactes": sum(1 for a in its if a.get("exacte")), "apercu": its[:6]}
    if name == "lire_capture" and args.get("fichier") == "apple_region":
        return refresh_apple(force=True)
    if name == "lire_capture" and args.get("fichier") == "region_tableau":   # pour préparer le brief : le tableau de Fabien, refait depuis Focus
        if args.get("partie") == "actualiser":
            refresh_apple_mag()
        with LOCK:
            d = load()
        A, V = d.get("apple_region") or {}, (d.get("region_vendeurs") or {}).get("vendeurs") or []
        P = {m["nom"]: m for m in A.get("precedent") or []}
        col = ("nom", "apple", "tw", "montres", "tx", "fsm", "pdm", "ca")
        return {"source": A.get("fichier"), "maj": A.get("maj"), "erreur": (d.get("region_vendeurs") or {}).get("error"), "debut": A.get("debut"), "fin": A.get("fin"), "comparaison_au": A.get("depuis"),
                "region_SEL": A.get("sel"), "national": A.get("national"), "grand_ouest": A.get("grand_ouest"), "rang": A.get("rang"), "rangs": A.get("rangs"), "nb_regions": A.get("nb_regions"),
                "magasins": [dict({k: m.get(k) for k in col}, avant={k: P[m["nom"]].get(k) for k in ("apple", "tw", "montres", "tx")} if m["nom"] in P else None) for m in A.get("magasins") or []],
                "liste_region": (d.get("region_sel") or {}).get("magasins"), "conseillers": len(V)}
    if name == "lire_capture" and args.get("fichier") == "region":   # contrôle : liste des magasins et nombre de conseillers lus
        with LOCK:
            d = load()
        R, A, V = d.get("region_sel") or {}, d.get("apple_region") or {}, d.get("region_vendeurs") or {}
        return {"region": R, "tableau": [m["nom"] for m in A.get("magasins") or []], "sortis": A.get("sortis"), "sel": A.get("sel"), "conseillers": len(V.get("vendeurs") or []),
                "maj": V.get("maj"), "erreur": V.get("error"), "brief": {k: (d["briefs"] or [{}])[0].get(k) for k in ("semaine", "envoye", "points_cles")}}
    if name == "lire_capture" and args.get("fichier") == "apple_mag":   # relève et renvoie les ventes Apple de l'onglet Brief Magasin
        t = json.dumps(refresh_apple_mag(), ensure_ascii=False)
        a = int(args.get("debut") or 0)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 4000)]}
    if name == "lire_capture" and args.get("fichier") == "automatisations":   # état de l'onglet Automatisations (lecture seule)
        with LOCK:
            return autos_page(load())
    if name == "lire_capture" and args.get("fichier") == "incentive":   # coefficient du matin : « apercu » ou « test » (rien n'est envoyé), sinon l'état
        if args.get("partie") in ("apercu", "test"):
            return incentive_essai(args["partie"])
        if args.get("partie") == "envoyer_test":
            return incentive_envoi_test()
        with LOCK:
            return {"auto": load().get("incentive_auto") or {}, "essai": INC_TEST}
    if name == "lire_capture" and args.get("fichier") == "relances":   # messages prévus ; partie « test » : ouvre chaque conversation, n'écrit rien
        with LOCK:
            P = relances_page(load())
        if args.get("partie") == "test":
            threading.Thread(target=relances_test, args=([x["nom"] for x in P["apercu"]],), daemon=True).start()
            return {"ok": True, "message": "Test lancé"}
        if str(args.get("partie") or "").startswith("decocher:"):   # coche « Client relancé » mise par erreur
            return commande_relance(args["partie"][9:].strip(), False)
        if str(args.get("partie") or "").startswith("envoyer:"):
            return relance_test_envoi(args["partie"][8:].strip())
        if str(args.get("partie") or "").startswith("renvoyer:"):   # après avoir vérifié à l'œil que le premier n'est pas parti
            return relance_test_envoi(args["partie"][9:].strip(), True)
        P["test"] = RELANCES_TEST
        return P
    if name == "lire_capture" and args.get("fichier") == "commandes":   # suivi des commandes fibre (partie « actualiser » : relit Focus)
        if args.get("partie") == "actualiser":
            refresh_commandes()
        with LOCK:
            return load().get("commandes") or {}
    if name == "lire_capture" and args.get("fichier") == "apple_annees":
        with LOCK:
            d = load()
        return {"place_mois": (d.get("apple_region") or {}).get("place"), "maj": (d.get("apple_region") or {}).get("maj"), "annees": d.get("apple_annees") or {}}
    if name == "lire_capture" and args.get("fichier") == "bl_collab":
        refresh_bl_collab(force=True)
        with LOCK:
            t = json.dumps(load().get("bl_collab") or {}, ensure_ascii=False)
        a = int(args.get("debut") or 0)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 4000)]}
    if name == "lire_capture" and args.get("fichier") == "focus_modele":
        b = _focus_modele()
        it = json.loads(json.dumps(b["Batch"][0]))
        a = int(args.get("debut") or 0)
        t = json.dumps(it, ensure_ascii=False)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 4000)]}
    if name == "lire_capture" and args.get("fichier") == "heures_equipe":
        with LOCK:
            return {k: v for k, v in (load().get("heures_equipe") or {}).items() if k != "jours"}
    if name == "lire_capture":
        f = os.path.basename(str(args.get("fichier") or ""))
        with open(os.path.join(DATA, "explore", f), encoding="utf-8") as fh:
            raw = fh.read()
        c, _ = json.JSONDecoder().raw_decode(raw)   # tolère deux captures collées dans le même fichier
        partie = str(args.get("partie") or "reponse")
        cherche = ""
        if "?" in partie:                            # « reponse?mot » : extraits autour de chaque occurrence
            partie, cherche = partie.split("?", 1)
        t = c.get(partie) or ""
        if cherche:
            L = int(args.get("longueur") or 300)
            pos, out, i = int(args.get("debut") or 0), [], 0
            while len(out) < 15:
                i = t.find(cherche, pos)
                if i < 0:
                    break
                out.append({"pos": i, "extrait": t[max(0, i - L // 2): i + L]})
                pos = i + len(cherche)
            return {"taille": len(t), "trouves": out}
        a = int(args.get("debut") or 0)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 4000)]}
    if name == "heures_equipe":
        h = refresh_heures(force=bool(args.get("rafraichir")))
        return {k: v for k, v in h.items() if k != "jours"}
    if name == "focus_periode":
        return focus_periode(str(args["debut"]), str(args["fin"]))
    if name == "requete_focus":
        body = str(args.get("corps") or "")
        if args.get("fichier_modele"):
            with open(os.path.join(DATA, "explore", os.path.basename(str(args["fichier_modele"]))), encoding="utf-8") as fh:
                body = json.load(fh)["requete"]
        for k, v in (args.get("remplacer") or {}).items():
            body = body.replace(str(k), str(v))
        t = BROWSER.call(owa.ina_query, body, timeout=300)
        try:
            with open(os.path.join(DATA, "explore", "derniere_requete.json"), "w", encoding="utf-8") as fh:
                json.dump({"requete": body, "reponse": t}, fh, ensure_ascii=False)
        except OSError:
            pass
        a = int(args.get("debut") or 0)
        return {"taille": len(t), "texte": t[a:a + int(args.get("longueur") or 4000)]}
    if name == "explorer_page":
        u = str(args.get("url") or "")
        if u and not re.match(r"https://([a-z0-9-]+\.)*(hcs\.cloud\.sap|sharepoint\.com|ventes-gagnantes\.com|cloud\.microsoft|office\.com|microsoftonline\.com)/", u):
            return {"ok": False, "error": "Adresse non autorisée"}
        o = _options()
        return BROWSER.call(owa.web_explore, u, list(args.get("etapes") or [])[:12], int(args.get("attente") or 45),
                            ((o.get("focus_identifiant") or "").strip(), o.get("focus_mot_de_passe") or ""), timeout=900)
    if name == "ventes_gagnantes_api":
        o = _options()
        return BROWSER.call(owa.vg_api, (o.get("ventes_gagnantes_identifiant") or "").strip(),
                            o.get("ventes_gagnantes_mot_de_passe") or "", list(args.get("requetes") or [])[:10],
                            int(args.get("max") or 6000), str(args.get("extraire") or ""), timeout=400)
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
    timeout = 60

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

    def handle_one_request(self):
        if not appli.interne(self.client_address[0]):   # seulement via le tunnel sécurisé
            self.close_connection = True
            return
        return super().handle_one_request()

    def _ok_path(self):
        return secrets.compare_digest(urlparse(self.path).path.rstrip("/"), "/mcp/" + KEY)

    def do_GET(self):
        self._send(405 if self._ok_path() else 404, None, {"Allow": "POST"})

    def do_DELETE(self):
        self._send(200 if self._ok_path() else 404)

    def do_POST(self):
        if not self._ok_path():
            return self._send(404, {"error": "introuvable"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > 200000:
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
    timeout = 30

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
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            # affichée dans Home Assistant (cadre de la même origine) : seul HA peut l'encadrer
            self.send_header("Content-Security-Policy", appli.CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'"))
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n >= (9000000 if urlparse(self.path).path.rstrip("/") == "/api/apple-depot" else 20000):
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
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
        if p in ("/favicon-32.png", "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"):
            with open(os.path.join(BASE, "web", p[1:]), "rb") as f:
                return self._send(200, f.read(), "image/png")
        if appli.MDI_RX.fullmatch(p):
            with open(os.path.join(BASE, "web", p[1:]), "rb") as f:
                return self._send(200, f.read(), "text/css; charset=utf-8" if p.endswith(".css") else "font/" + p.rsplit(".", 1)[1])
        if p == "/api/team":
            from urllib.parse import parse_qs
            return self._send(200, team_api((parse_qs(urlparse(self.path).query).get("day") or [""])[0]))
        if p.startswith("/capimg/"):
            return self._capimg(p)
        if p == "/api/pay-raw":
            return self._send(200, work.fetch_pay_raw(PLAN_KEY) or {})
        if p == "/api/screen":
            try:
                return self._send(200, BROWSER.call(owa.screenshot, timeout=30), "image/jpeg")
            except Exception as e:
                return self._send(503, {"ok": False, "error": str(e)})
        self._send(404, {"ok": False})

    def _capimg(self, p):
        f = p.split("/")[-1]
        if not re.fullmatch(r"\d+_\d+_\d+\.(jpg|png|gif)", f):
            return self._send(404, {"ok": False})
        try:
            with open(os.path.join(owa.CAP_IMG_DIR, f), "rb") as fh:
                return self._send(200, fh.read(), "image/" + ("jpeg" if f.endswith("jpg") else f.rsplit(".", 1)[1]))
        except OSError:
            return self._send(404, {"ok": False})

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
            elif p == "/api/google":   # page de connexion Google : Thomas se connecte lui-même (avis Google complets)
                BROWSER.call(owa.goto_google, timeout=90)
            elif p == "/api/tool-async":   # outil long : lancé en arrière-plan, résultat via /api/tool-result
                jid = str(int(time.time() * 1000))
                JOBS[jid] = {"etat": "en cours"}

                def run(n=str(b.get("name")), a=b.get("args") or {}, j=jid):
                    try:
                        JOBS[j] = {"etat": "fini", "ok": True, "res": tool_call(n, a)}
                    except Exception as e:
                        JOBS[j] = {"etat": "fini", "ok": False, "error": str(e)}
                threading.Thread(target=run, daemon=True).start()
                return self._send(200, {"ok": True, "job": jid})
            elif p == "/api/tool-result":
                return self._send(200, JOBS.get(str(b.get("job")), {"etat": "inconnu"}))
            elif p == "/api/tool":      # mêmes outils que Claude, depuis la page (propriétaire seulement)
                try:
                    return self._send(200, {"ok": True, "res": tool_call(str(b.get("name")), b.get("args") or {})})
                except Exception as e:
                    return self._send(200, {"ok": False, "error": str(e)})
            elif p == "/api/markread":
                return self._send(200, mark_read(str(b.get("id", ""))))
            elif p == "/api/ctl":
                return self._send(200, set_ctl(str(b.get("mois", "")), bool(b.get("traite")), b.get("resolu"), str(b.get("note", ""))))
            elif p == "/api/prevenu":
                return self._send(200, set_prevenu(str(b.get("cle", "")), str(b.get("qui", ""))[:40], bool(b.get("on"))))
            elif p == "/api/vu":
                return self._send(200, set_vu(str(b.get("id", ""))))
            elif p == "/api/teams-send":
                return self._send(200, teams_send(str(b.get("email", "")), str(b.get("message", ""))))
            elif p == "/api/tache":
                return self._send(200, set_tache(str(b.get("id", "")), str(b.get("mois", ""))[:7], bool(b.get("fait"))))
            elif p == "/api/later":
                return self._send(200, set_later(str(b.get("id", "")), bool(b.get("on"))))
            elif p == "/api/read":
                return self._send(200, {"ok": True, "texte": read_mail(str(b.get("id", "")))})
            elif p == "/api/login":
                login(force=True)
                return self._send(200, refresh("après connexion"))
            elif p == "/api/refresh":
                refresh_agenda(force=True)
                return self._send(200, {"ok": True})
            elif p == "/api/vg-refresh":
                return self._send(200, vg_refresh_bg())
            elif p == "/api/wa-link":
                return self._send(200, wa_link())
            elif p == "/api/brief-save":
                return self._send(200, brief_save(str(b.get("texte", "")), bool(b.get("nouveau"))))
            elif p == "/api/apple-depot":
                return self._send(200, apple_depot(str(b.get("nom") or ""), str(b.get("b64") or "")))
            elif p == "/api/point-vu":
                return self._send(200, set_point_vu(str(b.get("cree") or ""), int(b.get("i") or 0), bool(b.get("vu"))))
            elif p == "/api/brief-reg-options":
                return self._send(200, brief_reg_options(b.get("options")))
            elif p == "/api/brief-mag-options":
                return self._send(200, brief_mag_options(b.get("options")))
            elif p == "/api/apple-mag":
                return self._send(200, apple_mag_bg(bool(b.get("auto"))))
            elif p == "/api/focus-refresh":
                return self._send(200, focus_refresh_bg())
            elif p == "/api/jour-exclu":
                return self._send(200, set_jour_exclu(str(b.get("jour") or ""), bool(b.get("on"))))
            elif p == "/api/commandes":
                return self._send(200, commandes_bg(bool(b.get("auto"))))
            elif p == "/api/relances-actif":
                return self._send(200, relances_actif(bool(b.get("on"))))
            elif p == "/api/auto-actif":
                return self._send(200, auto_actif(str(b.get("cle") or ""), b.get("on") is True))
            elif p == "/api/incentive-actif":
                return self._send(200, incentive_actif(bool(b.get("on"))))
            elif p == "/api/commande-relance":
                return self._send(200, commande_relance(str(b.get("num") or ""), bool(b.get("on"))))
            elif p == "/api/avis-import":
                return self._send(200, avis_import(b.get("items")))
            elif p == "/api/avis-refresh":
                return self._send(200, avis_refresh_bg(str(b.get("depuis") or "")[:10] or None))
            else:
                return self._send(404, {"ok": False})
        except Exception as e:
            return self._send(200, {"ok": False, "error": str(e)})
        self._send(200, {"ok": True})


def arret(*_):
    """Mise à jour ou redémarrage : on ferme le navigateur proprement, sinon ses connexions récentes sont perdues."""
    try:
        BROWSER.call(owa.fermer, timeout=25)
        log("Arrêt : connexions du navigateur enregistrées")
    except Exception as e:
        log("Arrêt :", e)
    os._exit(0)


def main():
    signal.signal(signal.SIGTERM, arret)
    BROWSER.start()
    threading.Thread(target=google_loop, daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=team_loop, daemon=True).start()
    threading.Thread(target=apple_mag_loop, daemon=True).start()
    threading.Thread(target=relances_loop, daemon=True).start()
    threading.Thread(target=incentive_loop, daemon=True).start()
    threading.Thread(target=avis_loop, daemon=True).start()
    threading.Thread(target=focus_loop, daemon=True).start()
    threading.Thread(target=lambda: ThreadingHTTPServer(("0.0.0.0", 8100), McpHandler).serve_forever(), daemon=True).start()
    ctx = {"password": APP_PASSWORD, "work_payload": work_payload, "refresh": refresh, "read_mail": read_mail, "later": set_later, "markread": mark_read, "ctl": set_ctl, "prevenu": set_prevenu, "masquer": set_masque, "tache": set_tache, "vu": set_vu, "team": team_api, "vg_refresh": vg_refresh_bg, "jour_exclu": set_jour_exclu, "avis_refresh": avis_refresh_bg, "commandes": commandes_bg, "commande_relance": commande_relance, "relances_actif": relances_actif, "incentive_actif": incentive_actif, "auto_actif": auto_actif, "focus_refresh": focus_refresh_bg, "pdf_prepare": pdf_prepare, "pdf_get": pdf_get, "wa_link": wa_link, "push_sub": push_sub, "push_key": lambda: {"key": vapid()["public"]}, "brief_save": brief_save, "apple_depot": apple_depot, "apple_mag": apple_mag_bg, "point_vu": set_point_vu, "brief_reg_options": brief_reg_options, "brief_mag_options": brief_mag_options, "capimg_dir": owa.CAP_IMG_DIR, "teams_send": teams_send,
           "notify": notify, "log": log}
    threading.Thread(target=lambda: ThreadingHTTPServer(("0.0.0.0", 8101), appli.make_handler(ctx)).serve_forever(), daemon=True).start()
    log("MyStore", VERSION, "démarré — relevés à", ", ".join(RELEVES))
    if 0 < len(APP_PASSWORD) < 12:   # rappel une seule fois par version
        with LOCK:
            d = load()
            if d.get("alerte_mdp") != VERSION:
                d["alerte_mdp"] = VERSION
                save(d)
                notify("🔐 MyStore", "Ton mot de passe MyStore est court : choisis-en un de 12 caractères ou plus dans les réglages du module.")
    ThreadingHTTPServer(("0.0.0.0", 8099), PageHandler).serve_forever()


if __name__ == "__main__":
    main()
