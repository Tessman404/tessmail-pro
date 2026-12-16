"""MyStore : regroupe le planning et ADP (lus dans Tessplanning) et les mails pro classés.

Le classement des mails se fait ici, sur le mini PC, sans service extérieur.
"""
import datetime as dt
import json
import re
import threading
import time
import urllib.request

PLANNING_URL = "http://61328c9e-tessplanning:8098/interne/view"
_CACHE = {"t": 0, "data": None, "err": ""}
_LOCK = threading.Lock()

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]

CATS = [
    # (clé, libellé, icône, couleur, règle sur « expéditeur + nom + objet »)
    ("clients", "Clients", "mdi-star-face", "#facc15", r"avis|étoile|client vous|réclamation"),
    ("securite", "Sécurité & codes", "mdi-shield-key", "#94a3b8", r"code de vérification|mot de passe|password|securityservices|réinitialis|connexion inhabituelle"),
    ("formation", "Formations", "mdi-school", "#38bdf8", r"beedeez|campus|formation|parcours|e-learning|collection"),
    ("sondage", "Sondages", "mdi-poll", "#a78bfa", r"sondage|questionnaire|enquête|ecoute_salarie|satisfaction"),
    ("interne", "Infos internes", "mdi-bullhorn", "#fb923c", r"communicationinterne|newsletter|cse |cse$|kadeos|meyclub|cap info|actualit|msurvey|one sell"),
]
CAT_EQUIPE = ("equipe", "Équipe & managers", "mdi-account-group", "#f472b6")
CAT_AUTRES = ("autres", "Autres", "mdi-email-outline", "#9ca3af")
ROBOTS = r"no-?reply|noreply|info|service|communication|questionnaire|ecoute|security|notification|newsletter|mailer|support"
ACTION = r"merci de|à faire|avant le|n'oubliez pas|rappel|invitation|réunion|deadline|urgent|à compléter|répondre|valider|objectif"


def fetch_planning(key):
    """Planning + ADP depuis Tessplanning (cache 2 min)."""
    with _LOCK:
        if _CACHE["data"] is not None and time.time() - _CACHE["t"] < 120:
            return _CACHE["data"], _CACHE["err"]
        if not key:
            return None, "Clé de partage avec Tessplanning manquante"
        try:
            r = urllib.request.Request(PLANNING_URL, headers={"X-Tesswork-Key": key})
            with urllib.request.urlopen(r, timeout=15) as resp:
                data = json.loads(resp.read().decode())
            _CACHE.update(t=time.time(), data=data, err="")
        except Exception as e:
            _CACHE.update(t=time.time() - 90, err="Planning indisponible : " + str(e))
        return _CACHE["data"], _CACHE["err"]


def fetch_pay_raw(key):
    if not key:
        return None
    try:
        r = urllib.request.Request(PLANNING_URL.replace("/interne/view", "/interne/pay-raw"), headers={"X-Tesswork-Key": key})
        with urllib.request.urlopen(r, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        return {"erreur": str(e)}


def person(m):
    """« ludovic.nourry@… » ou « Ludovic NOURRY » → « Ludovic Nourry » (None si c'est un robot)."""
    addr = m.get("expediteur", "")
    if re.search(ROBOTS, addr, re.I):
        return None
    nom = (m.get("nom") or "").strip()
    if nom and not re.search(ROBOTS, nom, re.I) and len(nom.split()) in (2, 3):
        return " ".join(w.capitalize() if w.isupper() or w.islower() else w for w in nom.split())
    local = addr.split("@")[0]
    if "@" in addr and re.fullmatch(r"[a-zà-ü]+[._-][a-zà-ü-]+", local, re.I):
        return " ".join(p.capitalize() for p in re.split(r"[._]", local))
    return None


def when(m):
    s = m.get("date", "")
    x = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+(\d{1,2}):(\d{2}))?", s)
    if x:
        d, mo, y, h, mi = x.groups()
        try:
            return dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0))
        except ValueError:
            pass
    return None


def classify(m):
    who = person(m)
    blob = " ".join([m.get("expediteur", ""), m.get("nom", ""), m.get("objet", "")]).lower()
    cat = None
    for key, lab, ico, col, rx in CATS:
        if re.search(rx, blob, re.I):
            cat = (key, lab, ico, col)
            break
    if cat is None or (who and cat[0] in ("interne", "autres")):
        cat = CAT_EQUIPE if who else (cat or CAT_AUTRES)
    w = when(m)
    clean = lambda x: re.sub(r"[\ue000-\uf8ff\u25a0-\u25ff]", "", x or "").strip()
    m = dict(m, objet=re.sub(r"^\S+@\S+\s+", "", clean(m.get("objet"))), nom=clean(m.get("nom")))   # « noreply@x.com Objet » → « Objet »
    if m["nom"] and not re.search(r"\w", m["nom"]):
        m["nom"] = ""
    obj = re.sub(r"^(TR|RE|Fwd?|TR ?:|RE ?:)\s*:\s*", "", m.get("objet", ""), flags=re.I).strip()
    if m.get("nom") and obj.startswith(m["nom"]):
        obj = obj[len(m["nom"]):].strip()
    txt = (m.get("objet", "") + " " + m.get("apercu", "")).lower()
    action = bool(re.search(ACTION, txt)) or m.get("reunion")
    prio = cat[0] in ("equipe", "clients")
    return dict(m, cat=cat[0], cat_label=cat[1], icon=cat[2], color=cat[3],
                qui=who or m.get("nom") or _domain(m.get("expediteur", "")),
                initiales="".join(p[0] for p in (who or m.get("nom") or "?").split()[:2]).upper(),
                objet_net=obj, iso=w.isoformat() if w else "", action=bool(action), prio=prio)


def _domain(addr):
    """« SecurityServices_NoReply@adp.com » → « ADP »."""
    if "@" not in addr:
        return addr
    parts = addr.split("@")[1].split(".")
    base = parts[-2] if len(parts) >= 2 else parts[0]
    return base.upper() if len(base) <= 4 else base.capitalize()


def nice_day(d):
    return f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]}"


def digest(mails):
    """Résumé du jour, écrit à partir des mails classés."""
    now = dt.datetime.now()
    today = now.date()
    def is_today(m):
        return m["iso"][:10] == today.isoformat()
    t_all = [m for m in mails if is_today(m)]
    t = [m for m in t_all if not m.get("vu") and m.get("non_lu")]   # déjà lus (ici ou dans Outlook) : traités
    unread = [m for m in mails if m.get("non_lu") and not m.get("vu")]
    prio = [m for m in mails if m["prio"] and not m.get("vu") and (m.get("non_lu") or is_today(m))][:5]
    actions = [m for m in mails if m["action"] and m.get("non_lu") and not m.get("vu") and m["cat"] in ("equipe", "clients", "formation")][:5]
    parts = []
    if t:
        parts.append(f"{len(t)} mail{'s' if len(t) > 1 else ''} à voir aujourd'hui")
    elif t_all:
        parts.append(f"Tout est traité pour aujourd'hui ✅ ({len(t_all)} mail{'s' if len(t_all) > 1 else ''} reçu{'s' if len(t_all) > 1 else ''})")
    else:
        parts.append("Aucun nouveau mail aujourd'hui")
    if unread:
        parts.append(f"{len(unread)} non lu{'s' if len(unread) > 1 else ''} au total")
    by = {}
    for m in t:
        by.setdefault(m["cat_label"], 0)
        by[m["cat_label"]] += 1
    lines = []
    for m in prio:
        lines.append({"id": m["id"], "qui": m["qui"], "objet": m["objet_net"], "color": m["color"], "icon": m["icon"]})
    return {"titre": " · ".join(parts), "repartition": by, "prioritaires": lines,
            "a_faire": [{"id": m["id"], "qui": m["qui"], "objet": m["objet_net"]} for m in actions],
            "jour": nice_day(today)}


def categories():
    return [{"key": k, "label": l, "icon": i, "color": c} for k, l, i, c in
            [CAT_EQUIPE[:4]] + [c[:4] for c in CATS] + [CAT_AUTRES[:4]]]


# ---------------------------------------------------------------- paie, heures par activité, avis clients
_PAIE = {"t": 0, "data": None, "err": ""}
PAUSES = r"pause|déjeuner|dejeuner|repas"


def fetch_paie(key):
    """Bulletins + pointages + planning de tous les jours relevés (cache 10 min)."""
    with _LOCK:
        if _PAIE["data"] is not None and time.time() - _PAIE["t"] < 600:
            return _PAIE["data"], _PAIE["err"]
        if not key:
            return None, "Clé de partage avec Tessplanning manquante"
        try:
            r = urllib.request.Request(PLANNING_URL.replace("/interne/view", "/interne/paie"), headers={"X-Tesswork-Key": key})
            with urllib.request.urlopen(r, timeout=20) as resp:
                data = json.loads(resp.read().decode())
            _PAIE.update(t=time.time(), data=data, err="")
        except Exception as e:
            _PAIE.update(t=time.time() - 540, err="Paie indisponible : " + str(e))
        return _PAIE["data"], _PAIE["err"]


def slot_parts(s):
    """« 11:00-12:30 Nomadis » → (minutes, « Nomadis »)."""
    m = re.match(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})\s*(.*)", s or "")
    if not m:
        return 0, (s or "").strip()
    a = int(m.group(1)) * 60 + int(m.group(2))
    z = int(m.group(3)) * 60 + int(m.group(4))
    return max(0, z - a), m.group(5).strip() or "Sans nom"


def activity_hours(days):
    """Minutes par activité, par semaine (lundi) et par mois, à partir des jours de planning."""
    weeks, months = {}, {}
    for k, slots in (days or {}).items():
        try:
            d = dt.date.fromisoformat(k)
        except ValueError:
            continue
        wk = (d - dt.timedelta(days=d.weekday())).isoformat()
        mo = k[:7]
        for s in slots or []:
            mins, lab = slot_parts(s)
            if not mins:
                continue
            for bucket, key in ((weeks, wk), (months, mo)):
                b = bucket.setdefault(key, {"par_activite": {}, "travail": 0, "pauses": 0})
                b["par_activite"][lab] = b["par_activite"].get(lab, 0) + mins
                if re.search(PAUSES, lab, re.I):
                    b["pauses"] += mins
                else:
                    b["travail"] += mins
    return ({"semaines": dict(sorted(weeks.items(), reverse=True)), "mois": dict(sorted(months.items(), reverse=True))})


AVIS_RX = re.compile(r"avis avec (\d) étoile", re.I)


def is_avis(m):
    return bool(AVIS_RX.search(m.get("objet", "")))


def parse_avis(text):
    """Note + commentaire du client dans un mail « La voix du client »."""
    out = {}
    n = re.search(r"note globale de (\d)", text) or AVIS_RX.search(text)
    if n:
        out["etoiles"] = int(n.group(1))
    body = text.split("note globale", 1)[-1]
    body = body.split("\n", 1)[1] if "\n" in body else body
    com = body.split("Type de contact", 1)[0]
    lines = [l.strip() for l in com.splitlines() if l.strip()]
    titre = ""
    if lines and lines[0].startswith("-"):
        titre = lines.pop(0).lstrip("- ").strip()
    out["titre"] = titre
    out["commentaire"] = " ".join(lines).strip()
    for key, rx in (("visite", r"Date de visite\s*:\s*(\S+)"), ("boutique", r"Boutique\s*:\s*(.+)"), ("contact", r"Type de contact\s*:\s*(.+)")):
        x = re.search(rx, text)
        if x:
            out[key] = x.group(1).strip()
    return out


# ---------------------------------------------------------------- mails ignorés et dates à retenir
IGNORE = [r"questionnaire de satisfaction hl[bd]", r"questionnaire-hl[bd]", r"questionnaire\.hotline",   # enquêtes HLB / HLD
          r"code pour r[ée]initialiser votre mot de passe adp"]                                           # codes ADP : inutiles et sensibles


def ignored(m):
    if m.get("dossier") == "Autres":            # dossier « Autres » d'Outlook : ignoré
        return True
    blob = " ".join([m.get("expediteur", ""), m.get("objet", "")]).lower()
    return any(re.search(rx, blob) for rx in IGNORE)


MOIS_RX = "janvier|février|fevrier|mars|avril|mai|juin|juillet|août|aout|septembre|octobre|novembre|décembre|decembre"
_MOIS_N = {m: i + 1 for i, m in enumerate(["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                                             "septembre", "octobre", "novembre", "décembre"])}
_MOIS_N.update({"fevrier": 2, "aout": 8, "decembre": 12})


def wants_dates(m):
    return m.get("cat") in ("interne", "equipe", "formation") or re.search(r"communicationinterne|cse", m.get("expediteur", ""), re.I)


def extract_dates(text, ref=None):
    """Dates mentionnées dans un mail (« jusqu'au 18 décembre », « le 12/12 ») avec la phrase autour."""
    ref = ref or dt.date.today()
    out, seen = [], set()
    text = text.split("Transférer", 1)[-1]          # en-tête du mail (sa propre date) ignoré
    flat = re.sub(r"\s+", " ", text)
    pats = [(rf"\b(\d{{1,2}})(?:er)?\s+({MOIS_RX})(?:\s+(\d{{4}}))?", "mot"),
            (r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", "num")]
    for rx, kind in pats:
        for x in re.finditer(rx, flat, re.I):
            try:
                d = int(x.group(1))
                mo = _MOIS_N[x.group(2).lower()] if kind == "mot" else int(x.group(2))
                y = int(x.group(3)) if x.group(3) else ref.year
                if y < 100:
                    y += 2000
                day = dt.date(y, mo, d)
                if not x.group(3) and day < ref - dt.timedelta(days=60):
                    day = dt.date(y + 1, mo, d)
            except (ValueError, KeyError):
                continue
            if day < ref - dt.timedelta(days=1) or day > ref + dt.timedelta(days=200) or day.isoformat() in seen:
                continue
            a = max(flat.rfind(".", 0, x.start()), flat.rfind("!", 0, x.start()), flat.rfind("\n", 0, x.start())) + 1
            z = min([i for i in (flat.find(".", x.end()), flat.find("!", x.end())) if i != -1] or [len(flat)])
            phrase = flat[a:z + 1].strip()
            if len(phrase) > 180:
                s0 = max(0, x.start() - a - 80)
                phrase = "…" + phrase[s0:s0 + 170].strip() + "…"
            if re.search(r"Envoyé|De :|À ?:|Cc ?:|Date de visite|UTC|©|bloqués|\d{1,2}/\d{1,2}/\d{4} \d{1,2}:?\d{2}", phrase):
                continue
            words = re.findall(r"[A-Za-zÀ-ÿ']{3,}", phrase)
            letters = sum(c.isalpha() or c.isspace() for c in phrase)
            if len(words) < 4 or letters < 0.8 * len(phrase):      # texte illisible (lecture d'image ratée)
                continue
            seen.add(day.isoformat())
            out.append({"date": day.isoformat(), "texte": phrase})
    return sorted(out, key=lambda x: x["date"])[:6]


# ---------------------------------------------------------------- événement du calendrier ↔ planning Flexiplanning
SLOT_EVENT = r"réunion|reunion|formation|apple|champion|rdv|rendez|visio|teams|séminaire|seminaire|atelier|point"


def _mins(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def check_event(ev, jours, conges):
    """Dit si l'événement est bien prévu dans le planning Flexiplanning de ce jour-là."""
    k = ev["jour"]
    for c in conges or []:
        if c.get("start", "") <= k <= c.get("end", "") and not re.search(r"refus|annul|cancel", (c.get("status") or "") + (c.get("code") or ""), re.I):
            return {"etat": "conge", "detail": (c.get("kind") or "Congé") + " ce jour-là"}
    if k not in jours:
        return {"etat": "inconnu", "detail": "Planning pas encore publié pour ce jour"}
    slots = jours[k] or []
    if not slots:
        d0 = dt.date.fromisoformat(k)
        mon = d0 - dt.timedelta(days=d0.weekday())
        week = [jours.get((mon + dt.timedelta(days=i)).isoformat()) for i in range(7)]
        if not any(week):          # semaine entière vide : planning pas encore fait, pas un repos
            return {"etat": "inconnu", "detail": "Planning de cette semaine pas encore publié"}
        return {"etat": "repos", "detail": "Tu es en repos ce jour-là dans ton planning"}
    if ev.get("journee") or not ev.get("debut"):
        hit = [s for s in slots if re.search(SLOT_EVENT, s, re.I)]
        return {"etat": "ok", "detail": "Prévu : " + ", ".join(hit)} if hit else {"etat": "absent", "detail": "Rien de prévu pour cet événement dans ton planning"}
    a, z = _mins(ev["debut"]), _mins(ev["fin"] or ev["debut"])
    over = []
    for s in slots:
        mins, lab = slot_parts(s)
        x = re.match(r"(\d{1,2}:\d{2})-(\d{1,2}:\d{2})", s)
        if not x:
            continue
        sa, sz = _mins(x.group(1)), _mins(x.group(2))
        if sa < z and sz > a:
            over.append((sa, sz, lab, s))
    if not over:
        return {"etat": "absent", "detail": "Tu n'es pas planifié sur ce créneau (hors de tes horaires)"}
    good = [o for o in over if re.search(SLOT_EVENT, o[2], re.I)]
    if good and min(o[0] for o in good) <= a and max(o[1] for o in good) >= z:
        return {"etat": "ok", "detail": "Prévu au planning : " + ", ".join(o[3] for o in good)}
    if good:
        return {"etat": "partiel", "detail": "Seulement en partie au planning : " + ", ".join(o[3] for o in good)}
    return {"etat": "absent", "detail": "Au planning sur ce créneau : " + ", ".join(o[3] for o in over)}


LANCEMENT_RX = re.compile(r"lancement de (la )?semaine", re.I)


def clean_body(text):
    """Texte utile d'un mail : sans l'en-tête, sans la signature, sans la copie en double."""
    t = text.split("Transférer", 1)[0]
    parts = re.split(r"\n\s*\n", t)
    keep, started = [], False
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if not started and re.search(r"^(Hello|Bonjour|Salut|Coucou|Hey)|^[A-ZÉ].{40,}", p):
            started = True
        if started:
            if re.search(r"Coach des ventes|IOBSP|@generaledetelephone|^\d{10}$|rue de la fuie", p, re.I):
                break
            keep.append(re.sub(r"\s+", " ", p))
    return "\n".join(keep[:15])


def pdf_points(text, n=18):
    """Lignes marquantes d'un PDF (offres, prix, dates)."""
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines()]
    lines = [l for l in lines if 4 <= len(l) <= 160]
    rank = [l for l in lines if re.search(r"€|%|offert|offre|remise|prix|jusqu|du \d|\d{1,2}/\d{1,2}|forfait|mois|Go|iPhone|Samsung|Livebox|fibre|accessoire", l, re.I)]
    seen, out = set(), []
    for l in rank + lines:
        if l.lower() not in seen:
            seen.add(l.lower())
            out.append(l)
        if len(out) >= n:
            break
    return out


# ---------- planning de l'équipe ----------
_TEAM = {}
OFF_RX = re.compile(r"pause|d[ée]jeuner|\bd[ée]j\b|repos|absen|cong[ée]|maladie|\bcp\b|rtt|r[ée]cup|f[ée]ri[ée]", re.I)


def fetch_team(key, day, max_age=1800):
    """Planning équipe d'un jour depuis Tessplanning (cache 30 min)."""
    hit = _TEAM.get(day)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    if not key:
        return {"ok": False, "error": "Clé de partage avec Tessplanning manquante"}
    try:
        r = urllib.request.Request(PLANNING_URL.replace("/interne/view", "/interne/team?day=" + day), headers={"X-Tesswork-Key": key})
        with urllib.request.urlopen(r, timeout=60) as resp:
            data = json.loads(resp.read().decode())
    except Exception as e:
        data = {"ok": False, "error": "Planning équipe indisponible : " + str(e)}
    if data.get("ok"):
        if len(_TEAM) > 40:
            _TEAM.clear()
        _TEAM[day] = (time.time(), data)
    return data


def _hm(t):
    try:
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def binomes(team):
    """Qui ouvre et qui ferme avec Thomas ce jour-là."""
    if not team or not team.get("ok"):
        return None
    pers = {}
    for e in team.get("events") or []:
        if OFF_RX.search(e.get("label") or ""):
            continue
        a, z = _hm(e.get("start")), _hm(e.get("end") or e.get("start"))
        if a is None:
            continue
        p = pers.setdefault(e.get("resourceId"), [a, z or a])
        p[0], p[1] = min(p[0], a), max(p[1], z or a)
    names = {r["id"]: r["title"] for r in team.get("resources") or []}
    me = next((rid for rid, t in names.items() if re.search(r"tesson", t, re.I)), None)
    if not me or me not in pers or not pers:
        return {"travaille": False}
    a, z = pers[me]
    first, last = min(p[0] for p in pers.values()), max(p[1] for p in pers.values())
    fmt = lambda m: "%02d:%02d" % divmod(m, 60)
    def nom(rid):                     # « NOM Prénom » → « Prénom »
        mots = re.sub(r"\s+", " ", names.get(rid, "?")).strip().split(" ")
        pre = [m for m in mots if not (m.isupper() and len(m) > 1)]
        return " ".join(pre or mots[-1:]).title()
    out = {"travaille": True, "debut": fmt(a), "fin": fmt(z)}
    # Les tâches d'ouverture/fermeture (30 min) peuvent dépasser l'heure de Thomas :
    # on garde une marge de 30 min.
    if a <= first + 30:
        out["ouvre"] = sorted(nom(r) for r, p in pers.items() if r != me and p[0] <= a)
    if z >= last - 30:
        out["ferme"] = sorted(nom(r) for r, p in pers.items() if r != me and p[1] >= z)
    return out


def _union(iv):
    out = []
    for a, z in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], z)
        else:
            out.append([a, z])
    return out


def minutes_jour(team):
    """Minutes travaillées par personne un jour donné (créneaux de travail, pauses et absences retirées)."""
    if not team or not team.get("ok"):
        return None
    names = {r["id"]: re.sub(r"\s+", " ", r.get("title") or "").strip() for r in team.get("resources") or []}
    trav, off = {}, {}
    for e in team.get("events") or []:
        a, z = _hm(e.get("start")), _hm(e.get("end") or "")
        if a is None or z is None or z <= a:
            continue
        (off if OFF_RX.search(e.get("label") or "") else trav).setdefault(e.get("resourceId"), []).append((a, z))
    out = {}
    for rid, iv in trav.items():
        w = _union(iv)
        tot = sum(z - a for a, z in w)
        for a, z in _union(off.get(rid, [])):
            for x, y in w:
                tot -= max(0, min(z, y) - max(a, x))
        if tot > 0 and names.get(rid):
            out[names[rid]] = tot
    return out
