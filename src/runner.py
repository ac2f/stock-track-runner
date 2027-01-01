"""StockTrack Runner: teklif ise donusturulunce dukkan bilgisayarinda
klasorleri acar.

StockTrack'te bir teklif "Satis/Islemeye Donustur" ile ise donunce, runner
birkac saniye icinde (poll_seconds) bunu gorur ve gunun klasorunde:
  - musteri klasorunu (ozturk-reklam-ltd-sti),
  - teklifteki tabakalarin takim yolu klasorlerini (istifleyerek, uzun
    tabakada p001/p002 ile),
  - tabakanin bir kismi kullanildiysa u1220x900 dosyasini
acar. Klasor adlari Corel eklentisiyle (ac2fJob) aynidir.

Her turda StockTrack'e nabiz gonderir (Ayarlar > Corel entegrasyonu'nda
"runner bagli" gorunur), actigi klasoru teklife bildirir ve durumunu
status.json'a yazar (durum penceresi: status.pyw).

Calistirma:
  pythonw runner.py          arka planda (Windows acilisinda kisayolla)
  python runner.py --check   ayarlari ve sunucu baglantisini dener
  python runner.py --status  calisiyor mu, son klasorler, son hata
  python runner.py --once    bekleyenleri bir kez isler ve cikar
"""
import argparse
import datetime
import json
import logging
import os
import socket
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler

import ihub_cekirdek
from config import Config
from folders import (EMPTY_NOTE, already_done, customer_dir_and_day, day_folder_name, find_day_dir,
                     make_groups, make_materials, marker_was_empty, plan_groups, plan_materials, token,
                     write_marker)
from status import add_recent, describe, now_iso, read_status, write_status
from stocktrack import ServerError, StockTrack

VERSION = "1.5.0"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
STATUS_PATH = os.path.join(BASE_DIR, "status.json")
# Durum penceresindeki "Simdi bak" bu dosyayi birakir; runner beklemeyi keser.
POKE_PATH = os.path.join(BASE_DIR, "poll.now")
LOCK_PATH = os.path.join(BASE_DIR, ".lock")
MUTEX_NAME = "Global\\StockTrackRunner" + ("-ihub-deneme" if os.environ.get("IHUB_YALITILMIS") else "")
PAGE = 50
KEEP_DONE_DAYS = 3
# Bu kadar geriye, bu aralikla yeniden bakilir: internet kesikken ana sunucuda
# (ya da yerelde) donusen is, daha yeni bir is acildiktan SONRA gorunebilir.
# KEEP_DONE_DAYS'ten kisa olmali: islenenler kimliginden taninip atlanir.
LOOK_BACK_DAYS = 2
LOOK_BACK_EVERY_SECONDS = 600
PING_EVERY_SECONDS = 600
HOST = (os.environ.get("COMPUTERNAME") or socket.gethostname() or "bilgisayar")[:120]

logger = logging.getLogger("stocktrack_runner")


def setup_logger(log_file, console=False):
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(os.path.join(BASE_DIR, log_file), maxBytes=200_000,
                             backupCount=1, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    if console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)


def one_line(text, limit=300):
    """Gunluge yazilan metin: tek satir, en cok `limit` harf. Acilan klasorlerin
    listesi durum penceresindedir (status.json), gunlukte birikmez."""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit - 3] + "..."


def parse_time(iso):
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def local_date(iso):
    return parse_time(iso).astimezone().date()


class State:
    """Nereye kadar bakildigi (cursor), islenen tekliflerin kimlikleri ve
    sunucuya henuz bildirilemeyen klasorler. Ayni teklif iki kez islenmez;
    asil guvence musteri klasorundeki isarettir (.stocktrack), ayni klasoru
    paylasan iki bilgisayar icin de."""

    def __init__(self, path):
        self.path = path
        self.cursor = None
        # Ilk bakilan an: geriye bakis bundan oncesine gitmez.
        self.floor = None
        self.looked_back = None
        self.done = {}
        self.unreported = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.cursor = data.get("cursor")
            self.floor = data.get("floor") or self.cursor
            self.done = data.get("done") or {}
            self.unreported = data.get("unreported") or {}
        except (OSError, ValueError):
            pass

    def save(self):
        if self.cursor:
            limit = parse_time(self.cursor) - datetime.timedelta(days=KEEP_DONE_DAYS)
            self.done = {k: v for k, v in self.done.items() if parse_time(v) >= limit}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"cursor": self.cursor, "floor": self.floor, "done": self.done, "unreported": self.unreported}, f, indent=2)
        os.replace(tmp, self.path)


def start_of_today_iso():
    """Ilk calistirmada bugunun basindan baslanir: gecmisteki butun donusmus
    teklifler icin klasor acilmaz, bugunkuler kacmaz."""
    now = datetime.datetime.now().astimezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(datetime.timezone.utc).isoformat()


def look_from(state):
    """Isler hangi andan sorulur: cursor; arada bir LOOK_BACK_DAYS geriden."""
    now = time.monotonic()
    if state.looked_back is not None and now - state.looked_back < LOOK_BACK_EVERY_SECONDS:
        return state.cursor
    back = parse_time(state.cursor) - datetime.timedelta(days=LOOK_BACK_DAYS)
    return max(back, parse_time(state.floor or state.cursor)).isoformat()


def process_job(job, cfg, rule, requested=False, shop=None):
    """Bir teklifin klasorlerini acar. (musteri klasoru, yapilanlar, sorunlar).
    Kesilecek tabakalar takim yolu klasorune (sonda F<gun>.<sahip>.<tur>-<renk>
    belirteci), kesimsiz malzeme satisi malzeme-F... klasorune m dosyasi
    olarak. `shop`: dukkanin StockTrack'teki klasor ayarlari (kod, malzeme
    satisina klasor). `requested`: StockTrack'ten yeniden istendi; isaret
    varsa yine atlanir, yalniz o tur hic tabaka acilmamis ve simdi tabaka
    varsa yeniden acilir."""
    shop = shop or {}
    root = rule["base_dir"]
    cdir, day = customer_dir_and_day(root, rule, job["customerFolder"],
                                     local_date(job["createdAt"]), local_date(job["convertedAt"]))
    code = token(job.get("shopCode") or shop.get("code")) or "isletme"
    sheets = job.get("sheets") or []
    with_materials = job.get("materialSaleFolders", shop.get("materialSaleFolders", True)) is not False
    plan = plan_groups(sheets, code)
    mplan = plan_materials(sheets, code) if with_materials else []
    if already_done(cdir, job["id"]):
        if not (requested and (plan or mplan) and marker_was_empty(cdir, job["id"])):
            return cdir, ["zaten acilmis (isaret var)"], []
    header = "Quote %s  %s\n" % (job["quoteNo"], local_date(job["createdAt"]).isoformat())
    report, problems = make_groups(cdir, plan, cfg.group_separator(), cfg.long_sheet_mm(), header, day)
    if mplan:
        r2, p2 = make_materials(cdir, mplan, header, day, job["quoteNo"])
        report += r2
        problems += p2
    if not plan and not mplan:
        report.append(EMPTY_NOTE)
    write_marker(cdir, job, report + problems)
    for p in problems:
        logger.warning("%s: %s", job["quoteNo"], one_line(p))
    return cdir, report, problems


def handle_job(job, cfg, rule, state, status=None, requested=False, shop=None):
    """Klasorleri acar, bildirilecekler listesine ve son islere ekler."""
    cdir, report, problems = process_job(job, cfg, rule, requested, shop)
    logger.info("%s -> %s (%d islem%s)", job["quoteNo"], cdir, len(report),
                ", %d uyari" % len(problems) if problems else "")
    state.done[job["id"]] = job["convertedAt"]
    state.unreported[job["id"]] = {
        "host": HOST,
        "folder": cdir[:500],
        "report": [r[:500] for r in report[:50]],
        "problems": [p[:500] for p in problems[:20]],
        "at": now_iso(),
    }
    if status is not None:
        add_recent(status, {
            "quoteId": job["id"],
            "quoteNo": job["quoteNo"],
            "shop": (shop or {}).get("shopName") or "",
            "customer": job.get("customerLabel") or job.get("customerFolder"),
            "folder": cdir,
            "at": now_iso(),
            "note": "; ".join(problems) or ("; ".join(report[:1]) if report else ""),
            "items": [r.strip()[:300] for r in (problems + report)[:30]],
        })
    if cfg["open_explorer"] and os.name == "nt":
        subprocess.Popen(["explorer.exe", cdir])
    return cdir


def poll_once(cfg, state, api, status=None, errors=None, rule=None, shop=None):
    """Bekleyen donusumleri isler; islenen sayisi. Sunucu ya da klasor
    hatasinda durur, sira bozulmasin diye kalanlar bir sonraki tura kalir."""
    rule = rule or cfg.day_rule()
    if not rule:
        msg = ("Gun klasoru bilinmiyor: Corel eklentisinde ya da CDR Auto Renamer'da gun klasoru "
               "kokunu ayarlayin ya da config.json'da day_folders.base_dir yazin.")
        if errors is not None:
            errors.append(msg)
        return 0
    if not state.cursor:
        state.cursor = state.floor = start_of_today_iso()
        state.save()
    count = 0
    since = look_from(state)
    back = since != state.cursor or state.looked_back is None
    while True:
        jobs = api.jobs(since, PAGE)
        fresh = [j for j in jobs if j["id"] not in state.done]
        for job in fresh:
            try:
                handle_job(job, cfg, rule, state, status, shop=shop)
            except OSError as exc:
                msg = "%s icin klasor acilamadi: %s (bir sonraki turda yeniden)" % (job["quoteNo"], exc)
                if errors is not None:
                    errors.append(msg)
                return count
            state.cursor = max(state.cursor, job["convertedAt"], key=parse_time)
            state.save()
            count += 1
        if len(jobs) < PAGE:
            if back:
                state.looked_back = time.monotonic()
            return count
        # sonraki sayfa: bu sayfanin son aninda (dahil) baslar; sayfa tek ana
        # dusen tekliflerle doluysa bir milisaniye ileriden
        last = max((j["convertedAt"] for j in jobs), key=parse_time)
        if parse_time(last) <= parse_time(since):
            last = (parse_time(since) + datetime.timedelta(milliseconds=1)).isoformat()
        since = last


def poll_requested(cfg, state, api, status=None, errors=None, rule=None, shop=None):
    """StockTrack ekranindan "klasorleri yeniden iste" denen teklifler.
    Daha once islenmis olsa da bakilir; musteri klasorundeki isaret
    varsa ikinci kez istiflenmez, yalniz klasor yeniden bildirilir."""
    rule = rule or cfg.day_rule()
    if not rule:
        return 0
    count = 0
    for job in api.requested_jobs():
        if job["id"] in state.unreported:
            continue  # acildi, bildirimi bekliyor
        try:
            handle_job(job, cfg, rule, state, status, requested=True, shop=shop)
        except OSError as exc:
            msg = "%s icin klasor acilamadi: %s" % (job["quoteNo"], exc)
            if errors is not None:
                errors.append(msg)
            break
        state.save()
        count += 1
    return count


def flush_reports(state, api):
    """Acilan klasorleri StockTrack'e bildirir; ulasilamazsa sonraki tura."""
    sent = 0
    limit = datetime.datetime.now().astimezone() - datetime.timedelta(days=KEEP_DONE_DAYS)
    for quote_id, payload in list(state.unreported.items()):
        try:
            if parse_time(payload.get("at") or now_iso()) < limit:
                del state.unreported[quote_id]
                continue
        except ValueError:
            pass
        body = {k: v for k, v in payload.items() if k != "at"}
        try:
            api.report_folders(quote_id, body)
        except ServerError as exc:
            if "HTTP 404" in str(exc) or "HTTP 400" in str(exc):
                # teklif silinmis ya da sunucu bu ucu bilmiyor: tekrar denemenin yararı yok
                logger.warning("klasor bildirilemedi (%s): %s", quote_id, one_line(exc))
                del state.unreported[quote_id]
                continue
            raise
        del state.unreported[quote_id]
        sent += 1
    if sent:
        state.save()
    return sent


def lock_held():
    """Bu bilgisayarda bir runner calisiyor mu (tekil-calisma kilidi)."""
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, MUTEX_NAME)  # SYNCHRONIZE
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    import fcntl
    try:
        f = open(LOCK_PATH, "a")
    except OSError:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return True
    fcntl.flock(f, fcntl.LOCK_UN)
    f.close()
    return False


def single_instance():
    """Ayni bilgisayarda ikinci runner calismasin (acilis + elle baslatma)."""
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return handle
    import fcntl
    f = open(LOCK_PATH, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return f


def today_path(rule):
    if not rule:
        return ""
    today = datetime.date.today()
    d = find_day_dir(rule["base_dir"], today, rule["date_format"], rule["separator"])
    return d or os.path.join(rule["base_dir"], day_folder_name(today, rule["date_format"], rule["separator"]))


def check(cfg):
    print("Runner %s, bilgisayar: %s" % (VERSION, HOST))
    print("Ayar dosyasi:  %s" % CONFIG_PATH)
    addon = cfg.addon()
    print("Corel eklentisi ayarlari: %s" % (", ".join(sorted(addon)) if addon else "bulunamadi"))
    profiles = cfg.profiles()
    ok = True
    roots = {}
    for prof in profiles:
        if len(profiles) > 1:
            print("")
            print("== Dukkan: %s" % (prof["name"] or "(adsiz)"))
        if not prof["enabled"]:
            print("Durum:         kapali (config.json'da enabled=false)")
            continue
        print("Sunucu:        %s  (kaynak: %s)" % (prof["server"] or "YOK", prof["source"]))
        print("Yerel sunucu:  %s" % (prof["fallback"] or "yok (ana sunucuya ulasilamazsa bekler)"))
        if not prof["api_key"]:
            print("Anahtar:       YOK - StockTrack > Ayarlar > Corel entegrasyonu'ndaki anahtari")
            print("               Corel eklentisine ya da config.json'a yazin.")
            ok = False
            continue
        api = StockTrack(prof["server"], prof["api_key"], fallback=prof["fallback"])
        settings = None
        try:
            print("Baglanti:      baglandi -> %s" % api.ping())
            settings = api.folder_settings()
        except ServerError as exc:
            print("Baglanti:      %s" % exc)
            ok = False
        if settings:
            print("Klasor ayari:  %s; kod %s; malzeme satisina klasor %s" % (
                "ACIK" if settings.get("enabled", True) else "KAPALI (StockTrack'te)",
                settings.get("code") or "-", "evet" if settings.get("materialSaleFolders", True) else "hayir"))
        rule = cfg.day_rule(prof["base_dir"], (settings or {}).get("dayRoot"), prof["uses_addon"] or len(profiles) == 1)
        if rule:
            today = datetime.date.today()
            d = find_day_dir(rule["base_dir"], today, rule["date_format"], rule["separator"])
            print("Gun klasoru:   %s  (kaynak: %s)" % (rule["base_dir"], rule["source"]))
            print("Bugun:         %s%s" % (today_path(rule), "" if d else "  (henuz yok, ilk iste acilir)"))
            if not os.path.isdir(rule["base_dir"]):
                print("               UYARI: bu klasor yok; ilk iste olusturulacak.")
            if rule.get("warning"):
                print("Uyari:         %s" % rule["warning"])
            other = roots.get(os.path.normcase(rule["base_dir"]))
            if other is not None:
                print("Uyari:         %s ile ayni gun klasoru; dukkanlara ayri kok verin." % (other or "ilk dukkan"))
            roots[os.path.normcase(rule["base_dir"])] = prof["name"]
        else:
            ok = False
            print("Gun klasoru:   BILINMIYOR - StockTrack'te dukkanin gun klasoru kokunu, Corel eklentisinde")
            print("               ya da config.json'da day_folders.base_dir'i yazin.")
        if settings is not None or ok:
            try:
                api.jobs(start_of_today_iso(), 1)
                print("Is listesi:    tamam (sunucu runner'i destekliyor)")
            except ServerError as exc:
                print("Is listesi:    %s" % exc)
                ok = False
    print("")
    running = lock_held()
    print("Calisiyor mu:  %s" % ("evet" if running else "HAYIR - Windows acilisinda baslar ya da durum penceresinden baslatin"))
    print("Hatirlatma:    klasorler teklif ISE DONUSTURULUNCE acilir (teklif olusturulunca degil).")
    return 0 if ok else 1


def print_status():
    for line in describe(read_status(STATUS_PATH), lock_held()):
        print(line)
    return 0


def report(service, status):
    """ihub'da gorunen durum; durum penceresindeki (status.pyw) ile ayni bilgi."""
    if status.get("error"):
        service.dikkat(status["error"])
    elif status.get("note"):
        service.iyi(status["note"])
    elif status.get("dayRootWarning"):
        service.dikkat(status["dayRootWarning"])
    elif not all(e.get("connected") for e in status.get("shops") or [status]):
        service.dikkat("StockTrack'e bagli degil")
    else:
        service.iyi("Bagli: %s" % (status.get("shopName") or status.get("server") or "StockTrack"))


def wait(seconds, service):
    """poll_seconds kadar bekler; "Simdi bak" dosyasi ya da durma istegi gelirse hemen doner."""
    end = time.time() + seconds
    while time.time() < end and not service.durmali():
        if os.path.exists(POKE_PATH):
            try:
                os.remove(POKE_PATH)
            except OSError:
                pass
            return
        service.durmali(bekle=1)


def main():
    ap = argparse.ArgumentParser(description="StockTrack Runner")
    ap.add_argument("--check", action="store_true", help="ayarlari ve baglantiyi dene")
    ap.add_argument("--status", action="store_true", help="calisiyor mu, son klasorler, son hata")
    ap.add_argument("--once", action="store_true", help="bekleyenleri bir kez isle ve cik")
    args = ap.parse_args()

    cfg = Config(CONFIG_PATH)
    if args.check:
        sys.exit(check(cfg))
    if args.status:
        sys.exit(print_status())

    setup_logger(cfg["log_file"], console=args.once)
    lock = single_instance()
    if lock is None:
        logger.info("Runner zaten calisiyor; bu kopya kapaniyor.")
        if args.once:
            print("Runner zaten calisiyor.")
        return ihub_cekirdek.CIKIS_ZATEN_CALISIYOR
    state = State(STATE_PATH)
    status = read_status(STATUS_PATH)
    status.update({"version": VERSION, "pid": os.getpid(), "host": HOST, "startedAt": now_iso(),
                   "error": None, "connected": False})
    for prof in cfg.profiles():
        rule = cfg.day_rule(prof["base_dir"], None, prof["uses_addon"] or len(cfg.profiles()) == 1)
        logger.info("StockTrack Runner %s basliyor: %s%s, sunucu %s (%s), gun klasoru %s (%s)",
                    VERSION, HOST, (" [%s]" % prof["name"]) if prof["name"] else "",
                    prof["server"] or "YOK", prof["source"],
                    rule["base_dir"] if rule else "BILINMIYOR", rule["source"] if rule else "-")

    loop = Loop(cfg, state, status)
    if args.once:
        loop.tick()
        for line in describe(status, True):
            print(line)
        return 0
    try:
        # donma_sn: bir tur ag beklemeleriyle uzayabilir; bu kadar surerse takilmis demektir.
        with ihub_cekirdek.Servis("stock-track-runner", surum=VERSION, donma_sn=900) as service:
            while not service.durmali():
                poll = loop.tick()
                report(service, status)
                wait(poll, service)
    except ihub_cekirdek.ZatenCalisiyor:
        return ihub_cekirdek.CIKIS_ZATEN_CALISIYOR
    logger.info("Runner durduruldu")
    return 0


class ShopRunner:
    """Bir dukkanin klasor olusturucusu: kendi anahtari, durum dosyasi
    (nereye kadar bakildi), gun klasoru, StockTrack'teki klasor ayarlari ve
    nabzi. Bir bilgisayar birden cok dukkana klasor acarsa her biri ayri."""

    def __init__(self, cfg, profile, state=None):
        self.cfg = cfg
        self.profile = profile
        sid = profile["id"]
        self.state = state or State(STATE_PATH if not sid else os.path.join(BASE_DIR, "state-%s.json" % sid))
        self.last_error = None
        self.last_ping = 0.0
        self.settings = None
        self.shop_name = ""

    def tick(self, poll, status, single):
        """Bir tur; bu dukkanin durum satiri (dict)."""
        cfg, prof, state = self.cfg, self.profile, self.state
        entry = {"name": prof["name"], "server": prof["server"], "serverSource": prof["source"]}
        errors = []
        rule = None
        if not prof["enabled"]:
            errors.append("config.json'da bu dukkan kapali (enabled=false)")
        elif not cfg["enabled"]:
            errors.append("config.json'da enabled=false: runner duraklatildi")
        elif not prof["api_key"]:
            errors.append("Anahtar yok: StockTrack > Ayarlar > Corel entegrasyonu'ndaki anahtari "
                          "Corel eklentisine ya da config.json'a yazin")
        else:
            api = StockTrack(prof["server"], prof["api_key"], fallback=prof["fallback"])
            was_connected = entry_connected(status, prof, single)
            try:
                if not was_connected or time.time() - self.last_ping > PING_EVERY_SECONDS:
                    self.shop_name = api.ping()
                    # StockTrack'teki dukkan ayari: kapali mi, kod, gun klasoru koku.
                    self.settings = api.folder_settings()
                    self.last_ping = time.time()
                settings = dict(self.settings or {})
                settings.setdefault("shopName", self.shop_name)
                rule = cfg.day_rule(prof["base_dir"], settings.get("dayRoot"), prof["uses_addon"] or single)
                if self.settings and self.settings.get("enabled") is False:
                    entry["note"] = "StockTrack'te bu dukkanin klasor olusturucusu kapali"
                elif not rule:
                    errors.append("Gun klasoru bilinmiyor: StockTrack'te dukkanin gun klasoru kokunu, Corel "
                                  "eklentisinde ya da CDR Auto Renamer'da gun klasoru kokunu ayarlayin ya da "
                                  "config.json'da day_folders.base_dir yazin.")
                else:
                    n = poll_once(cfg, state, api, status, errors, rule, settings)
                    n += poll_requested(cfg, state, api, status, errors, rule, settings)
                    if n:
                        logger.info("%s%d teklif icin klasorler acildi",
                                    (prof["name"] + ": ") if prof["name"] else "", n)
                flush_reports(state, api)
                if not was_connected and self.last_error:
                    logger.info("Sunucuya yeniden ulasildi")
                entry["connected"] = True
                # Yanit yerel sunucudan geldiyse durum penceresinde gorunsun.
                entry["via"] = api.via
            except ServerError as exc:
                entry["connected"] = False
                errors.append(str(exc))
            try:
                api.heartbeat({
                    "host": HOST,
                    "version": VERSION,
                    "startedAt": status.get("startedAt"),
                    "pollSeconds": poll,
                    "dayRoot": rule["base_dir"] if rule else None,
                    "dayRootSource": rule["source"] if rule else None,
                    "error": "; ".join(errors)[:2000] or None,
                })
            except ServerError:
                pass  # baglanti hatasi zaten yukarida yazildi
        if rule is None and prof["enabled"] and not prof["api_key"]:
            rule = cfg.day_rule(prof["base_dir"], None, prof["uses_addon"] or single)
        error = "; ".join(errors) or None
        # ayni hatayi her turda tekrar yazma
        if error and error != self.last_error:
            logger.warning("%s%s", (prof["name"] + ": ") if prof["name"] else "", one_line(error))
        self.last_error = error
        entry.update({
            "shopName": self.shop_name or (self.settings or {}).get("shopName"),
            "folderCode": (self.settings or {}).get("code"),
            "dayRoot": rule["base_dir"] if rule else None,
            "dayRootSource": rule["source"] if rule else None,
            "dayRootWarning": rule.get("warning") if rule else None,
            "today": today_path(rule),
            "error": error,
            "pendingReports": len(state.unreported),
        })
        entry.setdefault("connected", False)
        return entry


def entry_connected(status, prof, single):
    if single:
        return status.get("connected")
    for e in status.get("shops") or []:
        if e.get("name") == prof["name"]:
            return e.get("connected")
    return False


class Loop:
    """Bir tur: ayarlari tazele, her dukkanin islerini isle, bildir, nabiz
    gonder, durumu yaz. Tek dukkanda durum dosyasi eskisi gibidir; birden
    cok dukkanda ilk dukkanin satiri ustte, hepsi "shops" altinda."""

    def __init__(self, cfg, state, status, status_path=None):
        self.cfg = cfg
        self.state = state
        self.status = status
        self.status_path = status_path or STATUS_PATH
        self.runners = {}

    def _runners(self):
        profiles = self.cfg.profiles()
        out = []
        for i, prof in enumerate(profiles):
            key = (prof["id"], prof["api_key"])
            r = self.runners.get(key)
            if r is None:
                r = ShopRunner(self.cfg, prof, self.state if i == 0 else None)
                self.runners[key] = r
            r.profile = prof
            out.append(r)
        return out

    def tick(self):
        cfg, status = self.cfg, self.status
        cfg.reload_if_changed()
        poll = max(5, int(cfg["poll_seconds"] or 30))
        runners = self._runners()
        single = len(runners) == 1
        entries = [r.tick(poll, status, single) for r in runners]
        # Iki dukkan ayni gun klasorune yaziyorsa uyar (her dukkanin klasoru ayri olmali).
        seen = {}
        for e in entries:
            root = os.path.normcase(e.get("dayRoot") or "")
            if root and root in seen and not single:
                e["dayRootWarning"] = ("%s ile ayni gun klasoru; StockTrack'te ya da config.json'da "
                                       "dukkanlara ayri kok verin" % (seen[root] or "ilk dukkan"))
            seen.setdefault(root, e.get("name"))
        first = entries[0]
        status.update({
            "pollSeconds": poll,
            "server": first.get("server"),
            "serverSource": first.get("serverSource"),
            "dayRoot": first.get("dayRoot"),
            "dayRootSource": first.get("dayRootSource"),
            "dayRootWarning": first.get("dayRootWarning"),
            "today": first.get("today"),
            "connected": first.get("connected"),
            "via": first.get("via"),
            "shopName": first.get("shopName"),
            "folderCode": first.get("folderCode"),
            "note": first.get("note"),
        })
        if single:
            status.pop("shops", None)
            status["error"] = first.get("error")
        else:
            status["shops"] = entries
            errs = ["%s: %s" % (e.get("name") or e.get("shopName") or "?", e["error"]) for e in entries if e.get("error")]
            status["error"] = "; ".join(errs) or None
        status["pendingReports"] = sum(e.get("pendingReports") or 0 for e in entries)
        status["lastLoopAt"] = now_iso()
        write_status(self.status_path, status)
        return poll


if __name__ == "__main__":
    sys.exit(main())
