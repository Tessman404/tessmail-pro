"""Navigateur Chromium invisible qui garde la session Outlook (boîte pro) ouverte.

Un seul fil (thread) pilote le navigateur ; les autres parties de l'appli lui envoient
des demandes (capture d'écran, clic, frappe, relevé de la boîte, lecture d'un mail).
Lecture seule : l'appli n'envoie, ne déplace et ne supprime jamais rien. Quand un mail
non lu est ouvert pour en lire le texte, il est remis en « non lu » juste après.
"""
import os
import queue
import re
import sys
import threading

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
    lines = list(raw["lines"])
    while lines and len(lines[0]) <= 2:       # initiales de l'avatar
        lines.pop(0)
    if sender and lines and lines[0] == sender:
        lines.pop(0)
    elif not sender and lines:
        sender = lines.pop(0)
    t_idx = next((i for i, l in enumerate(lines) if TIME_RE.match(l)), None)
    if t_idx is None:
        subject, preview = (lines[0] if lines else ""), " ".join(lines[1:])
    else:
        subject = " ".join(l for l in lines[:t_idx] if l not in ("Promotions", "Réunion"))
        preview = " ".join(lines[t_idx + 1:])
        if not date:
            date = lines[t_idx]
    return {
        "id": raw["id"],
        "dossier": folder,
        "expediteur": sender,
        "objet": subject,
        "date": date,
        "apercu": preview[:400],
        "non_lu": raw["label"].startswith("Non lu"),
    }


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
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"])
                self.page = ctx.pages[0] if ctx.pages else ctx.new_page()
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
    for name in ("Prioritaire", "Autres"):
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
    page.wait_for_timeout(1500)
    pane = page.locator('[aria-label="Volet de lecture"]')
    text = (pane.first if pane.count() else body).inner_text(timeout=10000) if (pane.count() or body) else ""
    if was_unread:
        _mark_unread(page, item.first)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:30000]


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
