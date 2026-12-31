"""Navigateur Chromium invisible qui garde la session Outlook (boîte pro) ouverte.

Un seul fil (thread) pilote le navigateur ; les autres parties de l'appli lui envoient
des demandes (capture d'écran, clic, frappe, relevé de la boîte, lecture d'un mail).
Lecture seule : l'appli n'envoie, ne déplace et ne supprime jamais rien. Quand un mail
non lu est ouvert pour en lire le texte, il est remis en « non lu » juste après.
"""
import datetime
import json
import os
import queue
import urllib.parse
import re
import sys
import threading
import time

DATA = "/data" if os.path.isdir("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
PROFILE = os.path.join(DATA, "profil-navigateur")
MAIL_URL = "https://outlook.cloud.microsoft/mail/"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
LIST = "[role=listbox] [role=option][data-convid]"
TIME_RE = re.compile(r"^(?:(?:lun|mar|mer|jeu|ven|sam|dim)\.?\s+)?(?:\d{1,2}:\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?:\s+\d{1,2}:\d{2})?$", re.I)

EXTRACT_JS = """() => [...document.querySelectorAll('%s')].map(e => ({
  id: e.getAttribute('data-convid'),
  label: e.getAttribute('aria-label') || '',
  titles: [...e.querySelectorAll('span[title]')].map(s => s.getAttribute('title') || ''),
  lines: e.innerText.split('\\n').map(s => s.trim()).filter(Boolean)
}))""" % LIST

SCROLL_JS = """(top) => {
  const lb = document.querySelector('[role=listbox]');
  let el = lb;
  while (el && !(el.scrollHeight > el.clientHeight + 5 && /(auto|scroll)/.test(getComputedStyle(el).overflowY))) el = el.parentElement;
  if (!el) return false;
  if (top) { el.scrollTop = 0; return true; }
  const before = el.scrollTop;
  el.scrollTop = before + el.clientHeight * 0.8;
  return el.scrollTop > before;
}"""


def log(*a):
    print("[Outlook]", *a, file=sys.stderr, flush=True)


class NeedLogin(Exception):
    pass


def parse_item(raw, folder):
    titles = [t for t in raw["titles"] if t]
    date = next((t for t in titles if re.search(r"\d{1,2}/\d{1,2}/\d{4}", t)), "")
    sender = next((t for t in titles if t != date), "")
    # retire les icônes d'Outlook (pièce jointe, importance…) qui arrivent comme des caractères seuls
    lines = [re.sub(r"[\ue000-\uf8ff\u25a0-\u25ff]", "", l).strip() for l in raw["lines"]]
    lines = [l for l in lines if re.search(r"\w", l)]
    while lines and len(lines[0]) <= 2:       # initiales de l'avatar
        lines.pop(0)
    name = ""
    if sender and lines and lines[0] == sender:
        lines.pop(0)
    elif not sender and lines:
        sender = lines.pop(0)
    t0 = next((i for i, l in enumerate(lines) if TIME_RE.match(l)), None)
    if "@" in sender and lines and t0 is not None and t0 >= 2 and lines[0] not in ("Promotions", "Réunion"):
        name = lines.pop(0)          # nom affiché de l'expéditeur (le titre donne l'adresse)
    t_idx = next((i for i, l in enumerate(lines) if TIME_RE.match(l)), None)
    if t_idx is None:
        subject, preview = (lines[0] if lines else ""), " ".join(lines[1:])
    else:
        subject = " ".join(l for l in lines[:t_idx] if l not in ("Promotions", "Réunion"))
        preview = " ".join(lines[t_idx + 1:])
    if re.match(r"Nous ne pouvons pas obtenir", preview):
        preview = ""
        if not date:
            date = lines[t_idx]
    return {
        "id": raw["id"],
        "dossier": folder,
        "expediteur": sender,
        "nom": name,
        "reunion": "Réunion" in raw["lines"][:4],
        "objet": subject,
        "date": date,
        "apercu": preview[:400],
        "non_lu": raw["label"].startswith("Non lu"),
        "pj": "pièces jointes" in raw["label"] or "pièce jointe" in raw["label"],
    }


# ---------------------------------------------------------------- connexion Google (avis) gardée d'un démarrage à l'autre
GOOGLE_SESSION = os.path.join(DATA, "google-session.json")   # reste sur le mini PC, lisible par l'appli seule


def _google_cookies(ctx):
    return [c for c in ctx.cookies() if re.search(r"(^|\.)google\.(com|fr)$", c.get("domain", ""))]


def google_sauver(ctx):
    try:
        L = _google_cookies(ctx)
        if not any(c["name"] == "SID" for c in L):   # pas connecté : on ne remplace pas la dernière bonne copie
            return False
        tmp = GOOGLE_SESSION + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(L, f)
        os.replace(tmp, GOOGLE_SESSION)
        return True
    except Exception as e:
        log("connexion Google, sauvegarde :", e)
        return False


def _google_copie():
    try:
        with open(GOOGLE_SESSION) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _google_remettre(ctx, tout=False):
    """Remet les cookies Google de la copie : ceux qui manquent, ou tous. Rend leurs noms (jamais leur contenu)."""
    cle = lambda c: (c["name"], c.get("domain"), c.get("path"))
    la, noms = {cle(c) for c in _google_cookies(ctx)}, []
    for c in _google_copie():
        if not tout and cle(c) in la:
            continue
        try:
            ctx.add_cookies([c])
            noms.append(c["name"] + ("" if c.get("expires", -1) > 0 else " (session)"))
        except Exception as e:
            log("connexion Google,", c["name"], ":", str(e)[:80])
    return noms


def google_reprendre(ctx):
    """Au démarrage : ce que le navigateur a perdu de la connexion Google est remis depuis la copie. Google reste libre de la refuser."""
    try:
        n = len(_google_cookies(ctx))
        noms = _google_remettre(ctx)
        log("connexion Google au démarrage : %d éléments gardés, %d remis %s" % (n, len(noms), ", ".join(sorted(set(noms)))))
    except Exception as e:
        log("connexion Google, reprise :", e)


def google_oublier():
    try:
        os.remove(GOOGLE_SESSION)
    except OSError:
        pass


class Browser(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.page = None
        self.ready = threading.Event()
        self.error = ""

    # ------------------------------------------------------------ appel depuis les autres fils
    def call(self, fn, *args, timeout=150):
        done = threading.Event()
        box = {}
        self.q.put((fn, args, done, box))
        if not done.wait(timeout):
            raise TimeoutError("Le navigateur met trop de temps à répondre")
        if "err" in box:
            raise box["err"]
        return box.get("res")

    def run(self):
        from playwright.sync_api import sync_playwright
        os.makedirs(PROFILE, exist_ok=True)
        for f in ("SingletonLock", "SingletonCookie", "SingletonSocket"):   # restes d'un arrêt brutal
            try:
                os.remove(os.path.join(PROFILE, f))
            except OSError:
                pass
        try:
            with sync_playwright() as p:
                exe = "/usr/bin/chromium" if os.path.exists("/usr/bin/chromium") else None
                ctx = p.chromium.launch_persistent_context(
                    PROFILE, executable_path=exe, headless=True, user_agent=UA,
                    locale="fr-FR", timezone_id="Europe/Paris", viewport={"width": 1280, "height": 800},
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled",
                          "--allow-browser-signin=false"])   # sinon Chromium déconnecte les comptes Google à chaque démarrage
                google_reprendre(ctx)
                self.page = ctx.pages[0] if ctx.pages else ctx.new_page()
                # pas de clé d'accès possible ici (elle est sur l'iPhone) : la demande échoue tout de
                # suite, comme si on avait cliqué « Annuler », et Microsoft propose une autre méthode
                ctx.add_init_script("""(() => { if (!navigator.credentials) return;
                  const no = () => Promise.reject(new DOMException('Annulé', 'NotAllowedError'));
                  navigator.credentials.get = no; navigator.credentials.create = no;
                  if (window.PublicKeyCredential) PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable = () => Promise.resolve(false);
                })();""")
                ctx.set_default_timeout(20000)
                try:
                    self.page.goto(MAIL_URL, wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log("ouverture :", e)
                self.ready.set()
                while True:
                    fn, args, done, box = self.q.get()
                    try:
                        box["res"] = fn(self.page, *args)
                    except Exception as e:
                        box["err"] = e
                    done.set()
        except Exception as e:
            self.error = str(e)
            log("navigateur arrêté :", e)
            self.ready.set()


# ---------------------------------------------------------------- actions (exécutées dans le fil du navigateur)
def screenshot(page):
    return page.screenshot(type="jpeg", quality=70)


def click(page, x, y):
    page.mouse.click(x, y)


def type_text(page, text):
    page.keyboard.type(text, delay=40)


def press(page, key):
    page.keyboard.press(key)


def goto_mail(page):
    page.goto(MAIL_URL, wait_until="domcontentloaded", timeout=60000)


def fermer(page):
    """Arrêt propre : Chromium enregistre toutes ses connexions (Google, Microsoft…) avant de se fermer."""
    if os.path.exists(GOOGLE_SESSION):   # seulement si la connexion était bonne au dernier contrôle
        google_sauver(page.context)
    page.context.close()


def google_garder(page):
    """Entretient la connexion Google (avis) : courte visite dans un onglet à part. Vrai si le compte est toujours connecté."""
    gp = page.context.new_page()
    try:
        def ouvrir():
            gp.goto("https://www.google.com/maps?hl=fr", wait_until="domcontentloaded", timeout=60000)
            gp.wait_for_timeout(8000)
            return bool(gp.locator('a[href*="accounts.google.com/ServiceLogin"]').count())
        dehors = ouvrir()
        if dehors and _google_copie():   # un essai avec la copie complète avant de conclure
            _google_remettre(page.context, True)
            dehors = ouvrir()
            log("connexion Google : copie complète remise,", "refusée" if dehors else "acceptée")
        if dehors:
            log("connexion Google, éléments présents :", ", ".join(sorted({c["name"] for c in _google_cookies(page.context)})))
            google_oublier()   # Google a refusé cette connexion : la copie ne sert plus
            return False
        if gp.locator('a[href*="accounts.google.com/SignOutOptions"]').count():
            google_sauver(page.context)
            return True
        raise RuntimeError("page Google illisible")   # ni connecté ni déconnecté : on ne conclut rien
    finally:
        try:
            gp.close()
        except Exception:
            pass


def goto_google(page):
    page.goto("https://accounts.google.com/ServiceLogin?hl=fr&continue=https%3A%2F%2Fwww.google.com%2Fmaps%3Fhl%3Dfr", wait_until="domcontentloaded", timeout=60000)


def state(page):
    url = page.url
    try:
        ok = page.locator(LIST).count() > 0 or page.locator("[role=listbox]").count() > 0
    except Exception:
        ok = False
    return {"url": url, "connecte": bool(ok and "outlook" in url)}


def _open_inbox(page):
    if "outlook" not in page.url or "/mail" not in page.url:
        page.goto(MAIL_URL + "inbox", wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector(LIST, timeout=40000)
    except Exception:
        if "login" in page.url or "microsoftonline" in page.url or not page.locator("[role=listbox]").count():
            raise NeedLogin("Session Outlook fermée : reconnecte-toi depuis l'appli Mail pro")
        raise


def _folder_tabs(page):
    tabs = []
    for name in ("Prioritaire",):               # le dossier « Autres » est ignoré
        loc = page.get_by_role("tab", name=re.compile("^" + name, re.I))
        if loc.count():
            tabs.append((name, loc.first))
    return tabs or [("Boîte de réception", None)]


def collect(page, max_items=60):
    """Relève la liste des derniers mails (sans les ouvrir : rien n'est marqué comme lu)."""
    _open_inbox(page)
    out = {}
    for folder, tab in _folder_tabs(page):
        if tab is not None:
            tab.click()
            page.wait_for_timeout(2500)
        page.evaluate(SCROLL_JS, True)
        page.wait_for_timeout(800)
        found = 0
        for _ in range(12):
            for raw in page.evaluate(EXTRACT_JS):
                if raw["id"] and raw["id"] not in out:
                    out[raw["id"]] = parse_item(raw, folder)
                    found += 1
            if found >= max_items or not page.evaluate(SCROLL_JS, False):
                break
            page.wait_for_timeout(900)
    # revenir sur « Prioritaire » en haut de liste
    tabs = _folder_tabs(page)
    if tabs[0][1] is not None:
        tabs[0][1].click()
    page.evaluate(SCROLL_JS, True)
    return list(out.values())


def read(page, conv_id, folder):
    """Ouvre un mail pour en lire le texte, puis le remet en non lu s'il l'était."""
    _open_inbox(page)
    for name, tab in _folder_tabs(page):
        if tab is not None and name == folder:
            tab.click()
            page.wait_for_timeout(2000)
    page.evaluate(SCROLL_JS, True)
    page.wait_for_timeout(600)
    sel = '[role=listbox] [role=option][data-convid="%s"]' % conv_id.replace('"', "")
    item = page.locator(sel)
    for _ in range(15):
        if item.count():
            break
        if not page.evaluate(SCROLL_JS, False):
            break
        page.wait_for_timeout(800)
    if not item.count():
        raise RuntimeError("Mail introuvable dans la boîte (peut-être déplacé ou trop ancien)")
    was_unread = (item.first.get_attribute("aria-label") or "").startswith("Non lu")
    item.first.click()
    body = None
    for s in ('[aria-label="Corps du message"]', "div[role=document]", '[aria-label="Volet de lecture"]', "[role=main]"):
        try:
            page.wait_for_selector(s, timeout=8000)
            body = page.locator(s).first
            break
        except Exception:
            continue
    page.wait_for_timeout(3000)
    pane = page.locator('[aria-label="Volet de lecture"]')
    target = pane.first if pane.count() else body
    text = target.inner_text(timeout=10000) if target else ""
    # textes cachés dans les images (newsletters) : texte alternatif, puis lecture de l'image (OCR)
    try:
        alts = target.evaluate("e => [...e.querySelectorAll('img[alt]')].map(i => i.alt.trim()).filter(a => a.length > 3).join('\\n')") if target else ""
        if alts:
            text += "\n" + alts
    except Exception:
        pass
    core = text.split("Transférer", 1)[-1]
    if len(core.strip()) < 200 and target:
        # images bloquées par Outlook : les afficher (pour ce mail seulement), puis lire le corps du message
        try:
            show = page.get_by_text(re.compile(r"Afficher (le contenu bloqué|les images)|Show blocked content", re.I))
            if show.count():
                show.first.click()
                page.wait_for_timeout(4000)
        except Exception:
            pass
        try:
            bodyel = page.locator('[aria-label="Corps du message"]')
            text += "\n" + _ocr(bodyel.first if bodyel.count() else target)
        except Exception as e:
            log("lecture de l'image impossible :", e)
    if was_unread:
        _mark_unread(page, item.first)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:30000]


def _vis(page, sel):
    loc = page.locator(sel)
    for i in range(loc.count()):
        try:
            if loc.nth(i).is_visible():
                return loc.nth(i)
        except Exception:
            pass
    return None


def auto_login(page, email, password, notify, done=None, titre="Connexion Outlook pro"):
    """Connexion Microsoft automatique avec l'e-mail et le mot de passe des réglages.
    Pour la validation sur le téléphone, envoie une notification (avec le nombre à taper
    dans Authenticator s'il y en a un) et attend jusqu'à 3 minutes.
    done : fonction qui dit si la connexion est terminée (par défaut : Outlook ouvert)."""
    if done is None and ("outlook" not in page.url or "login" in page.url):
        page.goto(MAIL_URL, wait_until="domcontentloaded", timeout=60000)
    _n = notify
    notify = lambda t, m: _n(titre, m)
    notified = ""
    for step in range(90):
        try:
            page.wait_for_timeout(2000)
        except Exception:
            if done is not None:          # la fenêtre de connexion s'est fermée : c'est fini
                log(titre, ": fenêtre fermée")
                return True
            raise
        url = page.url
        if done is not None:
            if done():
                log(titre, ": connecté")
                return True
        elif "outlook" in url and "login" not in url and page.locator("[role=listbox]").count():
            log("connecté")
            return True
        # choix du compte déjà connu
        tile = _vis(page, "[data-test-id='%s'], div[role=listitem]:has-text('%s')" % (email, email))
        if tile and not _vis(page, "input[type=password]"):
            tile.click()
            continue
        f = _vis(page, "input[type=email], input[name=loginfmt]")
        if f and not f.input_value():
            f.fill(email)
            b = _vis(page, "#idSIButton9, input[type=submit], button[type=submit]")
            b.click() if b else page.keyboard.press("Enter")
            log("e-mail saisi")
            continue
        pw = _vis(page, "input[type=password]")
        if pw and not pw.input_value():
            if not password:
                o = page.get_by_text(re.compile(r"autres? (façons?|manières?|méthodes?)|Other ways|Sign in another way|Approuver une demande|application Microsoft Authenticator", re.I))
                o = next((o.nth(i) for i in range(o.count()) if o.nth(i).is_visible()), None)
                if o:
                    o.click()
                    continue
                raise NeedLogin("Microsoft demande le mot de passe : ajoute-le dans les réglages de l'appli")
            pw.fill(password)
            b = _vis(page, "#idSIButton9, input[type=submit], button[type=submit], #submitButton")
            b.click() if b else page.keyboard.press("Enter")
            log("mot de passe saisi")
            continue
        txt = ""
        try:
            txt = page.locator("body").inner_text(timeout=3000)
        except Exception:
            pass
        # clé d'accès (passkey) impossible sur le mini PC : choisir une autre méthode
        meth = None
        for rx in () if _vis(page, "input[type=password]") else (r"Approuver une demande|Approve a request|application Microsoft Authenticator",
                   (r"^(Utiliser (votre|mon) )?mot de passe|^(Use (your|my) )?password") if password else None):
            if rx:
                loc = page.get_by_role("button", name=re.compile(rx, re.I)).or_(page.get_by_role("link", name=re.compile(rx, re.I))).or_(page.locator("div[role=button]", has_text=re.compile(rx, re.I)))
                meth = next((loc.nth(i) for i in range(loc.count()) if loc.nth(i).is_visible()), None)
                if meth:
                    break
        if meth and not _vis(page, "#idRichContext_DisplaySign, .displaySign"):
            meth.click()
            log("méthode choisie :", meth.inner_text()[:60] if meth else "")
            continue
        other = page.get_by_text(re.compile(r"autres? (façons?|manières?|méthodes?)|Sign in another way|Other ways|Je ne peux pas utiliser|I can't use", re.I))
        o = next((other.nth(i) for i in range(other.count()) if other.nth(i).is_visible()), None)
        if o and not _vis(page, "#idRichContext_DisplaySign, .displaySign, input[type=password]"):
            o.click()
            log("autre méthode de connexion demandée")
            continue
        if re.search(r"mot de passe (est )?incorrect|password is incorrect", txt, re.I):
            raise NeedLogin("Microsoft refuse le mot de passe enregistré dans les réglages")
        # « Rester connecté ? »
        if re.search(r"Rester connecté|Stay signed in", txt, re.I):
            cb = _vis(page, "#KmsiCheckboxField, input[name=DontShowAgain]")
            if cb:
                try:
                    cb.check()
                except Exception:
                    pass
            b = _vis(page, "#idSIButton9, button:has-text('Oui'), input[value=Oui]")
            if b:
                b.click()
                continue
        # validation sur le téléphone
        num = _vis(page, "#idRichContext_DisplaySign, .displaySign")
        if num:
            n = num.inner_text().strip()
            if notified != n:
                notify("Connexion Outlook pro", "Tape %s dans Microsoft Authenticator pour valider la connexion de MyStore." % n)
                notified = n
            continue
        if re.search(r"Authenticator|approuver|Approve sign in|demande de connexion", txt, re.I) and not notified:
            notify("Connexion Outlook pro", "Valide la demande de connexion dans Microsoft Authenticator (MyStore).")
            notified = "push"
            continue
        if _vis(page, "input[name=otc], input[autocomplete=one-time-code]") and notified != "code":
            notify("Connexion Outlook pro", "Microsoft demande un code : ouvre « Mail pro » dans Home Assistant pour le taper.")
            notified = "code"
            raise NeedLogin("Microsoft demande un code : tape-le depuis l'écran de connexion de l'appli Mail pro")
    raise NeedLogin("Connexion automatique non terminée : ouvre l'écran de connexion de l'appli Mail pro")


def _ocr(target):
    """Lit le texte d'un mail fait d'images (capture du volet de lecture + Tesseract)."""
    import subprocess
    import tempfile
    target.evaluate("e => e.scrollTop = 0")
    path = tempfile.mktemp(suffix=".png")
    try:
        page = target.page
        page.set_viewport_size({"width": 1280, "height": 2400})     # tout le mail visible d'un coup
        page.wait_for_timeout(1500)
        target.screenshot(path=path, timeout=20000)
        page.set_viewport_size({"width": 1280, "height": 800})
        r = subprocess.run(["tesseract", path, "-", "-l", "fra", "--psm", "4"], capture_output=True, text=True, timeout=90)
        return r.stdout
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _pdf_text(path):
    try:
        from pypdf import PdfReader
        out = []
        for pg in PdfReader(path).pages[:12]:
            out.append(pg.extract_text() or "")
        return re.sub(r"[ \t]+", " ", "\n".join(out)).strip()
    except Exception as e:
        return "(pièce jointe illisible : %s)" % e


def read_attachments(page, conv_id, folder, max_files=2):
    """Ouvre un mail, télécharge ses PDF joints en mémoire (fichier temporaire supprimé aussitôt) et en lit le texte."""
    import tempfile
    _open_inbox(page)
    page.evaluate(SCROLL_JS, True)
    page.wait_for_timeout(600)
    item = page.locator('[role=listbox] [role=option][data-convid="%s"]' % conv_id.replace('"', ""))
    for _ in range(15):
        if item.count() or not page.evaluate(SCROLL_JS, False):
            break
        page.wait_for_timeout(800)
    if not item.count():
        raise RuntimeError("Mail introuvable")
    was_unread = (item.first.get_attribute("aria-label") or "").startswith("Non lu")
    item.first.click()
    page.wait_for_timeout(3500)
    out = []
    cards = page.locator('[aria-label="Volet de lecture"] [role=option], [aria-label="Volet de lecture"] [role=listitem], [aria-label="Volet de lecture"] [title$=".pdf"]')
    names = []
    for i in range(cards.count()):
        t = (cards.nth(i).get_attribute("title") or cards.nth(i).inner_text() or "").strip()
        m = re.search(r"[^\n]*\.pdf", t, re.I)
        if m and m.group(0).strip() not in names:
            names.append(m.group(0).strip())
    for name in names[:max_files]:
        path = tempfile.mktemp(suffix=".pdf")
        try:
            card = page.locator('[aria-label="Volet de lecture"]').get_by_text(name, exact=False).first
            card.click(button="right")
            page.wait_for_timeout(800)
            dl_item = page.get_by_role("menuitem", name=re.compile(r"Télécharger|Download", re.I))
            with page.expect_download(timeout=30000) as dl:
                dl_item.first.click()
            dl.value.save_as(path)
            out.append({"nom": name, "texte": _pdf_text(path)[:6000]})
        except Exception as e:
            log("pièce jointe", name, ":", e)
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    if was_unread:
        _mark_unread(page, item.first)
    return out


def mark_read(page, conv_id, folder):
    """Marque un mail comme lu dans Outlook (demandé par Thomas depuis l'appli)."""
    _open_inbox(page)
    for name, tab in _folder_tabs(page):
        if tab is not None and name == folder:
            tab.click()
            page.wait_for_timeout(2000)
    page.evaluate(SCROLL_JS, True)
    page.wait_for_timeout(600)
    item = page.locator('[role=listbox] [role=option][data-convid="%s"]' % conv_id.replace('"', ""))
    for _ in range(15):
        if item.count() or not page.evaluate(SCROLL_JS, False):
            break
        page.wait_for_timeout(800)
    if not item.count():
        raise RuntimeError("Mail introuvable dans la boîte")
    if not (item.first.get_attribute("aria-label") or "").startswith("Non lu"):
        return True
    item.first.click(button="right")
    mi = page.get_by_role("menuitem", name=re.compile(r"^Marquer comme lu", re.I))
    mi.first.wait_for(timeout=5000)
    mi.first.click()
    page.wait_for_timeout(800)
    return True


def _mark_unread(page, item):
    try:
        item.click(button="right")
        mi = page.get_by_role("menuitem", name=re.compile("non lu", re.I))
        mi.first.wait_for(timeout=5000)
        mi.first.click()
        return
    except Exception:
        page.keyboard.press("Escape")
    try:
        page.keyboard.press("Control+U")
    except Exception as e:
        log("remise en non lu impossible :", e)


# ---------------------------------------------------------------- calendrier pro (lecture seule)
CAL_URL = "https://outlook.cloud.microsoft/calendar/view/month"
_MOIS = {m: i + 1 for i, m in enumerate(["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
                                           "septembre", "octobre", "novembre", "décembre"])}


def _parse_event(label):
    m = re.search(r"(\d{1,2}) (" + "|".join(_MOIS) + r") (\d{4})", label, re.I)
    if not m:
        return None
    day = "%04d-%02d-%02d" % (int(m.group(3)), _MOIS[m.group(2).lower()], int(m.group(1)))
    t = re.search(r"(\d{1,2}:\d{2}) à (\d{1,2}:\d{2})", label)
    parts = [p.strip() for p in label.split(",")]
    org = next((p[4:] for p in parts if p.startswith("Par ")), "")
    title = parts[0]
    extra = [p for p in parts[1:] if p and not re.search(r"\d{1,2}:\d{2}|\d{4}$|^Par |^(Busy|Free|Tentative|Occupé|Libre|Provisoire|Absent)|périodique|Toute la journée|annulé", p, re.I)]
    return {"jour": day, "debut": t.group(1) if t else "", "fin": t.group(2) if t else "",
            "journee": bool(re.search(r"toute la journée|all day", label, re.I)), "titre": title,
            "organisateur": org, "lieu": ", ".join(extra[:2]), "annule": bool(re.search(r"annulé|canceled", label, re.I)),
            "periodique": "périodique" in label.lower()}


def calendar(page, months=3):
    """Événements du calendrier pro : ce mois-ci et les suivants (vue mois d'Outlook)."""
    page.goto(CAL_URL, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("[role=grid], [role=main]", timeout=40000)
    except Exception:
        if "login" in page.url or "microsoftonline" in page.url:
            raise NeedLogin("Session Outlook fermée")
    page.wait_for_timeout(4000)
    seen, out = set(), []
    js = """() => [...document.querySelectorAll('[role=button][aria-label], div[aria-label][title]')]
                 .map(e => e.getAttribute('aria-label')).filter(a => a && a.length > 20)"""
    for i in range(months):
        for lab in page.evaluate(js):
            if lab in seen:
                continue
            ev = _parse_event(lab)
            if ev:
                seen.add(lab)
                out.append(ev)
        if i < months - 1:
            nxt = page.get_by_role("button", name=re.compile(r"^(Mois suivant|Next month)", re.I))
            if not nxt.count():
                break
            nxt.first.click()
            page.wait_for_timeout(3500)
    page.goto(MAIL_URL + "inbox", wait_until="domcontentloaded", timeout=60000)
    uniq = {(e["jour"], e["debut"], e["titre"]): e for e in out}
    return sorted(uniq.values(), key=lambda e: (e["jour"], e["debut"]))


# ---------------------------------------------------------------- Teams (même compte Microsoft, onglet séparé)
TEAMS_URL = "https://teams.cloud.microsoft/"
_TEAMS = {"page": None}


def _teams_page(page):
    """Onglet Teams gardé ouvert, posé sur « Brouillons » pour ne jamais ouvrir (et marquer lue) une conversation."""
    tp = _TEAMS["page"]
    if tp is None or tp.is_closed():
        tp = page.context.new_page()
        tp.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=90000)
        _TEAMS["page"] = tp
        _TEAMS["loaded"] = time.time()
    elif time.time() - _TEAMS.get("loaded", 0) > 1800:
        # Teams web laissé ouvert longtemps finit par ne plus recevoir les nouveaux messages :
        # on recharge l'onglet toutes les 30 min au plus.
        tp.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=90000)
        _TEAMS["loaded"] = time.time()
    try:
        tp.wait_for_selector("[role=treeitem]", timeout=60000)
    except Exception:
        if "login" in tp.url or "microsoftonline" in tp.url:
            _teams_relogin(tp, tp)
            tp.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=90000)
            tp.wait_for_selector("[role=treeitem]", timeout=60000)
        else:
            raise RuntimeError("Teams ne s'est pas chargé")
    tp.wait_for_timeout(1500)
    if _teams_needs_relogin(tp):
        _teams_relogin(tp)
        tp.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=90000)
        _TEAMS["loaded"] = time.time()
        tp.wait_for_selector("[role=treeitem]", timeout=60000)
        tp.wait_for_timeout(3000)
        if _teams_needs_relogin(tp):
            raise NeedLogin("Teams demande de se reconnecter : la connexion automatique n'a pas abouti")
    _teams_neutral(tp)
    return tp


# Identifiants pour se reconnecter tout seul (remplis par server.py)
CREDS = {"email": "", "password": "", "notify": None, "last": 0}
RELOGIN_RX = re.compile(r"Vous devez vous reconnecter|need to sign in again|Sign in again", re.I)


def _teams_needs_relogin(tp):
    try:
        return bool(RELOGIN_RX.search(tp.locator("body").inner_text(timeout=5000)[:3000]))
    except Exception:
        return False


def _teams_relogin(tp, target=None):
    """Teams a perdu sa session (bandeau « Vous devez vous reconnecter ») alors que les messages
    affichés restent ceux du cache : on clique « Se connecter » et on fait la connexion Microsoft
    (validation sur le téléphone si besoin). Au plus une tentative toutes les 30 min."""
    if not CREDS["email"] or not CREDS["notify"]:
        raise NeedLogin("Teams demande de se reconnecter")
    if time.time() - CREDS["last"] < 1800:
        raise NeedLogin("Teams demande de se reconnecter (nouvelle tentative dans moins de 30 min)")
    CREDS["last"] = time.time()
    log("Teams : reconnexion")
    if target is None:
        btn = tp.get_by_role("button", name=re.compile(r"^\s*(Se connecter|Sign in)\s*$", re.I))
        if not btn.count():
            btn = tp.locator("button", has_text=re.compile(r"^\s*(Se connecter|Sign in)\s*$", re.I))
        if not btn.count():
            raise NeedLogin("Teams demande de se reconnecter (bouton introuvable)")
        try:
            with tp.context.expect_page(timeout=15000) as pi:
                btn.first.click()
            target = pi.value
        except Exception:
            target = tp            # pas de fenêtre : la connexion se fait dans l'onglet
    done = (lambda: target.is_closed() or (target.url.startswith("https://") and "microsoftonline" not in target.url and "login." not in target.url)) if target is not tp else \
           (lambda: "teams" in tp.url and "login" not in tp.url and tp.locator("[role=treeitem]").count() > 0)
    auto_login(target, CREDS["email"], CREDS["password"], CREDS["notify"], done=done, titre="Connexion Teams")


def _teams_neutral(tp):
    try:
        b = tp.locator("[role=treeitem][aria-level='2']", has_text=re.compile(r"^\s*Brouillons", re.I))
        if b.count():
            b.first.click()
            tp.wait_for_timeout(800)
    except Exception:
        pass


TEAMS_JS = """() => { let sec = ''; const out = [];
  for (const e of document.querySelectorAll('[role=treeitem]')) {
    const parts = e.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
    if (e.getAttribute('aria-level') === '1') { sec = parts[0] || ''; continue; }
    if (/Vues rapides/i.test(sec)) continue;
    const unread = parts[0] === 'Non lu'; if (unread) parts.shift();
    const t = parts.findIndex(p => /^(\\d{1,2}:\\d{2}|\\d{1,2}\\/\\d{1,2}(\\/\\d{2,4})?|hier|lun\\.?|mar\\.?|mer\\.?|jeu\\.?|ven\\.?|sam\\.?|dim\\.?)$/i.test(p));
    out.push({section: sec, nom: parts[0] || '', heure: t > 0 ? parts[t] : '', apercu: (t > 0 ? parts.slice(t + 1) : parts.slice(1)).join(' ').replace(/\\s*Non$/, ''), non_lu: unread});
  } return out; }"""


def teams_list(page):
    tp = _teams_page(page)
    tp.wait_for_timeout(1500)
    seen, out = set(), []
    for x in tp.evaluate(TEAMS_JS):
        k = (x["nom"], x["heure"], x["apercu"][:40])
        if x["nom"] and k not in seen:
            seen.add(k)
            out.append(x)
    return out


TEAMS_MSG_JS = """() => [...document.querySelectorAll('[data-tid="chat-pane-item"]')].map(e => {
  const a = e.querySelector('[data-tid="message-author-name"]'), m = e.querySelector('[data-tid="chat-pane-message"]'), t = e.querySelector('time');
  if (!m) return null;
  return {auteur: a ? a.innerText.trim() : '', heure: t ? t.getAttribute('datetime') : '', texte: m.innerText.replace(/\\n{3,}/g, '\\n\\n').trim()};
}).filter(Boolean)"""


def teams_read(page, nom):
    """Ouvre une conversation (Teams la marque alors comme lue) et renvoie ses derniers messages, un par un."""
    tp = _teams_page(page)
    item = tp.locator("[role=treeitem][aria-level='2']", has_text=nom)
    if not item.count():
        raise RuntimeError("Conversation introuvable dans Teams")
    item.first.click()
    try:
        tp.wait_for_selector('[data-tid="chat-pane-message"]', timeout=20000)
    except Exception:
        pass
    tp.wait_for_timeout(2500)
    msgs = tp.evaluate(TEAMS_MSG_JS)
    last = ""
    for m in msgs:                      # messages groupés : auteur repris du message précédent
        if m["auteur"]:
            last = m["auteur"]
        else:
            m["auteur"] = last
    _teams_neutral(tp)
    return msgs[-15:]


def _titre_ok(hdr, titre):
    """Le titre de la conversation contient tous les mots attendus (prénom et nom) et ne désigne pas un groupe."""
    import unicodedata
    net = lambda x: re.findall(r"[a-z]+", unicodedata.normalize("NFD", x or "").encode("ascii", "ignore").decode().lower())
    H = net(hdr)
    return bool(H) and all(m in H for m in net(titre)) and "et" not in H and "," not in (hdr or "")


def _lettres(x):
    """Lettres et chiffres seulement, sans accents ni emojis : « MAGASIN 🥇📶 » → « magasin »."""
    import unicodedata
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFD", x or "").encode("ascii", "ignore").decode().lower())


TITRE_JS = "() => (document.querySelector('[data-tid=\"chat-title\"], h2') || {}).innerText || ''"


def _titre_groupe(tp):
    """Première ligne du titre de la conversation ouverte."""
    return next((l.strip() for l in (tp.evaluate(TITRE_JS) or "").split("\n") if _lettres(l)), "")


def _teams_ouvrir_groupe(tp, groupe):
    """Ouvre une conversation de groupe de la liste ; erreur si le titre affiché n'est pas exactement celui du groupe."""
    vu = ""
    for essai in range(3):
        cible = None
        for it in tp.locator("[role=treeitem][aria-level='2']").all()[:80]:
            try:
                L = [l.strip() for l in (it.inner_text(timeout=1000) or "").split("\n") if l.strip() and l.strip().lower() != "non lu"]
            except Exception:
                continue
            if L and _lettres(L[0]) == _lettres(groupe):   # le nom exact, pas un aperçu de message qui contient le mot
                cible = it
                break
        if cible is not None:
            cible.scroll_into_view_if_needed(timeout=5000)
            if essai == 1:
                cible.focus()
                tp.keyboard.press("Enter")
            else:
                cible.click()
            for _ in range(10):
                tp.wait_for_timeout(1500)
                vu = _titre_groupe(tp)
                if _lettres(vu) == _lettres(groupe):
                    return vu
        if essai < 2:
            tp.goto(TEAMS_URL, wait_until="domcontentloaded", timeout=90000)
            _TEAMS["loaded"] = time.time()
            tp.wait_for_selector("[role=treeitem][aria-level='2']", timeout=60000)
            tp.wait_for_timeout(5000)
    os.makedirs(CAP_IMG_DIR, exist_ok=True)
    tp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_6_0.png"))
    _teams_neutral(tp)
    raise RuntimeError("Teams : groupe non reconnu (« %s »), rien n'a été écrit" % vu[:60])


def teams_send(page, email, message, envoyer=True, titre=None, preuve=None, groupe=None, html=None):
    """Envoie un message Teams à une personne (appelé seulement après validation de Thomas dans l'appli).
    Vérifie que le message apparaît bien dans la conversation, sinon lève une erreur.
    titre : mots à retrouver dans le titre de la conversation, sinon rien n'est écrit ; preuve : bout de texte propre à ce message.
    groupe : nom exact d'une conversation de groupe (à la place de email) ; html : même texte, mis en forme."""
    tp = _teams_page(page)
    prenom, nom = ((email or "").split("@")[0].split(".") + [""])[:2]
    # 1) conversation privée déjà dans la liste (« Ludovic NOURRY ») : la plus fiable
    opened = bool(groupe and _teams_ouvrir_groupe(tp, groupe))
    for it in [] if titre or groupe else tp.locator("[role=treeitem][aria-level='2']").all()[:80]:   # envoi automatique : toujours le lien direct (la liste n'ouvrait pas toujours la conversation)
        try:
            t = (it.inner_text(timeout=1000) or "").lower()
        except Exception:
            continue
        first = t.replace("non lu", "").strip().split("\n")[0]
        if prenom.lower() in first and nom.lower().replace("-", " ") in first.replace("-", " ") and " et " not in first and "," not in first:
            it.click()
            opened = True
            break
    # 2) sinon lien direct vers une conversation avec cette personne
    if not opened:
        tp.goto(TEAMS_URL + "l/chat/0/0?users=" + email, wait_until="domcontentloaded", timeout=90000)
        editor = tp.locator('[role=textbox][contenteditable=true]')
        js = r"""() => { const re = /application web|ce navigateur|web app|this browser/i;
            const el = document.querySelector('#openTeamsClientInBrowser') || [...document.querySelectorAll('button, a, [role=button]')].find(e => re.test(e.textContent || ''));
            if (el) { el.click(); return true; } return false; }"""
        for _ in range(30):   # page intermédiaire « Gardez le contact… » : on choisit l'application web
            clicked = False
            for fr in tp.frames:
                try:
                    if fr.evaluate(js):
                        clicked = True
                        break
                except Exception:
                    pass
            if clicked:
                tp.wait_for_timeout(10000)
                break
            if editor.count():
                break
            tp.wait_for_timeout(1000)
    tp.wait_for_timeout(4000)
    box = tp.locator('[data-tid="ckeditor"][contenteditable=true], [role=textbox][contenteditable=true][aria-label*="message" i], [role=textbox][contenteditable=true]')
    try:
        box.first.wait_for(timeout=45000)
    except Exception:
        try:
            tp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_6_0.png"))
        except Exception:
            pass
        _teams_neutral(tp)
        raise RuntimeError("Teams : zone de saisie introuvable (capture 0_6_0.png)")
    if titre:   # envoi automatique : on n'écrit que si la conversation ouverte est bien celle de cette personne, et d'elle seule
        hdr = ""
        for _ in range(10):
            hdr = tp.evaluate("() => (document.querySelector('[data-tid=\"chat-title\"], h2') || {}).innerText || ''")
            if _titre_ok(hdr, titre):
                break
            tp.wait_for_timeout(1500)
        else:
            tp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_6_0.png"))
            _teams_neutral(tp)
            raise RuntimeError("Teams : conversation non reconnue (« %s »), rien n'a été écrit" % hdr[:60].replace("\n", " "))
    if not envoyer:   # test : la conversation s'ouvre bien, rien n'est écrit ni envoyé
        tp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_6_1.png"))
        hdr = tp.evaluate("() => (document.querySelector('[data-tid=\"chat-title\"], h2') || {}).innerText || ''")
        _teams_neutral(tp)
        return {"ok": True, "conversation": hdr[:80]}
    net = lambda x: re.sub(r"\s+", "", (x or "").replace("\u200b", "").replace("\ufeff", ""))
    probe = net(preuve or message.strip()[:25])
    dans_zone = lambda: probe in net(box.first.inner_text(timeout=5000))
    dans_conv = lambda: probe in net(" ".join(tp.eval_on_selector_all('[data-tid="chat-pane-message"]', "els => els.slice(-5).map(e => e.innerText)")))

    try:
        tp.bring_to_front()   # onglet en arrière-plan : les touches du clavier y sont perdues
    except Exception:
        pass

    def vider():
        """Efface la zone de saisie sans passer par le clavier, et vérifie qu'elle est bien vide."""
        box.first.click()
        plein = lambda: re.sub(r"[^0-9A-Za-zÀ-ÿ•]", "", box.first.evaluate("e => e.ckeditorInstance ? e.ckeditorInstance.getData().replace(/<[^>]*>/g, '').replace(/&[a-z]+;/g, '') : e.innerText"))
        box.first.evaluate("""e => { const c = e.ckeditorInstance; if (c) { c.setData(''); return; }
            e.focus(); const s = getSelection(), r = document.createRange(); r.selectNodeContents(e); s.removeAllRanges(); s.addRange(r); document.execCommand('delete'); }""")
        tp.wait_for_timeout(700)
        if plein():
            tp.keyboard.press("Control+A")
            tp.keyboard.press("Backspace")
            tp.wait_for_timeout(500)
        if plein():
            _teams_neutral(tp)
            raise RuntimeError("Teams : ancien brouillon impossible à effacer, rien n'a été envoyé")
    if preuve and dans_conv():
        _teams_neutral(tp)
        raise RuntimeError("Teams : ce message est déjà dans la conversation, il n'a pas été renvoyé")
    lines, ecrit = message.split("\n"), False
    import html as _h
    corps = "".join("<p>%s</p>" % (_h.escape(l) or "&nbsp;") for l in lines)
    if html:
        corps = html
    tp.wait_for_timeout(4000 if titre or groupe else 0)   # laisse Teams finir d'afficher la conversation
    for essai in range(3):   # Teams peut se redessiner et perdre des lettres : on relit toujours ce qui est écrit
        vider()              # vide aussi un éventuel brouillon resté dans la zone
        if essai < 2:        # collage en une fois (comme pour les briefs)
            box.first.evaluate("""(e, a) => { e.focus(); const dt = new DataTransfer(); dt.setData('text/html', a[0]); dt.setData('text/plain', a[1]);
                e.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true})); }""", [corps, message])
        else:                # sinon, frappe lettre par lettre
            for i, l in enumerate(lines):
                if l:
                    tp.keyboard.type(l, delay=25)
                if i < len(lines) - 1:
                    tp.keyboard.press("Shift+Enter")
        tp.wait_for_timeout(1500)
        mots = lambda x: re.sub(r"[^0-9A-Za-zÀ-ÿ]", "", x or "")
        ecrit = mots(box.first.inner_text(timeout=5000)) == mots(message)
        if ecrit:
            break
        tp.wait_for_timeout(3000)
    if not ecrit:
        vu = box.first.inner_text(timeout=5000)
        tp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_6_2.png"))
        vider()
        _teams_neutral(tp)
        raise RuntimeError("Teams : texte mal écrit dans la zone de saisie (lu : « %s »), effacé, rien n'a été envoyé" % re.sub(r"\s+", " ", vu)[:150])

    if groupe and _lettres(_titre_groupe(tp)) != _lettres(groupe):   # dernière vérification juste avant d'envoyer
        vider()
        _teams_neutral(tp)
        raise RuntimeError("Teams : la conversation a changé, texte effacé, rien n'a été envoyé")

    def bouton():
        b = tp.locator('button[data-tid="newMessageCommands-send"], button[data-tid="sendMessageCommands-send"], button[name="send"]')
        if not b.count():
            b = tp.locator('button[aria-label^="Envoyer ("], button[aria-label^="Send ("], button[aria-label="Envoyer"], button[aria-label="Send"]')
        b.last.click(timeout=5000)

    def touche(k):
        box.first.click()
        tp.keyboard.press("Control+End")
        tp.keyboard.press(k)
    ok, essais = False, []
    def bouton_js():
        tp.locator('button[data-tid="newMessageCommands-send"], button[data-tid="sendMessageCommands-send"], button[name="send"]').last.evaluate("b => b.click()", timeout=5000)
    for nom_essai, envoi in (("bouton", bouton), ("bouton direct", bouton_js), ("Ctrl+Entrée", lambda: touche("Control+Enter")), ("Entrée", lambda: touche("Enter"))):
        try:
            envoi()
        except Exception as e:
            essais.append(nom_essai + " : " + str(e).split("\n")[0][:60])
        for _ in range(8):
            tp.wait_for_timeout(1500)
            if dans_conv():
                ok = True
                break
        # autre façon d'envoyer seulement si le texte est encore dans la zone de saisie : il n'est donc pas parti
        if ok or not dans_zone():
            break
        essais.append(nom_essai + " sans effet")
    if essais:
        log("Teams, envoi :", " / ".join(essais))
    reste = False if ok else dans_zone()
    try:
        os.makedirs(CAP_IMG_DIR, exist_ok=True)
        tp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_6_0.png"))
    except Exception:
        pass
    if reste:   # boutons vus autour de la zone, pour comprendre le refus
        log("Teams, boutons :", tp.evaluate("() => [...document.querySelectorAll('button')].filter(b => /send|envoy/i.test((b.dataset.tid || '') + b.name + (b.getAttribute('aria-label') || ''))).map(b => [b.dataset.tid, b.name, b.getAttribute('aria-label'), b.disabled || b.getAttribute('aria-disabled')].join('|')).join(' ; ')"))
    if reste:   # resté en brouillon : on l'efface, rien n'est parti
        try:
            vider()
        finally:
            _teams_neutral(tp)
        raise RuntimeError("Teams a refusé l'envoi (%s), texte effacé, rien n'a été envoyé" % " / ".join(essais)[:150])
    _teams_neutral(tp)
    if not ok:
        raise RuntimeError("Teams n'a pas confirmé l'envoi : le message n'apparaît pas dans la conversation")
    return True


# ---------------------------------------------------------------- Cap Info (intranet SharePoint, même compte Microsoft)
CAP_BASE = "https://orangestore.sharepoint.com/Sites/Intranet/Pages/"
CAP_TABS = {1: "Le mot de …", 2: "Business", 3: "Vie du magasin", 4: "Check-list DM"}


def _cap_page(page):
    cp = page.context.new_page()
    return cp


def capinfo_list(page, n=8):
    """Dernières éditions du Cap Info : [{e, titre, date}]."""
    cp = _cap_page(page)
    try:
        cp.goto(CAP_BASE + "capinfo-archives.aspx", wait_until="domcontentloaded", timeout=90000)
        try:
            cp.wait_for_selector("li a[href*='capinfo.aspx']", state="attached", timeout=60000)
        except Exception:
            if "login" in cp.url or "microsoftonline" in cp.url:
                raise NeedLogin("L'intranet demande une connexion")
            raise
        cp.wait_for_timeout(5000)
        rows = cp.evaluate("""() => [...document.querySelectorAll("a[href*='capinfo.aspx']")].map(a => {
            const li = a.closest('li'); const m = (a.getAttribute('href') || '').match(/[?&]E=(\\d+)/);
            return {e: m ? +m[1] : null, titre: a.innerText.trim(), date: (li ? li.innerText.split(':')[0] : '').trim()}; })""")
        if not [r for r in rows if r.get("e")]:
            html = cp.content()
            rows = [{"e": int(m.group(1)), "titre": re.sub(r"<[^>]+>", "", m.group(2)).strip(), "date": ""}
                    for m in re.finditer(r"capinfo\.aspx\?E=(\d+)[^>]*>(.*?)</a>", html, re.S | re.I)]
    finally:
        cp.close()
    seen, out = set(), []
    for r in rows:
        if r["e"] and r["e"] not in seen:
            seen.add(r["e"])
            out.append(r)
    return sorted(out, key=lambda r: -r["e"])[:n]


CAP_IMG_DIR = os.path.join(DATA, "capimg")
IMG_JS = """() => { const out = []; const heads = [...document.querySelectorAll('h1,h2,h3,h4,strong,b')];
  for (const im of document.querySelectorAll('img')) {
    if ((im.naturalWidth || im.width) < 220 || (im.naturalHeight || im.height) < 120) continue;
    let t = ''; for (const h of heads) { if (h.compareDocumentPosition(im) & Node.DOCUMENT_POSITION_FOLLOWING) { const x = h.innerText.trim(); if (x.length > 3) t = x; } }
    out.push({src: im.currentSrc || im.src, alt: (im.alt || '').trim(), titre: t.slice(0, 120)}); }
  return out; }"""


def capinfo_read(page, e, images=True):
    """Texte des 4 rubriques d'une édition du Cap Info, et ses images (gardées sur le mini PC)."""
    cp = _cap_page(page)
    out, imgs = {}, []
    os.makedirs(CAP_IMG_DIR, exist_ok=True)
    try:
        for r, name in CAP_TABS.items():
            cp.goto(CAP_BASE + "capinfo.aspx?E=%d&R=%d" % (int(e), r), wait_until="domcontentloaded", timeout=90000)
            cp.wait_for_timeout(5000)
            # fait défiler pour charger les images
            for _ in range(8):
                cp.mouse.wheel(0, 2500)
                cp.wait_for_timeout(400)
            txt = cp.locator("body").inner_text(timeout=20000)
            txt = txt.split("Imprimer\nPartager", 1)[-1]
            txt = re.split(r"\nActiver le mode plus accessible", txt)[0]
            out[name] = re.sub(r"\n{3,}", "\n\n", txt).strip()[:20000]
            if images and r in (2, 3):
                for im in cp.evaluate(IMG_JS)[:30]:
                    try:
                        resp = cp.request.get(im["src"], timeout=30000)
                        body = resp.body() if resp.ok else b""
                        if len(body) < 9000:
                            continue
                        ext = ".png" if body[:4] == b"\x89PNG" else ".gif" if body[:3] == b"GIF" else ".jpg"
                        iid = "%d_%d_%d" % (int(e), r, len(imgs))
                        with open(os.path.join(CAP_IMG_DIR, iid + ext), "wb") as f:
                            f.write(body)
                        imgs.append({"id": iid + ext, "rubrique": name, "titre": im["titre"], "alt": im["alt"]})
                    except Exception as ex:
                        log("image Cap Info :", ex)
    finally:
        cp.close()
    out["_images"] = imgs
    return out


# ---------- Ventes Gagnantes ----------
VG_URL = "https://www.ventes-gagnantes.com/"
_VG = {"page": None}


def _vg_login(vp, email, password):
    vp.goto(VG_URL + "#/fil-info/", wait_until="domcontentloaded", timeout=90000)
    vp.wait_for_timeout(5000)
    if "login" not in vp.url:
        return
    if not email or not password:
        raise NeedLogin("Identifiant ou mot de passe Ventes Gagnantes manquant dans la configuration")
    em = vp.locator("input[type=email], input[name*=mail i], input[placeholder*=mail i]").first
    em.fill(email)
    vp.get_by_text(re.compile(r"^\s*Valider\s*$", re.I)).first.click()
    vp.wait_for_timeout(3000)
    pw = vp.locator("input[type=password]").first
    pw.wait_for(timeout=20000)
    pw.fill(password)
    btn = vp.get_by_text(re.compile(r"^\s*(Valider|Se connecter|Connexion)\s*$", re.I))
    if btn.count():
        btn.first.click()
    else:
        pw.press("Enter")
    vp.wait_for_timeout(8000)
    if "login" in vp.url:
        raise NeedLogin("Connexion Ventes Gagnantes refusée : " + vp.inner_text("body")[:300])


def vg_explore(page, email, password, chemins=None):
    """Explore Ventes Gagnantes : texte de chaque page, réponses JSON de l'API et captures (dans capimg/vg_*.png)."""
    vp = _VG["page"]
    if vp is None or vp.is_closed():
        vp = page.context.new_page()
        _VG["page"] = vp
    api = []

    def on_resp(r):
        try:
            if "ventes-gagnantes" in r.url and "json" in (r.headers.get("content-type") or ""):
                api.append({"url": r.url[:300], "status": r.status, "extrait": r.text()[:1500]})
            elif "ventes-gagnantes" in r.url and "index.php" in r.url:
                api.append({"url": r.url[:300], "status": r.status, "extrait": "[" + (r.headers.get("content-type") or "") + " " + (r.headers.get("content-disposition") or "") + "]"})
        except Exception:
            pass
    vp.on("response", on_resp)
    try:
        _vg_login(vp, email, password)
        out = []
        os.makedirs(CAP_IMG_DIR, exist_ok=True)
        for i, ch in enumerate(chemins or ["#/fil-info/"]):
            if ch.startswith("#") or ch.startswith("/"):
                vp.goto(VG_URL + ch.lstrip("/"), wait_until="domcontentloaded", timeout=90000)
            elif ch.startswith("clic:"):
                vp.wait_for_timeout(5000)
                t = ch[5:].strip()
                vp.keyboard.press("Escape")
                vp.evaluate(r"""t => { const n = x => (x || '').replace(/\s+/g, ' ').trim().toLowerCase();
                    const els = [...document.querySelectorAll('span,a,button,li,div,p,h1,h2,h3,h4,h5,h6')].filter(e => n(e.innerText).includes(n(t)));
                    els.sort((a, b) => n(a.innerText).length - n(b.innerText).length); const e = els[0]; if (!e) throw new Error('introuvable : ' + t);
                    (e.closest('a,button,[role=button],li') || e).click(); }""", t)
            vp.wait_for_timeout(7000)
            name = "vg_%d.png" % i
            try:
                vp.screenshot(path=os.path.join(CAP_IMG_DIR, name), full_page=True)
            except Exception:
                name = ""
            links = vp.eval_on_selector_all("a, [ng-click], [ui-sref], button", "els => els.map(e => (e.innerText||'').trim().slice(0,40) + ' -> ' + (e.getAttribute('href') || e.getAttribute('ui-sref') || e.getAttribute('ng-click') || '')).filter(x => x.length > 5)")
            out.append({"chemin": ch, "url": vp.url, "texte": vp.inner_text("body")[:6000], "capture": name, "liens": links[:80]})
        return {"pages": out, "api": api[:40]}
    finally:
        vp.remove_listener("response", on_resp)


_VGH = {}


def _vg_headers(vp, email, password):
    """Recharge l'appli pour relever les en-têtes (jeton) qu'elle envoie à son API."""
    got = {}

    def on_req(r):
        if "index.php" in r.url and not got:
            h = {k: v for k, v in r.headers.items() if k.lower() not in ("cookie", "content-length", "host", "referer", "user-agent", "accept-encoding")
                 and not k.startswith(":") and not k.lower().startswith("sec-")}
            if any(k.lower() in ("authorization", "token", "x-token", "x-auth-token") or "token" in k.lower() for k in h):
                got.update(h)
    vp.on("request", on_req)
    try:
        _vg_login(vp, email, password)
        if not got:
            vp.reload(wait_until="domcontentloaded", timeout=60000)
            vp.wait_for_timeout(6000)
    finally:
        vp.remove_listener("request", on_req)
    _VGH.clear()
    _VGH.update(got)
    return got


def vg_api(page, email, password, requetes, maxc=6000, extraire=""):
    """Appelle l'API Ventes Gagnantes (index.php?…) avec le jeton de l'appli. Renvoie le texte de chaque réponse."""
    vp = _VG["page"]
    if vp is None or vp.is_closed():
        vp = page.context.new_page()
        _VG["page"] = vp
    if not _VGH:
        _vg_headers(vp, email, password)
    out = []
    for q in requetes:
        t = ""
        for essai in range(2):
            try:
                t = vp.evaluate("""([q, h, x]) => { const c = new AbortController(); setTimeout(() => c.abort(), 90000);
                    return fetch('/index.php?' + q, {credentials: 'include', headers: h, signal: c.signal}).then(r => r.text())
                      .then(t => { if (!x) return t; try { const d = JSON.parse(t); return JSON.stringify((new Function('d', 'return (' + x + ')'))(d)); } catch (e) { return 'ERREUR extraction ' + e + ' ' + t.slice(0, 200); } })
                      .catch(e => 'ERREUR ' + e); }""", [q, dict(_VGH), extraire or ""])
            except Exception as ex:
                t = "ERREUR " + str(ex)
            if "Token" in t[:120] and '"success":false' in t.replace(" ", "")[:40] and essai == 0:
                _vg_headers(vp, email, password)
                continue
            break
        out.append({"q": q, "texte": t[:maxc]})
    return {"entetes": sorted(_VGH.keys()), "reponses": out}


VG_CLASS_JS = r"""(L => { const P = d => ({rang: d.rang, points: d.points, pct: d.pointsPourcent, prog: d.progressionRang,
    semaines: (d.infosSuivisEnfants || []).map(s => ({libelle: s.libelleColonne || s.libelle, points: s.points}))});
  const nom = d => ((d.infosActeur || {}).prenom || '') + ' ' + ((d.infosActeur || {}).nom || '');
  const me = L.find(d => new RegExp(MATCH, 'i').test((d.idEntite || '') + ' ' + (d.idPere || '')));
  return {total: (L[0] || {}).rangMaxClassement || L.length, date: (d.content || {}).dateResultat,
    top: L.slice(0, 3).map(d => ({rang: d.rang, points: d.points, nom: (MAGA ? (d.infosPere || {}).libelle || '' : nom(d)).trim(), lieu: MAGA ? '' : (d.infosPere || {}).libelle || ''})),
    moi: me ? Object.assign(P(me), {lieu: (me.infosPere || {}).libelle || ''}) : null,
    equipe: MAGA ? [] : L.filter(d => d.idPere === 'vg_G' + MAG).map(d => ({nom: nom(d).trim(), rang: d.rang, points: d.points}))}; })((d.content && d.content.classement) || [])"""

VG_MULTI_JS = r"""(C => { const A = (C.classements || []).concat(C.classementsEntite || []), seen = {}, U = [];
  A.forEach(e => { if (!seen[e.idEntite]) { seen[e.idEntite] = 1; U.push(e); } });
  const me = U.find(e => new RegExp(MATCH, 'i').test(e.idEntite || ''));
  const L = C.classements || [];
  return {total: (A[0] || {}).rangMaxClassement || L.length, date: C.dateResultat, euros: EUROS,
    top: L.slice(0, 3).map(e => ({rang: e.rang, points: e.pointsCritere, nom: (e.libelleEntite || '').trim(), lieu: MAGA ? '' : e.libellePere || ''})),
    moi: me ? {rang: me.rang, points: me.pointsCritere, pct: me.pointsCriterePourcent, prog: me.progressionRang, eligible: me.estEligible, semaines: [],
      groupe: me.idGroupe, total: me.rangMaxClassement,
      criteres: (me.infosCritere || []).filter(c => !c.estTotal).map(c => ({libelle: c.libelle, ro: c.rsuroCritere != null ? Number(c.rsuroCritere) : null, resultat: c.resultatCritere, objectif: c.objectifCritere, points: c.pointsCritere}))} : null,
    equipe: MAGA ? [] : U.filter(e => e.idPere === 'vg_G' + MAG).map(e => ({nom: (e.libelleEntite || '').trim(), rang: e.rang, points: e.pointsCritere})).sort((a, b) => a.rang - b.rang)}; })(d.content || {})"""


def vg_collect(page, email, password, moi="tesson", magasin="587"):
    """Relevé Ventes Gagnantes : challenges en cours, mon classement conseiller, celui du magasin, fil d'info."""
    vp = _VG["page"]
    if vp is None or vp.is_closed():
        vp = page.context.new_page()
        _VG["page"] = vp
    if not _VGH:
        _vg_headers(vp, email, password)

    def get(q, x="", timeout=240000):
        t = vp.evaluate("""([q, h, x, to]) => { const c = new AbortController(); setTimeout(() => c.abort(), to);
            return fetch('/index.php?' + q, {credentials: 'include', headers: h, signal: c.signal}).then(r => r.text())
              .then(t => { let d; try { d = JSON.parse(t); } catch (e) { const k = t.search(/<br|<b>|\\n(Warning|Notice|Fatal)/); if (k < 0) throw e; d = JSON.parse(t.slice(0, k).trim()); } if (d.success === false) throw new Error(d.message || 'refus');
                           return x ? (new Function('d', 'return (' + x + ')'))(d) : d; }); }""", [q, dict(_VGH), x, timeout])
        return t
    try:
        chals = get("rub=29&p=3&filters=" + urllib.parse.quote('{"idTypeChallenge":-1}'),
                    "d.content.map(c => ({id: c.idChallenge, titre: c.titre, debut: c.dateDebut, fin: c.dateFin, maj: c.dateActualisation}))")
    except Exception as ex:
        if "Token" in str(ex):
            _vg_headers(vp, email, password)
            chals = get("rub=29&p=3&filters=" + urllib.parse.quote('{"idTypeChallenge":-1}'),
                        "d.content.map(c => ({id: c.idChallenge, titre: c.titre, debut: c.dateDebut, fin: c.dateFin, maj: c.dateActualisation}))")
        else:
            raise
    out = []
    for c in chals:
        item = dict(c, conseiller=None, magasin=None, erreurs=[])
        try:
            suivis = get("rub=29&p=41&idChallenge=%d" % c["id"],
                         "d.content.map(s => ({id: s.idSuivi, lib: s.libelle, niv: s.libelleNiveauClassement || s.libelleNiveau || '', "
                         "elig: !!s.estSuiviEligibilite, type: s.idType, euros: !!s.estSuiviEnEuros, groupes: (s.groupes || []).map(g => ({id: g.idGroupe, lib: g.libelle}))}))")
        except Exception as ex:
            item["erreurs"].append("suivis : " + str(ex)[:120])
            out.append(item)
            continue
        for kind in ("conseiller", "magasin"):
            cands = [x for x in suivis if re.search(kind[:7], x["niv"], re.I)]
            cands.sort(key=lambda x: (x["elig"], len(x["groupes"])))
            match = moi if kind == "conseiller" else "\\." + magasin + "-|vg_G" + magasin + "\\b"
            x = VG_CLASS_JS.replace("MATCH", json.dumps(match)).replace("MAGA", "true" if kind == "magasin" else "false").replace("MAG)", json.dumps(magasin) + ")")
            for sv in cands:
                found = None
                if sv.get("type") == 3:   # suivi « multicritère » (gains en € ou points par critère)
                    xm = VG_MULTI_JS.replace("MATCH", json.dumps(match)).replace("MAGA", "true" if kind == "magasin" else "false") \
                        .replace("'vg_G' + MAG", "'vg_G' + " + json.dumps(magasin)).replace("EUROS", "true" if sv.get("euros") else "false")
                    for g in (sv["groupes"] or [{"id": 0, "lib": ""}]):
                        try:
                            r = get("rub=29&p=45&idSuivi=%d&idGroupe=%d&limit=100&vueEntite=false" % (sv["id"], g["id"]), xm, 120000)
                        except Exception as ex:
                            if "groupe" not in str(ex).lower():
                                item["erreurs"].append(kind + " : " + str(ex)[:120])
                            continue
                        mg = (r.get("moi") or {}).get("groupe")
                        if r.get("moi") and sv["groupes"] and mg not in (None, g["id"]):   # le magasin est dans un autre groupe : on lit ce groupe-là
                            g = next((x for x in sv["groupes"] if x["id"] == mg), {"id": mg, "lib": ""})
                            try:
                                r = get("rub=29&p=45&idSuivi=%d&idGroupe=%d&limit=100&vueEntite=false" % (sv["id"], g["id"]), xm, 120000)
                            except Exception:
                                pass
                        if r.get("moi") and r["moi"].get("total"):
                            r["total"] = r["moi"]["total"]
                        if r.get("moi") or (not found and (r.get("top") or [])):
                            found = dict(r, suivi=sv["lib"] + (" · " + g["lib"] if g.get("lib") else ""))
                        if r.get("moi"):
                            break
                    if found and (found.get("moi") or found.get("equipe")):
                        item[kind] = found
                        break
                    continue
                for g in (sv["groupes"] or [{"id": 0, "lib": ""}]):
                    try:   # sonde légère : taille du classement
                        total = get("rub=29&p=60&idSuivi=%d&idGroupe=%d&limit=50&vueEntite=false" % (sv["id"], g["id"]),
                                    "((d.content.classement || [])[0] || {}).rangMaxClassement || 0", 90000)
                    except Exception:
                        total = 0
                    if not total:
                        continue
                    r = None
                    for lim in (50, 100, 500, 1000, 2000):
                        if lim < total and lim != 2000:
                            continue
                        try:
                            r = get("rub=29&p=60&idSuivi=%d&idGroupe=%d&limit=%d&vueEntite=false" % (sv["id"], g["id"], lim), x, 1200000)
                            break
                        except Exception as ex:
                            if "limite" in str(ex).lower():
                                continue
                            item["erreurs"].append(kind + " : " + str(ex)[:120])
                            break
                    if r is not None and not r.get("moi") and total > 2000:
                        r["note"] = "Le site ne donne que les 2 000 premiers sur %d : tu n'y es pas (encore)." % total
                    if r and (r.get("moi") or not sv["groupes"]):
                        found = dict(r, suivi=sv["lib"] + (" · " + g["lib"] if g.get("lib") else ""))
                        if r.get("moi"):
                            break
                if found:
                    item[kind] = found
                    if found.get("moi"):
                        break
        out.append(item)
    return {"challenges": out}


# ---------- exploration générique (Focus SAP, intranet…) ----------
_WEB = {"page": None}


def _sap_login(wp, email, password):
    """Page de connexion SAP (accounts.ondemand.com) : identifiants de la configuration."""
    if "accounts.ondemand.com" not in wp.url:
        return
    if not email or not password:
        raise NeedLogin("Identifiant / mot de passe Focus absents de la configuration")
    u = wp.locator("input[type=email], input[name=j_username], #j_username").first
    u.fill(email)
    pw = wp.locator("input[type=password]").first
    if not pw.is_visible():
        u.press("Enter")
        wp.wait_for_timeout(3000)
    pw.fill(password)
    pw.press("Enter")
    wp.wait_for_timeout(15000)
    if "accounts.ondemand.com" in wp.url:
        raise NeedLogin("Connexion Focus refusée : " + wp.inner_text("body")[:200])


def classeur_feuilles(data):
    """Contenu d'un classeur Excel : {onglet: ["cellule | cellule | …"]} (lecture seule, en mémoire)."""
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    feuilles = {}
    for ws in wb.worksheets:
        lignes = []
        for row in ws.iter_rows(values_only=True):
            vals = ["" if v is None else (round(v, 4) if isinstance(v, float) else v) for v in row]
            while vals and vals[-1] == "":
                vals.pop()
            if any(str(v).strip() for v in vals):
                lignes.append(" | ".join(str(v) for v in vals))
            if len(lignes) >= 400:
                break
        feuilles[ws.title] = lignes
    return feuilles


def web_explore(page, url, etapes=None, attente=45, ident=("", "")):
    """Ouvre url dans un onglet du mini PC (même profil, donc même connexion Microsoft), suit les étapes
    (« clic:Texte », « attendre:N », « touche:Enter », « saisir:texte »), renvoie texte, appels réseau et captures (capimg/0_9_N.png)."""
    wp = _WEB["page"]
    if wp is None or wp.is_closed():
        wp = page.context.new_page()
        _WEB["page"] = wp
    net = []

    os.makedirs(os.path.join(DATA, "explore"), exist_ok=True)

    def on_resp(r):
        try:
            if r.request.resource_type in ("xhr", "fetch") and len(net) < 80:
                item = {"url": r.url[:220], "status": r.status, "type": (r.headers.get("content-type") or "")[:40]}
                if "GetResponse" in r.url:
                    n = len([x for x in net if x.get("fichier")])
                    f = "ina_%d.json" % n
                    with open(os.path.join(DATA, "explore", f), "w", encoding="utf-8") as fh:
                        json.dump({"url": r.url, "requete": r.request.post_data, "reponse": r.text()}, fh, ensure_ascii=False)
                    item["fichier"] = f
                net.append(item)
        except Exception:
            pass
    wp.on("response", on_resp)
    out = []
    try:
        if url:
            wp.goto(url, wait_until="domcontentloaded", timeout=120000)
            wp.wait_for_timeout(8000)
            if "accounts.ondemand.com" in wp.url:
                _sap_login(wp, *ident)
        wp.wait_for_timeout(int(attente) * 1000)
        etapes = list(etapes or []) + ["texte"]
        os.makedirs(CAP_IMG_DIR, exist_ok=True)
        n = 0
        for st in etapes:
            # jamais de frappe ni de clic dans un document Office partagé (Excel, Word…) : lecture seule
            if re.search(r"officeapps\.live\.com|/_layouts/15/(Doc|guestaccess|WopiFrame)|:x:/|:w:/|:p:/", wp.url, re.I) and \
                    re.match(r"(saisir|touche|clic|clicxy|ouvrir|defiler):", st):
                raise RuntimeError("étape refusée : le document Office est ouvert en lecture seule (aucune frappe ni clic)")
            if st.startswith("clic:"):
                t = st[5:].strip()
                wp.evaluate(r"""t => { const n = x => (x || '').replace(/\s+/g, ' ').trim().toLowerCase();
                    const els = [...document.querySelectorAll('span,a,button,li,div,p,td,h1,h2,h3,h4,label')].filter(e => n(e.innerText || e.getAttribute('title') || e.getAttribute('aria-label')).includes(n(t)));
                    els.sort((a, b) => n(a.innerText).length - n(b.innerText).length); const e = els[0];
                    if (!e) throw new Error('introuvable : ' + t); (e.closest('a,button,[role=button],[role=tab],[role=option],li') || e).click(); }""", t)
                wp.wait_for_timeout(8000)
            elif st.startswith("attendre:"):
                wp.wait_for_timeout(int(st[9:]) * 1000)
            elif st.startswith("lien:"):
                t = st[5:].strip()
                href = wp.evaluate(r"""t => { const n = x => (x || '').replace(/\s+/g, ' ').trim().toLowerCase();
                    for (const f of [document, ...[...document.querySelectorAll('iframe')].map(i => { try { return i.contentDocument; } catch (e) { return null; } }).filter(Boolean)]) {
                      const a = [...f.querySelectorAll('a[href]')].find(a => n(a.innerText) === n(t)) || [...f.querySelectorAll('a[href]')].find(a => n(a.innerText).includes(n(t)));
                      if (a) return a.href; }
                    return null; }""", t)
                if not href:
                    raise RuntimeError("lien introuvable : " + t)
                wp.goto(href, wait_until="domcontentloaded", timeout=120000)
                wp.wait_for_timeout(8000)
            elif st.startswith("ouvrir:"):   # clic qui ouvre un nouvel onglet : on le suit
                x, y = [float(v) for v in st[7:].split(",")]
                try:
                    with wp.context.expect_page(timeout=20000) as info:
                        wp.mouse.click(x, y)
                    np_ = info.value
                    np_.wait_for_load_state("domcontentloaded", timeout=120000)
                    np_.on("response", on_resp)
                    try:
                        wp.close()
                    except Exception:
                        pass
                    wp = np_
                    _WEB["page"] = wp
                except Exception:
                    pass   # même onglet
                wp.wait_for_timeout(8000)
            elif st.startswith("clicxy:"):
                x, y = [float(v) for v in st[7:].split(",")]
                wp.mouse.click(x, y)
                wp.wait_for_timeout(6000)
            elif st.startswith("defiler:"):
                x, y, dy = [float(v) for v in st[8:].split(",")]
                wp.mouse.move(x, y)
                wp.mouse.wheel(0, dy)
                wp.wait_for_timeout(3000)
            elif st.startswith("touche:"):
                wp.keyboard.press(st[7:])
                wp.wait_for_timeout(3000)
            elif st.startswith("excel:"):   # lecture seule d'un classeur partagé (téléchargé en mémoire, rien n'est modifié)
                u = st[6:].strip()
                b64 = wp.evaluate("""async u => { const r = await fetch(u, {credentials: 'include'});
                    if (!r.ok) return 'ERR ' + r.status; const b = new Uint8Array(await r.arrayBuffer()); let s = '';
                    for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode.apply(null, b.subarray(i, i + 0x8000));
                    return btoa(s); }""", u)
                if b64.startswith("ERR"):
                    raise RuntimeError("téléchargement refusé : " + b64)
                import base64
                feuilles = classeur_feuilles(base64.b64decode(b64))
                try:
                    with open(os.path.join(DATA, "explore", "dernier_classeur.json"), "w", encoding="utf-8") as fh:
                        json.dump({"url": u, "lu": time.strftime("%Y-%m-%d %H:%M"), "feuilles": feuilles}, fh, ensure_ascii=False)
                except Exception:
                    pass
                out.append({"url": u[:120], "classeur": feuilles})
            elif st.startswith("saisir:"):
                wp.keyboard.type(st[7:], delay=40)
            elif st == "texte":
                name = "0_9_%d.png" % n
                n += 1
                try:
                    wp.screenshot(path=os.path.join(CAP_IMG_DIR, name), full_page=False)
                except Exception:
                    name = ""
                txt = ""
                for fr in wp.frames:
                    try:
                        txt += "\n" + fr.inner_text("body")
                    except Exception:
                        pass
                feuilles = ""
                try:
                    feuilles = wp.evaluate(r"""() => { const out = []; const walk = root => { const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
                        let n; while ((n = w.nextNode())) { const t = n.textContent.trim(); if (t && t.length < 80 && !(n.parentElement && /SCRIPT|STYLE/.test(n.parentElement.tagName))) out.push(t); }
                        root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) walk(e.shadowRoot); }); };
                        walk(document.body); return out.join(' | '); }""")[:20000]
                except Exception:
                    pass
                out.append({"url": wp.url, "titre": wp.title(), "texte": txt[:12000], "feuilles": feuilles, "capture": name})
        return {"pages": out, "reseau": net}
    finally:
        try:
            wp.remove_listener("response", on_resp)
        except Exception:
            pass


def _sap_ouvrir(wp, url, ident=None):
    """Ouvre une story SAP et rétablit la session si elle a expiré (« Session terminée » ou page de connexion)."""
    ident = ident or _WEB.get("ident") or (None, None)
    if ident and ident[0]:
        _WEB["ident"] = ident
    wp.goto(url, wait_until="domcontentloaded", timeout=120000)
    wp.wait_for_timeout(8000)
    for _ in range(3):
        if "accounts.ondemand.com" in wp.url:
            _sap_login(wp, *ident)
            wp.goto(url, wait_until="domcontentloaded", timeout=120000)
            wp.wait_for_timeout(8000)
            continue
        try:
            txt = wp.inner_text("body", timeout=5000)[:4000]
        except Exception:
            txt = ""
        if "Session terminée" in txt or "session a expiré" in txt:
            log("Focus : session SAP expirée, reconnexion")
            try:
                wp.get_by_role("button", name="Connexion").first.click(timeout=5000)
            except Exception:
                try:
                    wp.get_by_text("Connexion", exact=True).first.click(timeout=5000)
                except Exception:
                    pass
            wp.wait_for_timeout(8000)
            if "accounts.ondemand.com" in wp.url:
                _sap_login(wp, *ident)
            wp.goto(url, wait_until="domcontentloaded", timeout=120000)
            wp.wait_for_timeout(8000)
            continue
        break


def ina_query(page, body, url="https://generaledetelephone.eu10.hcs.cloud.sap/sap/bc/ina/service/v2/GetResponse"):
    """Rejoue une requête InA (SAP Analytics Cloud) depuis l'onglet Focus connecté."""
    wp = _WEB["page"]
    if wp is None or wp.is_closed():
        # onglet Focus rouvert automatiquement (la session SAP reste ouverte dans le profil du navigateur)
        wp = page.context.new_page()
        _WEB["page"] = wp
        _sap_ouvrir(wp, FOCUS_BL)
    js = """async ([u, b]) => { const h = {'Content-Type': 'application/json'};
        const tok = await fetch('/sap/fpa/services/rest/epm/session?action=logon', {method: 'GET', headers: {'X-CSRF-Token': 'Fetch'}}).then(r => r.headers.get('x-csrf-token')).catch(() => null);
        if (tok) h['X-CSRF-Token'] = tok;
        const r = await fetch(u, {method: 'POST', headers: h, body: b, credentials: 'include'}); return r.status + ' ' + await r.text(); }"""
    t = wp.evaluate(js, [url, body])
    if t[:3] in ("401", "403") or "Session terminée" in t[:500] or "<html" in t[:300]:   # page de connexion renvoyée à la place des chiffres
        _sap_ouvrir(wp, FOCUS_BL)          # session expirée : on se reconnecte et on réessaie une fois
        t = wp.evaluate(js, [url, body])
    return t


FOCUS_STORY = "https://generaledetelephone.eu10.hcs.cloud.sap/sap/fpa/ui/app.html?force=app#/story2&/s2/915892828C26BE32277A6FB4FD9F2EF8/?mode=view"
FOCUS_TUILES = ["Acq BB", "Acq Mobile", "Toute MEV BB", "MEV Mobile", "Total Pro", "Pro BB", "Pro Mobile", "Terminaux", "Commandes OMP",
                "Cybersécurité", "IA", "Accessoires Mobiles", "Accessoires Home", "Assurances", "Services Pro", "Divertissement", "Photo"]
FOCUS_BL = "https://generaledetelephone.eu10.hcs.cloud.sap/sap/fpa/ui/app.html?force=app#/story2&/s2/E5C811008F8677A1C68E07B74D9565DB/?mode=view"
BL_COLS = ["Placements", "Acq BB", "Acq Mobile", "MEV BB", "Autres Mig", "MEV Mobile", "Terminaux", "Tx RE", "MP",
           "Tx Opportunité", "Cyber", "Pass Voyage", "Pro BB", "Voix Mobile", "Multiligne", "Services", "Tx Assurances",
           "Tx A. Mobile", "Tx A. Home", "Mobile du mois"]


def _ina_grids(txt):
    """Grilles d'une réponse InA : [{lignes:[...], colonnes:n, valeurs:[[...]]}]."""
    try:
        o = json.loads(txt)
    except ValueError:
        return []
    out = []
    for b in (o.get("Batch") or [o]):
        for g in b.get("Grids") or []:
            try:
                ax = {a["Name"]: a for a in g["Axes"]}
                rows = ax["ROWS"]["Tuples"][0]["TupleElementIds"]["Values"] if ax["ROWS"].get("Tuples") else [""]
                rdim = [d["Name"] for d in ax["ROWS"].get("Dimensions") or []]
                nc = ax["COLUMNS"].get("TupleCount") or 0
                vals = g["Cells"]["Values"]["Values"]
                if not nc or len(vals) != len(rows) * nc:
                    continue
                out.append({"dim": rdim, "lignes": rows, "valeurs": [vals[i * nc:(i + 1) * nc] for i in range(len(rows))]})
            except (KeyError, IndexError, TypeError):
                continue
    return out


def focus_business_live(page, ident, magasin="G587"):
    """Business Live (Focus) : chiffres du jour du magasin G587 uniquement."""
    wp = _WEB["page"]
    if wp is None or wp.is_closed():
        wp = page.context.new_page()
        _WEB["page"] = wp
    grids = []

    def on_resp(r):
        try:
            if "GetResponse" in r.url:
                grids.extend(_ina_grids(r.text()))
        except Exception:
            pass
    wp.on("response", on_resp)
    try:
        for essai in range(2):   # 2e essai : page rechargée (Focus parfois lent ou session à rouvrir)
            if essai:
                grids.clear()
                try:
                    wp.goto("about:blank")
                except Exception:
                    pass
            _sap_ouvrir(wp, FOCUS_BL, ident)
            for _ in range(30):
                wp.wait_for_timeout(5000)
                if any("Magasin" in g["dim"] and len(g["lignes"]) > 50 for g in grids):
                    break
            if any("Magasin" in g["dim"] and len(g["lignes"]) > 50 for g in grids):
                break
        wp.wait_for_timeout(5000)
        stamp = ""
        for _ in range(6):   # la date « mis à jour » s'affiche parfois après le tableau : on l'attend un peu
            try:
                m = re.search(r"\b\w+\.? \d{1,2}, \d{4} \d{1,2}:\d{2}(:\d{2})?", wp.inner_text("body"))
                stamp = m.group(0) if m else ""
            except Exception:
                stamp = ""
            if stamp:
                break
            wp.wait_for_timeout(3000)
        if not stamp:   # toujours rien : on date les chiffres de l'heure du relevé (ils viennent d'être lus en direct)
            t = datetime.datetime.now()
            mois = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."][t.month - 1]
            stamp = f"{mois} {t.day}, {t.year} {t:%H:%M:%S}"
    finally:
        wp.remove_listener("response", on_resp)
    big = [g for g in grids if "Magasin" in g["dim"] and len(g["lignes"]) > 50]
    if not big:
        raise RuntimeError("Business Live : tableau des magasins introuvable")
    g = max(big, key=lambda x: len(x["lignes"]))
    nc = len(g["valeurs"][0])
    cols = BL_COLS if nc == len(BL_COLS) else ["Col %d" % (i + 1) for i in range(nc)]

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    stores = [(n, [num(v) for v in vs]) for n, vs in zip(g["lignes"], g["valeurs"]) if re.match(r"G\d{3}\b", n or "")]
    total = next(([num(v) for v in vs] for n, vs in zip(g["lignes"], g["valeurs"]) if not n), None)
    mine = next((s for s in stores if s[0].startswith(magasin)), None)
    # seulement la ligne du magasin : on ne garde plus les autres magasins (région, classement, top national)
    return {"maj": stamp, "colonnes": cols,
            "magasin": {"nom": mine[0], "valeurs": mine[1]} if mine else None}


TEAMS_HIST_JS = r"""() => [...document.querySelectorAll('[data-tid="chat-pane-item"]')].map(e => {
  const a = e.querySelector('[data-tid="message-author-name"]'), m = e.querySelector('[data-tid="chat-pane-message"]'), t = e.querySelector('time');
  if (!m && !e.querySelector('[aria-label*=".xls"], a[href*=".xls"]')) return null;
  const files = [...e.querySelectorAll('a[href], [aria-label], [title]')].map(x => ({nom: (x.getAttribute('title') || x.getAttribute('aria-label') || x.innerText || '').trim().slice(0, 160), lien: x.getAttribute('href') || ''}))
    .filter(f => /\.(xlsx?|pptx?|pdf|docx?|png|jpe?g)\b/i.test(f.nom + ' ' + f.lien));
  const imgs = [...e.querySelectorAll('img')].map(i => i.getAttribute('src') || '').filter(s => /^https:/.test(s) && !/emoji|avatar|profilepicture/i.test(s)).slice(0, 6);
  return {auteur: a ? a.innerText.trim() : '', heure: t ? t.getAttribute('datetime') : '', texte: m ? m.innerText.replace(/\n{3,}/g, '\n\n').trim().slice(0, 3000) : '', fichiers: files.slice(0, 6), images: imgs};
}).filter(Boolean)"""


def teams_history(page, nom, depuis):
    """Messages d'une conversation depuis une date (AAAA-MM-JJ), en remontant le fil ; avec pièces jointes et images."""
    tp = _teams_page(page)
    item = tp.locator("[role=treeitem][aria-level='2']", has_text=nom)
    if not item.count():
        raise RuntimeError("Conversation introuvable dans Teams : " + nom)
    item.first.click()
    try:
        tp.wait_for_selector('[data-tid="chat-pane-message"]', timeout=20000)
    except Exception:
        pass
    tp.wait_for_timeout(3000)
    seen = {}
    for _ in range(25):
        for m in tp.evaluate(TEAMS_HIST_JS):
            seen[(m["heure"], m["texte"][:60])] = m
        oldest = min((k[0] for k in seen if k[0]), default="")
        if oldest and oldest[:10] < depuis:
            break
        tp.evaluate("""() => { const el = document.querySelector('[data-tid="message-pane-list-viewport"]') || document.querySelector('[data-tid="message-pane-list-runway"]')?.parentElement;
            if (el) el.scrollTop = 0; else { const m = document.querySelector('[data-tid="chat-pane-item"]'); if (m) m.scrollIntoView(); } }""")
        tp.wait_for_timeout(2500)
    msgs = sorted(seen.values(), key=lambda m: m["heure"])
    last = ""
    for m in msgs:
        if m["auteur"]:
            last = m["auteur"]
        else:
            m["auteur"] = last
    _teams_neutral(tp)
    return [m for m in msgs if (m["heure"] or "")[:10] >= depuis]


def teams_send_chat(page, nom, message, html=None):
    """Envoie un message (plusieurs lignes) dans une conversation de groupe existante. Seulement après validation de Thomas.
    html : version mise en forme (avec tableau), collée dans l'éditeur ; sinon texte simple."""
    tp = _teams_page(page)
    item = tp.locator("[role=treeitem][aria-level='2']", has_text=nom)
    if not item.count():
        raise RuntimeError("Conversation introuvable dans Teams : " + nom)
    item.first.click()
    box = tp.locator("[role=textbox][contenteditable=true]")
    box.first.wait_for(timeout=60000)
    box.first.click()
    tp.wait_for_timeout(500)
    tp.keyboard.press("Control+A")
    tp.keyboard.press("Backspace")
    pasted = False
    if html:
        pasted = box.first.evaluate("""(e, a) => { e.focus(); const dt = new DataTransfer(); dt.setData('text/html', a[0]); dt.setData('text/plain', a[1]);
            e.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
            return new Promise(r => setTimeout(() => r(!!e.querySelector('table')), 1500)); }""", [html, message])
        if not pasted:
            tp.keyboard.press("Control+A")
            tp.keyboard.press("Backspace")
    if not pasted:
        lines = message.split("\n")
        for i, l in enumerate(lines):
            if l:
                tp.keyboard.type(l, delay=5)
            if i < len(lines) - 1:
                tp.keyboard.press("Shift+Enter")
    tp.wait_for_timeout(1000)
    btn = tp.locator('button[data-tid="newMessageCommands-send"], button[name="send"], button[aria-label^="Envoyer"], button[aria-label^="Send"]')
    if btn.count():
        btn.first.click()
    else:
        tp.keyboard.press("Enter")
    tp.wait_for_timeout(3000)
    _teams_neutral(tp)
    return True


# ---------- WhatsApp Business (WhatsApp Web, appareil lié par QR code) ----------
WA_URL = "https://web.whatsapp.com/"
_WA = {"page": None}
WA_QR = os.path.join(CAP_IMG_DIR, "0_8_0.png")

WA_LIST_JS = r"""() => {
  const P = document.querySelector('#pane-side'); if (!P) return [];
  const ROW = '[role="listitem"], [role="row"], [data-testid="cell-frame-container"]';
  const rows = [...new Set([...P.querySelectorAll(ROW)].map(r => r.closest('[role="listitem"], [role="row"]') || r))];
  return rows.map(r => {
    const t = (r.innerText || '').split('\n').map(x => x.trim()).filter(x => x && x !== ':');
    const badge = r.querySelector('[aria-label*="non lu"], [aria-label*="unread"]');
    const n = badge ? parseInt((badge.getAttribute('aria-label') || '').replace(/\D+/g, '')) || 1 : 0;
    return {nom: t[0] || '', heure: t[1] || '', apercu: t.slice(2).filter(x => !/^\d+$/.test(x)).join(' ').slice(0, 200), non_lus: n};
  }).filter(c => c.nom && !/^(Archivées|Archived)$/i.test(c.nom));
}"""


def _wa_page(page):
    wp = _WA["page"]
    if wp is None or wp.is_closed():
        wp = page.context.new_page()
        wp.goto(WA_URL, wait_until="domcontentloaded", timeout=90000)
        _WA["page"] = wp
    return wp


def wa_state(page):
    """Connecté ? Sinon, capture du QR code à scanner (WhatsApp Business > Appareils connectés)."""
    wp = _wa_page(page)
    for _ in range(12):
        wp.wait_for_timeout(2500)
        if wp.locator("#pane-side").count():
            return {"connecte": True}
        if wp.locator("canvas[aria-label], div[data-ref] canvas, canvas").count():
            break
    os.makedirs(CAP_IMG_DIR, exist_ok=True)
    try:
        c = wp.locator("div[data-ref]").first
        (c if c.count() else wp).screenshot(path=WA_QR)
    except Exception:
        wp.screenshot(path=WA_QR)
    txt = ""
    try:
        txt = wp.inner_text("body")[:300]
    except Exception:
        pass
    return {"connecte": False, "qr": "0_8_0.png", "texte": txt}


def wa_list(page):
    """Discussions avec des messages non lus (sans les ouvrir : elles restent non lues sur le téléphone)."""
    wp = _wa_page(page)
    try:
        wp.wait_for_selector("#pane-side", timeout=45000)
    except Exception:
        raise NeedLogin("WhatsApp n'est pas lié : scanne le QR code dans MyStore")
    wp.wait_for_timeout(3000)
    chats = wp.evaluate(WA_LIST_JS)
    _WA["total"] = len(chats)
    return [c for c in chats if c["non_lus"]][:30]



def _tess(path, psm="6", tsv=False):
    import subprocess
    args = ["tesseract", path, "-", "-l", "fra", "--psm", psm] + (["tsv"] if tsv else [])
    return subprocess.run(args, capture_output=True, text=True, timeout=120).stdout


def _num(t):
    t = (t or "").replace("\u202f", "").replace(" ", "").replace(",", ".").replace("%", "")
    try:
        return float(t)
    except ValueError:
        return None


FOCUS_TXT_JS = r"""() => { const out = []; const walk = root => { const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let n; while ((n = w.nextNode())) { const t = n.textContent.replace(/\u00a0|\u202f/g, ' ').trim(); if (t && t.length < 80 && !(n.parentElement && /SCRIPT|STYLE/.test(n.parentElement.tagName))) out.push(t); }
  root.querySelectorAll('*').forEach(e => { if (e.shadowRoot) walk(e.shadowRoot); }); };
  walk(document.body); return out; }"""


def _focus_num(t):
    t = (t or "").replace(" ", "").replace("%", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def _focus_tuiles_texte(wp):
    """Les tuiles de la story Focus sont dessinées en canvas, mais leurs valeurs existent aussi en texte
    (pour l'accessibilité) dans l'ordre des titres : « 40,2% | R/O | -43 | RAF | 29 | Réel | 58,6% | Tx Premium | … »."""
    toks = wp.evaluate(FOCUS_TXT_JS)
    mk = [i for i, t in enumerate(toks) if t.startswith("Contient des éléments sélectionnables")]
    if not mk:
        return None
    titres = []
    for t in toks[:mk[0]]:
        if t in FOCUS_TUILES and t not in titres:
            titres.append(t)
    body = toks[mk[-1] + 1:]
    blocs, cur, i = [], None, 0
    while i < len(body):
        t = body[i]
        nxt = body[i + 1] if i + 1 < len(body) else ""
        if re.fullmatch(r"-?[\d\s]+(,\d+)?%", t) and nxt.startswith("R/O"):
            cur = {"ro": _focus_num(t), "raf": None, "reel": None, "taux": None, "brut": t + " " + nxt}
            blocs.append(cur)
            i += 2
            continue
        if cur is not None and re.fullmatch(r"-?[\d\s]+([.,]\d+)?%?", t) and nxt and not re.fullmatch(r"-?[\d\s,.%]+", nxt):
            if nxt.startswith("RAF"):
                cur["raf"] = _focus_num(t)
            elif nxt in ("Réel", "CA"):
                cur["reel"] = _focus_num(t)
            elif nxt.startswith("Tx") or nxt.startswith("Taux"):
                cur.setdefault("taux_liste", []).append([nxt, t])
                if not cur["taux"]:
                    cur["taux"] = [nxt, t]
            cur["brut"] += " " + t + " " + nxt
            i += 2
            continue
        i += 1
    if not blocs or len(blocs) != len(titres):
        log("Focus tuiles (texte) : %d titres pour %d tuiles" % (len(titres), len(blocs)))
        return None
    out = dict(zip(titres, blocs))
    return {"tuiles": out, "ordre": titres, "source": "texte"}


def focus_tuiles(page, ident):
    """Story « Focus » (résultats du mois de G587 par famille) : lecture des tuiles par OCR (elles sont dessinées en canvas)."""
    import difflib
    import statistics
    import tempfile
    wp = _WEB["page"]
    if wp is None or wp.is_closed():
        wp = page.context.new_page()
        _WEB["page"] = wp
    wp.set_viewport_size({"width": 1700, "height": 1300})
    try:
        _sap_ouvrir(wp, FOCUS_STORY, ident)
        # 1) lecture directe du texte des tuiles (accessibilité de la page) : chiffres exacts, sans OCR
        for _ in range(18):
            wp.wait_for_timeout(5000)
            try:
                res = _focus_tuiles_texte(wp)
            except Exception as e:
                log("Focus tuiles (texte) :", e)
                res = None
            if res and len(res["tuiles"]) >= 10:
                return res
        log("Focus tuiles : lecture du texte impossible, passage à l'OCR")
        full = tempfile.mktemp(suffix=".png")
        wp.screenshot(path=full)
        lines = {}
        for row in _tess(full, "11", True).splitlines()[1:]:
            c = row.split("\t")
            if len(c) < 12 or not c[11].strip():
                continue
            k = (c[2], c[3], c[4])
            lines.setdefault(k, []).append((int(c[6]), int(c[7]), int(c[8]), int(c[9]), c[11].strip()))
        # titres des tuiles : mots sur une même ligne (psm 11 = mots isolés → on regroupe par proximité)
        words = sorted([w for l in lines.values() for w in l], key=lambda w: (w[1] // 6, w[0]))
        found = {}
        sim = lambda x, y: difflib.SequenceMatcher(None, x.lower(), y.lower()).ratio()
        for title in FOCUS_TUILES:
            k = len(title.split())
            best = (0, None)
            for i in range(len(words) - k + 1):
                grp = words[i:i + k]
                if any(abs(g[1] - grp[0][1]) > 6 for g in grp):
                    continue
                txt = " ".join(g[4] for g in grp).replace("88", "BB")
                r = sim(title, txt)
                if sim(title.split()[0], grp[0][4]) < 0.6:
                    continue
                if r > best[0]:
                    best = (r, grp)
            if best[0] > 0.8:
                grp = best[1]
                found[title] = ((grp[0][0] + grp[-1][0] + grp[-1][2]) / 2, grp[0][1])
        if not found:
            raise RuntimeError("Focus : tuiles introuvables")
        xs = sorted({round(v[0] / 20) * 20 for v in found.values()})
        ys = sorted({round(v[1] / 20) * 20 for v in found.values()})
        dx = statistics.median([b - a for a, b in zip(xs, xs[1:]) if b - a > 80] or [250])
        dy = statistics.median([b - a for a, b in zip(ys, ys[1:]) if b - a > 80] or [230])
        out = {}
        for name, (cx, ty) in found.items():
            clip = {"x": max(0, cx - dx * 0.47), "y": max(0, ty - 10), "width": dx * 0.94, "height": dy * 0.92}
            if name in ("Pro BB", "Pro Mobile"):
                clip["height"] = dy * 0.45
            tile = tempfile.mktemp(suffix=".png")
            wp.screenshot(path=tile, clip=clip)
            brut1 = " ".join(_tess(tile, "6").split())   # lecture normale : le grand pourcentage R/O
            ro1 = re.search(r"(-?\d{1,4}[.,]\d)\s?%", brut1)
            try:   # agrandissement ×3 + contraste : les petits libellés gris (RAF, Réel, Tx) deviennent lisibles
                from PIL import Image, ImageOps
                im = ImageOps.grayscale(Image.open(tile))
                im = im.resize((im.width * 3, im.height * 3), Image.LANCZOS)
                im = ImageOps.autocontrast(im, cutoff=2)
                im.save(tile)
            except Exception:
                pass
            t = _tess(tile, "6")
            os.remove(tile)
            flat = " ".join(t.split())
            ro = re.search(r"(-?\d{1,4}[.,]\d)\s?%", flat)
            raf = re.search(r"RAF(?: CA)?\s*(-?[\d\s]+[.,]?\d*)", flat)
            reel = re.search(r"R[ée]el\s*(-?[\d\s]+[.,]?\d*)", flat)
            tx = re.search(r"(Tx [A-Za-zéèÉ. ]+?)\s+(-?\d+[.,]?\d*\s?%?)\s*$", flat) or re.search(r"(Tx [A-Za-zéèÉ. ]+?)\s+(-?\d+[.,]?\d*\s?%?)", flat)
            # repli : après le R/O, les nombres viennent dans l'ordre RAF, Réel, taux
            rest = re.findall(r"-?\d[\d\s]*[.,]?\d*\s?%?", flat[ro.end():] if ro else "")
            rest = [x.strip() for x in rest if x.strip()]
            rafv = _num(raf.group(1)) if raf else (_num(rest[0]) if rest else None)
            reelv = _num(reel.group(1)) if reel else (_num(rest[1]) if len(rest) > 1 else None)
            if not tx and len(rest) > 2:
                tx = None
                taux = ["Taux", rest[2]]
            else:
                taux = [tx.group(1).strip(), tx.group(2).strip()] if tx else None
            out[name] = {"ro": _num(ro1.group(1)) if ro1 else (_num(ro.group(1)) if ro and not tx else None), "raf": rafv, "reel": reelv,
                         "taux": taux, "brut": flat[:200]}
        os.remove(full)
        return {"tuiles": out, "ordre": [n for n in FOCUS_TUILES if n in out]}
    finally:
        wp.set_viewport_size({"width": 1280, "height": 800})


def teams_images(page, nom, contient, prefixe="0_7"):
    """Capture les images (tableaux, visuels) d'un message Teams qui contient un texte donné."""
    tp = _teams_page(page)
    item = tp.locator("[role=treeitem][aria-level='2']", has_text=nom)
    if not item.count():
        raise RuntimeError("Conversation introuvable dans Teams : " + nom)
    item.first.click()
    try:
        tp.wait_for_selector('[data-tid="chat-pane-message"]', timeout=20000)
    except Exception:
        pass
    tp.wait_for_timeout(3000)
    msg = None
    for _ in range(20):
        loc = tp.locator('[data-tid="chat-pane-item"]', has_text=contient)
        if loc.count():
            msg = loc.last
            break
        tp.evaluate("""() => { const el = document.querySelector('[data-tid="message-pane-list-viewport"]'); if (el) el.scrollTop = 0; }""")
        tp.wait_for_timeout(2500)
    if msg is None:
        _teams_neutral(tp)
        raise RuntimeError("Message introuvable : " + contient)
    msg.scroll_into_view_if_needed()
    tp.wait_for_timeout(3000)
    os.makedirs(CAP_IMG_DIR, exist_ok=True)
    out, info = [], []
    imgs = msg.locator("img")
    for i in range(imgs.count()):
        im = imgs.nth(i)
        try:
            w = im.evaluate("e => e.naturalWidth || e.width")
            src = im.get_attribute("src") or ""
            if w < 150 or re.search(r"emoji|emoticon|avatar|profilepicture|personal-expressions", src, re.I):
                continue
            im.scroll_into_view_if_needed()
            tp.wait_for_timeout(1200)
            name = "%s_%d.png" % (prefixe, len(out))
            # image en taille réelle si possible (sinon capture de l'élément)
            # Teams n'affiche qu'une vignette : on essaie d'abord l'original (/views/imgo)
            data = im.evaluate("""async e => { try {
                const u = e.currentSrc || e.src; if (!/\\/views\\//.test(u)) return null;
                const o = u.replace(/\\/views\\/[^/?]+/, '/views/imgo');
                const r = await fetch(o, {credentials: 'include'}); if (!r.ok) return null;
                const b = await r.blob(); const bm = await createImageBitmap(b);
                if (bm.width <= (e.naturalWidth || 0)) return null;
                const c = document.createElement('canvas'); c.width = bm.width; c.height = bm.height;
                c.getContext('2d').drawImage(bm, 0, 0); return c.toDataURL('image/png');
              } catch (x) { return null; } }""") or im.evaluate("""e => new Promise(res => { try { const c = document.createElement('canvas'); c.width = e.naturalWidth; c.height = e.naturalHeight;
                c.getContext('2d').drawImage(e, 0, 0); res(c.toDataURL('image/png')); } catch (x) { res(null); } })""")
            path = os.path.join(CAP_IMG_DIR, name)
            if data and data.startswith("data:image/png;base64,"):
                import base64
                with open(path, "wb") as f:
                    f.write(base64.b64decode(data.split(",", 1)[1]))
            else:
                im.screenshot(path=path)
            out.append(name)
            info.append({"image": name, "src": re.sub(r"\?.*", "", src)[:90], "original": bool(data and len(data) > 0)})
        except Exception:
            continue
    _teams_neutral(tp)
    return {"images": out, "infos": info}


def wa_debug(page):
    wp = _wa_page(page)
    wp.wait_for_timeout(3000)
    os.makedirs(CAP_IMG_DIR, exist_ok=True)
    wp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_8_1.png"))
    return wp.evaluate("""() => { const p = document.querySelector('#pane-side'); if (!p) return {pane: false, body: document.body.innerText.slice(0, 400)};
      const sel = ['[role="listitem"]', '[role="row"]', '[role="gridcell"]', '[data-testid="cell-frame-container"]', '[aria-label*="non lu"]', '[aria-label*="unread"]', 'span[aria-label]'];
      const out = {pane: true}; sel.forEach(s => out[s] = p.querySelectorAll(s).length);
      out.labels = [...p.querySelectorAll('span[aria-label]')].slice(0, 15).map(e => e.getAttribute('aria-label'));
      out.rows = [...p.querySelectorAll('[role="listitem"], [role="row"]')].slice(0, 4).map(r => (r.innerText || '').slice(0, 120));
      return out; }""")


def html_pdf(page, html):
    """Transforme une page HTML en PDF A4 paysage (Chromium invisible du mini PC), mis à l'échelle pour tenir en largeur."""
    # sécurité : on retire tout ce qui pourrait agir (scripts, cadres, liens, actions) et la page ne peut rien charger
    # depuis Internet ni contacter Outlook / Focus (même session de navigateur)
    html = re.sub(r"(?is)<(script|iframe|object|embed|frameset)\b.*?</\1\s*>", "", html)
    html = re.sub(r"(?is)</?(script|iframe|object|embed|frame|frameset|link|base|form)\b[^>]*>", "", html)
    html = re.sub(r"(?is)<meta[^>]+http-equiv[^>]*>", "", html)
    html = re.sub(r"(?i)\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", html)
    html = re.sub(r"(?i)(javascript|vbscript)\s*:", "", html)
    p = page.context.new_page()
    try:
        p.route("**/*", lambda r: r.continue_() if r.request.url.startswith(("data:", "about:")) else r.abort())
        p.set_content(html, wait_until="load", timeout=30000)
        w = p.evaluate("() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)")
        sc = max(0.25, min(1.0, 1075.0 / max(1, w)))
        return p.pdf(format="A4", landscape=True, print_background=True, scale=sc,
                     margin={"top": "6mm", "bottom": "6mm", "left": "6mm", "right": "6mm"})
    finally:
        p.close()


# ---------------------------------------------------------------- avis Google du magasin (lecture publique de la fiche Google Maps)
AVIS_JS = r"""() => [...document.querySelectorAll('div[data-review-id][jsaction]')].map(e => {
  const q = s => e.querySelector(s);
  const stars = q('[role="img"][aria-label*="étoile"]') || q('[aria-label*="étoile"]');
  const note = stars ? parseInt((stars.getAttribute('aria-label') || '').match(/\d/)?.[0] || '0') : null;
  const txt = [...e.querySelectorAll('.wiI7pd, [class*="MyEned"] span')].find(x => !x.closest('.CDe7pd'));   // jamais la réponse du magasin
  const nom = q('.d4r55') || q('[class*="d4r55"]');
  const date = q('.rsqaWe') || q('[class*="rsqaWe"]') || q('.xRkPPb');
  const rep = e.querySelector('.CDe7pd') || null;
  return {id: e.getAttribute('data-review-id'), auteur: nom ? nom.innerText.trim() : '', note, date_rel: date ? date.innerText.trim() : '',
          texte: txt ? txt.innerText.trim() : '', reponse: rep ? rep.innerText.trim().slice(0, 600) : ''};
}).filter((x, i, a) => x.id && a.findIndex(y => y.id === x.id) === i)"""


def _date_rel(s, now=None):
    """« il y a 3 semaines » → date approximative (AAAA-MM-JJ)."""
    now = now or datetime.datetime.now()
    s = (s or "").lower().replace("modifié", "").strip()
    m = re.search(r"(\d+|un|une)\s+(minute|heure|jour|semaine|mois|an)", s)
    if not m:
        return now.date().isoformat()
    n = 1 if m.group(1) in ("un", "une") else int(m.group(1))
    if m.group(2) in ("minute", "heure"):   # « il y a 15 heures » lu le matin : c'était hier
        return (now - datetime.timedelta(**{"minutes" if m.group(2) == "minute" else "hours": n})).date().isoformat()
    jours = {"jour": n, "semaine": 7 * n, "mois": 30 * n, "an": 365 * n}[m.group(2)]
    return (now - datetime.timedelta(days=jours)).date().isoformat()


def google_avis(page, requete, depuis, _essai=1):
    """Avis Google de la fiche du magasin, triés « Plus récents », jusqu'à la date « depuis » (AAAA-MM-JJ).
    Dates exactes lues dans les réponses de Google Maps quand c'est possible, sinon date approximative."""
    gp = page.context.new_page()
    corps, urls = [], []

    def on_resp(r):
        try:
            if "listugcposts" in r.url and len(corps) < 100:
                corps.append(r.text())
        except Exception:
            pass
    gp.on("response", on_resp)
    try:
        gp.goto("https://www.google.com/maps/search/" + urllib.parse.quote(requete) + "?hl=fr", wait_until="domcontentloaded", timeout=90000)
        gp.wait_for_timeout(4000)
        if "consent." in gp.url:   # bandeau cookies : on refuse tout (choix le plus respectueux)
            for t in ("Tout refuser", "Reject all"):
                b = gp.get_by_role("button", name=t)
                if b.count():
                    b.first.click()
                    break
            gp.wait_for_timeout(5000)
        # sans compte connecté, Google ne montre que 5 anciens avis et refuse le tri : on s'arrête tout de suite
        # (réponse claire en quelques secondes, et la boîte Outlook n'est pas bloquée pour rien)
        if gp.locator('a[href*="accounts.google.com/ServiceLogin"]').count():
            raise RuntimeError("CONNEXION_GOOGLE")
        if gp.locator("a.hfpxzc").count() and not gp.locator('[role="tab"]').count():
            gp.locator("a.hfpxzc").first.click()
            gp.wait_for_timeout(5000)
        tab = gp.locator('button[role="tab"][aria-label*="Avis"], button[role="tab"]:has-text("Avis"), [role="tab"]:has-text("Avis")')
        if not tab.count():
            tab = gp.locator('button[aria-label*="avis"], button:has-text("avis")')
        if not tab.count():
            raise RuntimeError("Onglet Avis introuvable sur Google Maps : " + gp.inner_text("body")[:300].replace("\n", " "))
        fiche = gp.evaluate(r"""() => { const a = document.querySelector('button[data-item-id="address"]'), n = document.querySelector('div.F7nice');
            return {nom: (document.querySelector('h1') || {}).innerText || '', adresse: a ? (a.getAttribute('aria-label') || a.innerText || '') : '',
                    note: n ? n.innerText.replace(/\s+/g, ' ') : ''}; }""")
        tab.first.click()
        gp.wait_for_timeout(6000)
        fiche["boutons"] = gp.evaluate(r"""() => [...document.querySelectorAll('button,[role=tab],[role=radio],[role=menuitemradio]')].map(b => (b.getAttribute('role') || 'b') + ':' + (b.getAttribute('aria-label') || b.innerText || '').trim().slice(0, 50))
            .filter(x => /avis|trier|récent|pertin|tab:/i.test(x)).slice(0, 40)""")
        fiche["onglet"] = tab.count()
        plus = gp.locator('button:has-text("Voir plus d\'avis"), button[aria-label^="Voir plus d\'avis"]')
        if plus.count():   # vue limitée : la liste complète s'ouvre avec ce bouton
            try:
                plus.first.click(timeout=10000)
                gp.wait_for_timeout(5000)
            except Exception as e:
                log("avis Google : voir plus", e)
        fiche["voir_plus"] = plus.count()
        trie = False
        for _ in range(3):
            try:
                ign = gp.locator('[role="dialog"] button:has-text("Ignorer"):visible, button:text-is("Ignorer"):visible')
                if ign.count():   # fenêtre « Connectez-vous pour profiter de Google Maps » : on la ferme
                    ign.first.click(timeout=5000)
                    gp.wait_for_timeout(1500)
                tri = gp.locator('button[aria-label="Trier les avis"]:visible, button[aria-label*="Trier"]:visible, button:has-text("Trier"):visible')
                tri.first.click(timeout=8000, force=True)
                gp.wait_for_timeout(1500)
                it = gp.locator('[role="menuitemradio"]:has-text("récents"):visible, [role="menuitem"]:has-text("récents"):visible, [role="option"]:has-text("récents"):visible, li:has-text("Plus récents"):visible')
                it.first.click(timeout=8000, force=True)
                gp.wait_for_timeout(4000)
                trie = True
                break
            except Exception as e:
                log("avis Google : tri", e)
                try:
                    os.makedirs(CAP_IMG_DIR, exist_ok=True)
                    gp.screenshot(path=os.path.join(CAP_IMG_DIR, "0_8_%d.png" % _essai))
                except Exception:
                    pass
                fiche["menu"] = gp.evaluate(r"""() => [...document.querySelectorAll('[role=menuitemradio],[role=menuitem],[role=option],[role=menu] *')].map(x => (x.getAttribute('role') || x.tagName) + ':' + (x.innerText || '').trim().slice(0, 30)).filter(x => x.length > 4).slice(0, 15)""")
                gp.keyboard.press("Escape")
                gp.wait_for_timeout(2000)
        avis, stable = {}, 0
        for _ in range(80):
            gp.evaluate("""() => document.querySelectorAll('button.w8nwRe, button[aria-label="Voir plus"], button[jsaction*="review.expandReview"]').forEach(b => { try { b.click(); } catch (e) {} })""")
            n0 = len(avis)
            for a in gp.evaluate(AVIS_JS):
                if a["id"] not in avis or len(a["texte"]) > len(avis[a["id"]]["texte"]):
                    avis[a["id"]] = a
            if trie and avis:   # triés du plus récent au plus ancien : on s'arrête quand on dépasse la date voulue
                dern = list(avis.values())[-1]
                if _date_rel(dern["date_rel"]) < depuis:
                    break
            stable = stable + 1 if len(avis) == n0 else 0
            if stable >= 5:
                break
            gp.evaluate("""() => { const r = document.querySelector('div[data-review-id]'); let el = r;
                while (el && !(el.scrollHeight > el.clientHeight + 50 && getComputedStyle(el).overflowY !== 'visible')) el = el.parentElement;
                if (el) el.scrollTop = el.scrollHeight; }""")
            gp.wait_for_timeout(2500)
        brut = "\n".join(corps)
        for a in avis.values():
            a["date"], a["exacte"] = _date_rel(a["date_rel"]), bool(re.search(r"minute|heure|jour", a["date_rel"] or ""))   # au jour près
            i = brut.find(a["id"])
            if i >= 0:
                m = re.search(r"\b(1[6-9]\d{14})\b", brut[i:i + 4000])
                if m:
                    a["date"] = datetime.datetime.fromtimestamp(int(m.group(1)) / 1e6).date().isoformat()
                    a["exacte"] = True
        if not trie and _essai < 3:   # tri raté (page pas encore prête) : on recommence
            try:
                gp.close()
            except Exception:
                pass
            r2 = google_avis(page, requete, depuis, _essai + 1)
            ids = {a["id"] for a in r2["avis"]}
            r2["avis"] += [a for a in avis.values() if a["id"] not in ids]
            return r2
        google_sauver(page.context)
        return {"avis": list(avis.values()), "reponses_reseau": len(corps), "fiche": fiche, "trie": trie}
    finally:
        try:
            gp.close()
        except Exception:
            pass
