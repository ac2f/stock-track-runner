# -*- coding: utf-8 -*-
"""ihub servis çekirdeği: durum bildirme, düzgün durma, tek kopya.

Projeye kopyalanan tek dosyadır. Yalnızca standart kütüphane kullanır, Python 3.8+ ile çalışır ve
ihub kurulu olmasa da görevini yapar. Projede elle değiştirmeyin; `ihub cekirdek-guncelle <proje>` yeniler.

    import ihub_cekirdek

    with ihub_cekirdek.Servis("ornek", surum="1.0") as s:
        s.hazir("Çalışıyor")
        while not s.durmali(bekle=1.0):
            is_yap()

Kendi ana döngüsü olan programlar (tepsi, web sunucusu) `s.durunca(islev)` ile durdurma işlevini verir.
"""

import json
import os
import signal
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime

CEKIRDEK_SURUMU = "1.0.0"
SEMA = 1
YAZMA_ARALIGI_SN = 10.0  # protokol sınırı 15 saniye
ISTEK_ARALIGI_SN = 0.5  # protokol sınırı 1 saniye
CIKIS_ZATEN_CALISIYOR = 75
_MESAJ_SINIRI = 200


class ZatenCalisiyor(RuntimeError):
    """Aynı servisin başka bir kopyası çalışıyor."""


def varsayilan_dizin(kimlik):
    """ihub'ın da baktığı varsayılan durum klasörü. kimlik: 'proje/servis'."""
    kok = os.environ.get("IHUB_EV")
    if not kok:
        if sys.platform == "win32":
            yerel = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
            kok = os.path.join(yerel, "ihub")
        else:
            durum = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
            kok = os.path.join(durum, "ihub")
    return os.path.join(kok, "durum", *kimlik.split("/"))


class _Kilit(object):
    """Süreç ölünce işletim sisteminin kendiliğinden bıraktığı dosya kilidi."""

    def __init__(self, yol):
        self.yol = yol
        self._f = None

    def al(self):
        f = open(self.yol, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            f.close()
            return False
        self._f = f
        return True

    def birak(self):
        f, self._f = self._f, None
        if f is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except (OSError, IOError):
            pass
        f.close()


class Servis(object):
    """Bir arka plan servisinin ihub ile konuşan yüzü. Bütün yöntemleri iş parçacığı güvenlidir.

    donma_sn: verilirse, ana döngü bu süre boyunca durmali()/iyi()/dikkat()/nabiz() çağırmayınca durum
    "hata" olur. Uzun süren tek bir işi olan veya kendi ana döngüsü olan programlarda vermeyin.
    """

    def __init__(self, kimlik, surum="", donma_sn=None, tek_kopya=True):
        if "/" not in kimlik:
            kimlik += "/ana"
        self.kimlik = os.environ.get("IHUB_SERVIS_KIMLIGI") or kimlik
        self.dizin = os.environ.get("IHUB_DURUM_DIZINI") or varsayilan_dizin(self.kimlik)
        self.baslatma_no = os.environ.get("IHUB_BASLATMA_NO") or uuid.uuid4().hex
        self.ihub_baslatti = "IHUB_BASLATMA_NO" in os.environ
        self.surum = str(surum)
        self.donma_sn = donma_sn
        self.tek_kopya = tek_kopya
        self._durum = "basliyor"
        self._mesaj = "Başlıyor"
        self._port = None
        self._ayrinti = {}
        self._basladi = datetime.now().astimezone()
        self._nabiz = time.monotonic()
        self._dur = threading.Event()
        self._bitti = threading.Event()
        self._uyandir = threading.Event()
        self._yaz_kilidi = threading.Lock()
        self._durum_kilidi = threading.Lock()
        self._durunca = []
        self._kilit = None
        self._is_parcacigi = None
        self._eski_sinyal = None

    # --- yaşam döngüsü

    def basla(self):
        try:
            os.makedirs(self.dizin, exist_ok=True)
        except OSError:
            # Durum klasörü açılamıyorsa program yine de işini yapsın.
            self.dizin = None
        if self.dizin and self.tek_kopya:
            kilit = _Kilit(os.path.join(self.dizin, "kilit"))
            if not kilit.al():
                raise ZatenCalisiyor("%s zaten çalışıyor." % self.kimlik)
            self._kilit = kilit
        self._eski_istegi_sil()
        if sys.platform != "win32" and threading.current_thread() is threading.main_thread():
            self._eski_sinyal = signal.signal(signal.SIGTERM, lambda *_: self.durdur())
        self._yaz()
        self._is_parcacigi = threading.Thread(target=self._calis, name="ihub-cekirdek", daemon=True)
        self._is_parcacigi.start()
        return self

    def bitir(self, hata=None):
        if self._bitti.is_set():
            return
        self._bitti.set()
        self._uyandir.set()
        if self._is_parcacigi and self._is_parcacigi is not threading.current_thread():
            self._is_parcacigi.join(3)
        if hata is None:
            self._ayarla("duruyor", "Durdu")
        else:
            # Yalnız hatanın türü yazılır; iletisinde yol, adres veya anahtar bulunabilir.
            self._ayarla("hata", "Beklenmeyen hata: %s" % type(hata).__name__)
        self._yaz()
        if self._eski_sinyal is not None:
            try:
                signal.signal(signal.SIGTERM, self._eski_sinyal)
            except (ValueError, OSError):
                pass
        if self._kilit:
            self._kilit.birak()

    def __enter__(self):
        return self.basla()

    def __exit__(self, tur, deger, iz):
        temiz = tur is None or tur is KeyboardInterrupt or (tur is SystemExit and not getattr(deger, "code", None))
        self.bitir(None if temiz else deger)
        return False

    # --- durma

    def durmali(self, bekle=0.0):
        """Durma istendi mi? `bekle` saniye uyur, istek gelirse hemen uyanır."""
        self.nabiz()
        sonuc = self._dur.wait(bekle) if bekle else self._dur.is_set()
        self.nabiz()
        return sonuc

    def durunca(self, islev):
        """Durma isteği gelince çağrılacak işlev (örneğin tepsi simgesini kapatan). Başka iş parçacığında çalışır."""
        with self._durum_kilidi:
            gecikti = self._dur.is_set()
            if not gecikti:
                self._durunca.append(islev)
        if gecikti:
            islev()

    def durdur(self):
        """Durma isteğini programın içinden verir."""
        with self._durum_kilidi:
            if self._dur.is_set():
                return
            self._dur.set()
            islevler = list(self._durunca)
        self._ayarla("duruyor", "Duruyor")
        self._uyandir.set()
        for islev in islevler:
            threading.Thread(target=islev, daemon=True).start()

    # --- durum

    def nabiz(self):
        self._nabiz = time.monotonic()

    def hazir(self, mesaj="Çalışıyor", port=None, ayrinti=None):
        self._bildir("iyi", mesaj, port, ayrinti)

    iyi = hazir

    def dikkat(self, mesaj, port=None, ayrinti=None):
        self._bildir("dikkat", mesaj, port, ayrinti)

    def hata(self, mesaj, port=None, ayrinti=None):
        self._bildir("hata", mesaj, port, ayrinti)

    def _bildir(self, durum, mesaj, port, ayrinti):
        self.nabiz()
        if self._dur.is_set():
            return
        if self._ayarla(durum, mesaj, port, ayrinti):
            self._uyandir.set()

    def _ayarla(self, durum, mesaj, port=None, ayrinti=None):
        mesaj = " ".join(str(mesaj).split())[:_MESAJ_SINIRI]
        with self._durum_kilidi:
            yeni = (durum, mesaj, self._port if port is None else port,
                    self._ayrinti if ayrinti is None else dict(ayrinti))
            degisti = yeni != (self._durum, self._mesaj, self._port, self._ayrinti)
            self._durum, self._mesaj, self._port, self._ayrinti = yeni
        return degisti

    # --- arka plan

    def _calis(self):
        son_yazma = time.monotonic()
        while not self._bitti.is_set():
            if self._istek_var():
                self.durdur()
            hemen = self._uyandir.wait(ISTEK_ARALIGI_SN)
            self._uyandir.clear()
            if self._bitti.is_set():
                return
            if hemen or time.monotonic() - son_yazma >= YAZMA_ARALIGI_SN:
                self._yaz()
                son_yazma = time.monotonic()
                if hemen:
                    self._bitti.wait(0.2)  # art arda bildirimler diski yormasın

    def _istek_var(self):
        if not self.dizin or self._dur.is_set():
            return False
        try:
            with open(os.path.join(self.dizin, "dur.istek"), "r", encoding="utf-8-sig") as f:
                return f.read(200).strip() == self.baslatma_no
        except (OSError, IOError, ValueError):
            return False

    def _eski_istegi_sil(self):
        if not self.dizin:
            return
        yol = os.path.join(self.dizin, "dur.istek")
        try:
            with open(yol, "r", encoding="utf-8-sig") as f:
                bizim = f.read(200).strip() == self.baslatma_no
            if not bizim:
                os.unlink(yol)
        except (OSError, IOError, ValueError):
            pass

    def _yaz(self):
        if not self.dizin:
            return
        with self._durum_kilidi:
            durum, mesaj, port, ayrinti = self._durum, self._mesaj, self._port, self._ayrinti
        if (self.donma_sn and durum in ("iyi", "dikkat")
                and time.monotonic() - self._nabiz > self.donma_sn):
            durum, mesaj = "hata", "Ana döngü yanıt vermiyor"
        veri = {
            "sema": SEMA, "kimlik": self.kimlik, "surum": self.surum, "pid": os.getpid(),
            "baslatma_no": self.baslatma_no, "durum": durum, "mesaj": mesaj,
            "zaman": datetime.now().astimezone().isoformat(timespec="seconds"),
            "basladi": self._basladi.isoformat(timespec="seconds"),
            "port": port, "ayrinti": ayrinti, "cekirdek": CEKIRDEK_SURUMU,
        }
        with self._yaz_kilidi:
            gecici = None
            try:
                metin = json.dumps(veri, ensure_ascii=False, default=str)
                fd, gecici = tempfile.mkstemp(prefix=".durum.", dir=self.dizin)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(metin)
                for deneme in range(10):
                    try:
                        os.replace(gecici, os.path.join(self.dizin, "durum.json"))
                        gecici = None
                        break
                    except PermissionError:  # o an okuyan biri var
                        time.sleep(0.02 * (deneme + 1))
            except (OSError, IOError, ValueError):
                pass  # disk dolu veya izin yok: servis işine devam eder
            finally:
                if gecici:
                    try:
                        os.unlink(gecici)
                    except OSError:
                        pass
