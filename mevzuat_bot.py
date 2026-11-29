#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mevzuat_bot.py - Türk mevzuatını (yürürlükteki + mülga, güncel + eski sürümler) toplu indirir
ve emsal sitesi için madde madde ayrılmış veri dosyası üretir.

Kaynaklar (--kaynak):
  guncel  : mevzuat.gov.tr - yürürlükteki mevzuatın güncel metni (.doc, .pdf, .html).
            --guncelle-gun N ile her N günde bir metin yeniden kontrol edilir; değişen
            mevzuat yeniden indirilir ve değişiklik kaydı tutulur.
  adalet  : mevzuat.adalet.gov.tr (bedesten) - aynı türler + "Mülga Mevzuat" kategorisi.
  arsiv   : Internet Archive - mevzuat.gov.tr / mevzuat.basbakanlik.gov.tr adreslerinin
            yıllar içindeki kopyaları = eski sürümler ve siteden silinmiş mülga metinler.
  katalog : tüm durum dosyalarından katalog.csv üretir.
  toplu   : parça dosyalarını birleştirip maddeler_guncel.jsonl.gz ve
            maddeler_surumler.jsonl.gz üretir (emsal sitesi / vektör dizini için).

Kaldığı yerden devam eder (durum_<kaynak>.sqlite). GitHub Actions'ta --bulut ve --sure ile
çalışır: dosyalar her çalışmadan sonra Drive'a taşındığı için durum dosyasına güvenilir.
"""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("Önce kurun:  pip install requests")

__version__ = "2.1"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

log = logging.getLogger("mevzuat_bot")

# --------------------------------------------------------------------------------------
# Sabitler
# --------------------------------------------------------------------------------------

MBS = "https://www.mevzuat.gov.tr"
MBS_LISTE = MBS + "/Anasayfa/MevzuatDatatable"

MBS_TURLER = {
    "Kanun": "kanunlar",
    "CumhurbaskaniKararnameleri": "cb_kararnameleri",
    "CumhurbaskanligiVeBakanlarKuruluYonetmelik": "cb_ve_bk_yonetmelikleri",
    "CumhurbaskaniKararlari": "cb_kararlari",
    "CumhurbaskanligiGenelgeleri": "cb_genelgeleri",
    "KHK": "khk",
    "Tuzuk": "tuzukler",
    "KurumVeKurulusYonetmeligi": "kurum_ve_universite_yonetmelikleri",
    "Teblig": "tebligler",
}

TUR_KODLARI = {
    "1": "kanunlar", "2": "tuzukler", "4": "khk", "7": "kurum_yonetmelikleri",
    "9": "tebligler", "19": "cb_kararnameleri", "20": "cb_kararlari",
    "21": "cb_yonetmelikleri", "22": "cb_genelgeleri",
}

BEDESTEN = "https://bedesten.adalet.gov.tr/mevzuat"
BEDESTEN_HEADERS = {
    "Accept": "*/*",
    "Content-Type": "application/json; charset=utf-8",
    "AdaletApplicationName": "UyapMevzuat",
    "Origin": "https://mevzuat.adalet.gov.tr",
    "Referer": "https://mevzuat.adalet.gov.tr/",
}
ADALET_TURLER = ["KANUN", "CB_KARARNAME", "YONETMELIK", "CB_YONETMELIK", "CB_KARAR",
                 "CB_GENELGE", "KHK", "TUZUK", "KKY", "UY", "TEBLIGLER", "MULGA"]

CDX = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web/{ts}id_/{url}"
ARSIV_ONEKLERI = [
    "mevzuat.gov.tr/MevzuatMetin/",
    "mevzuat.gov.tr/Metin.Aspx",
    "mevzuat.gov.tr/anasayfa/MevzuatFihristDetayIframe",
    "mevzuat.basbakanlik.gov.tr/Metin.Aspx",
    "mevzuat.basbakanlik.gov.tr/MevzuatMetin/",
]

# --------------------------------------------------------------------------------------
# Süre sınırı (GitHub Actions işi 6 saatte kesilir)
# --------------------------------------------------------------------------------------

class SureDoldu(Exception):
    pass


SON_AN: float | None = None


def sure_kontrol() -> None:
    if SON_AN is not None and time.monotonic() > SON_AN:
        raise SureDoldu()


def simdi() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------------------
# Yardımcılar
# --------------------------------------------------------------------------------------

_TR = str.maketrans("çğıöşüÇĞİÖŞÜâîûÂÎÛ", "cgiosuCGIOSUaiuAIU")


def slug(metin: str | None, uzunluk: int = 60) -> str:
    metin = (metin or "").translate(_TR)
    metin = unicodedata.normalize("NFKD", metin).encode("ascii", "ignore").decode()
    metin = re.sub(r"[^A-Za-z0-9]+", "_", metin).strip("_").lower()
    return metin[:uzunluk].rstrip("_") or "adsiz"


def guvenli(metin) -> str:
    return re.sub(r"[^\w.\-]+", "_", str(metin or "")).strip("_") or "x"


def tr_upper(s: str) -> str:
    return s.replace("i", "İ").replace("ı", "I").upper()


def uzanti_bul(veri: bytes, varsayilan: str) -> str:
    bas = veri[:512].lstrip()
    if bas.startswith(b"%PDF"):
        return "pdf"
    if bas.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "doc"
    if bas.startswith(b"PK\x03\x04"):
        return "docx"
    if bas.startswith(b"{\\rtf"):
        return "rtf"
    if bas.lower().startswith(b"mime-version"):
        return "mht"
    kucuk = bas.lower()
    if kucuk.startswith(b"<!doctype html") or b"<html" in kucuk or b"<p" in kucuk or b"<div" in kucuk:
        return "html"
    return varsayilan


def hata_sayfasi_mi(veri: bytes, son_url: str = "") -> bool:
    if "errorpage" in son_url.lower():
        return True
    bas = veri[:20000].lower()
    return (b"sayfa bulunamad" in bas and b"404" in bas) or len(veri) < 200


def tarih_yyyymmdd(t: str | None) -> str | None:
    if not t:
        return None
    m = re.match(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", str(t).strip())
    if m:
        return f"{m.group(3)}{int(m.group(2)):02d}{int(m.group(1)):02d}"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(t).strip())
    return f"{m.group(1)}{m.group(2)}{m.group(3)}" if m else None


def kod_adresten(url: str | None) -> str | None:
    if not url:
        return None
    q = {k.lower(): v[0] for k, v in parse_qs(urlparse(url).query).items()}
    if q.get("mevzuatno") and q.get("mevzuattur"):
        return f"{q['mevzuattur']}.{q.get('mevzuattertip', '5')}.{q['mevzuatno']}"
    return None


def kod_coz(original: str) -> tuple[str | None, str | None]:
    p = urlparse(original)
    yol, sorgu = p.path, p.query
    m = re.search(r"/MevzuatMetin/CumhurbaskanligiGenelgeleri/([^/]+?)\.(\w+)$", yol, re.I)
    if m:
        return f"genelge.{m.group(1)}", m.group(2).lower()
    m = re.search(r"/MevzuatMetin/(\d+)\.(\d+)\.([\w\-]+)\.(\w+)$", yol, re.I)
    if m:
        return f"{m.group(1)}.{m.group(2)}.{m.group(3)}", m.group(4).lower()
    q = {k.lower(): v[0] for k, v in parse_qs(sorgu).items()}
    if "metin.aspx" in yol.lower() and q.get("mevzuatkod"):
        m = re.match(r"(\d+)\.(\d+)\.([\w\-]+)", q["mevzuatkod"])
        if m:
            return f"{m.group(1)}.{m.group(2)}.{m.group(3)}", "html_eski"
    if "mevzuatfihristdetayiframe" in yol.lower() and q.get("mevzuatno"):
        return f"{q.get('mevzuattur', '?')}.{q.get('mevzuattertip', '5')}.{q['mevzuatno']}", "html"
    return None, None


def tur_klasoru(kod: str) -> str:
    if kod.startswith("genelge."):
        return "cb_genelgeleri"
    return TUR_KODLARI.get(kod.split(".")[0], "tur_" + guvenli(kod.split(".")[0]))


def json_yaz(yol: Path, veri) -> None:
    yol.parent.mkdir(parents=True, exist_ok=True)
    yol.write_text(json.dumps(veri, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


# --------------------------------------------------------------------------------------
# Metin çıkarma ve madde ayrıştırma
# --------------------------------------------------------------------------------------

_BLOK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table",
         "td", "th", "ul", "ol", "section", "article", "blockquote"}
_ATLA = {"script", "style", "head", "title", "noscript"}


class _MetinAyirici(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parca: list[str] = []
        self.atla = 0

    def handle_starttag(self, tag, attrs):
        if tag in _ATLA:
            self.atla += 1
        elif tag in _BLOK:
            self.parca.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOK:
            self.parca.append("\n")

    def handle_endtag(self, tag):
        if tag in _ATLA:
            self.atla = max(0, self.atla - 1)
        elif tag in _BLOK:
            self.parca.append("\n")

    def handle_data(self, data):
        if not self.atla:
            self.parca.append(data)


def _coz(veri: bytes) -> str:
    m = re.search(rb'charset=["\']?([\w\-]+)', veri[:3000], re.I)
    adaylar = ([m.group(1).decode("ascii", "ignore")] if m else []) + ["utf-8", "cp1254"]
    for kod in adaylar:
        try:
            return veri.decode(kod)
        except (LookupError, UnicodeDecodeError):
            continue
    return veri.decode("utf-8", "replace")


def satirlara_bol(metin: str) -> list[str]:
    satirlar = (re.sub(r"[ \t ​]+", " ", s).strip() for s in metin.splitlines())
    return [s for s in satirlar if s]


def html_satirlar(veri: bytes) -> list[str]:
    p = _MetinAyirici()
    p.feed(_coz(veri))
    p.close()
    return satirlara_bol("".join(p.parca))


def doc_satirlar(yol: Path) -> list[str] | None:
    """Word 97 .doc -> satırlar (antiword kuruluysa)."""
    if not shutil.which("antiword"):
        return None
    try:
        r = subprocess.run(["antiword", "-m", "UTF-8.txt", "-w", "0", str(yol)],
                           capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    return satirlara_bol(r.stdout.decode("utf-8", "replace"))


def metin_ozeti(satirlar: list[str]) -> str:
    return hashlib.sha1("\n".join(satirlar).encode("utf-8")).hexdigest()


_MADDE_RE = re.compile(
    r"^(?:(EK|GEÇİCİ|MÜKERRER)\s+)?MADDE\s+(\d+(?:\s*/\s*[A-ZÇĞİÖŞÜ0-9]+)?(?:\s*[A-ZÇĞİÖŞÜ](?=\s*[-–—]))?)\s*(?:[-–—.:]|$)")
_BOLUM_RE = re.compile(
    r"^(?:[A-ZÇĞİÖŞÜ]+(?:\s+[A-ZÇĞİÖŞÜ]+)?\s+)?(KİTAP|KISIM|BÖLÜM|AYIRIM|FASIL|KESİM)$")
_DIPNOT_RE = re.compile(r"^\[\d+\]\s*\S")
_SON = ("Tüm Hakları Saklıdır", "Gizlilik, Kullanım ve Telif", "Hukuk ve Mevzuat Genel Müdürlüğü 06560")
_SEVIYE = ["KİTAP", "KISIM", "BÖLÜM", "AYIRIM", "FASIL", "KESİM"]


def maddelere_ayir(satirlar: list[str]) -> dict:
    """Satırları maddelere ayırır. Sezgiseldir: başlık = maddeden hemen önceki kısa satır."""
    maddeler: list[dict] = []
    dipnotlar: list[str] = []
    bolum: dict[str, str] = {}
    bekleyen: tuple[str, str] | None = None
    baslik: str | None = None
    cur: dict | None = None
    giris: list[str] = []

    def kapat():
        nonlocal cur
        if cur:
            cur["metin"] = "\n".join(cur["metin"]).strip()
            maddeler.append(cur)
            cur = None

    for i, s in enumerate(satirlar):
        if any(x in s for x in _SON):
            break
        if _DIPNOT_RE.match(s) and len(s) > 25 and (maddeler or cur):
            kapat()
            dipnotlar.append(s)
            continue
        if dipnotlar and not _MADDE_RE.match(tr_upper(s)):
            dipnotlar[-1] += " " + s
            continue
        u = tr_upper(s)
        m = _MADDE_RE.match(u)
        if m:
            kapat()
            tur = {"EK": "ek", "GEÇİCİ": "gecici", "MÜKERRER": "mukerrer"}.get(m.group(1) or "", "asil")
            govde = s[m.end():].strip()
            cur = {
                "madde_no": re.sub(r"\s+", "", m.group(2)),
                "madde_turu": tur,
                "baslik": re.sub(r"\s*\[\d+\]\s*", " ", baslik).strip() if baslik else None,
                "bolum": " > ".join(bolum[k] for k in _SEVIYE if k in bolum) or None,
                "mulga": bool(re.match(r"^\(?\s*MÜLGA", tr_upper(govde))),
                "metin": [govde] if govde else [],
            }
            baslik = None
            continue
        bm = _BOLUM_RE.match(u)
        if bm and len(s) < 60:
            kapat()
            bekleyen = (bm.group(1), s)
            baslik = None
            continue
        if bekleyen:
            seviye, ad = bekleyen
            bolum[seviye] = f"{ad} - {s}"
            for alt in _SEVIYE[_SEVIYE.index(seviye) + 1:]:
                bolum.pop(alt, None)
            bekleyen = None
            continue
        sonraki = satirlar[i + 1] if i + 1 < len(satirlar) else ""
        if (_MADDE_RE.match(tr_upper(sonraki)) and len(s) <= 200
                and not s.rstrip().endswith((".", ";", ",", ":"))):
            kapat()
            baslik = s
            continue
        if cur:
            cur["metin"].append(s)
        elif not maddeler:
            giris.append(s)
    kapat()
    return {"maddeler": maddeler, "dipnotlar": dipnotlar, "giris": giris[:40]}


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------

class Http:
    """Nazik istemci: site 429 (çok fazla istek) dönerse o siteye özel bekleme süresini
    kendiliğinden artırır, istekler başarılı gittikçe yavaşça azaltır."""

    def __init__(self, gecikme: float = 1.0, zaman_asimi: int = 90):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.s.headers["Accept-Language"] = "tr-TR,tr;q=0.9"
        self.gecikme = gecikme
        self.zaman_asimi = zaman_asimi
        self._son: dict[str, float] = {}
        self.ek: dict[str, float] = {}       # siteye özel öğrenilmiş bekleme
        self._basari: dict[str, int] = {}

    def _bekle(self, host: str, gecikme: float) -> None:
        gecikme = max(gecikme, self.ek.get(host, 0))
        gecen = time.monotonic() - self._son.get(host, 0)
        if gecen < gecikme:
            time.sleep(gecikme - gecen)
        self._son[host] = time.monotonic()

    def _yavasla(self, host: str, gecikme: float) -> None:
        eski = max(gecikme, self.ek.get(host, 0))
        yeni = min(60.0, max(2.0, eski * 1.5))
        if yeni > self.ek.get(host, 0):
            self.ek[host] = yeni
            log.warning("%s yavaşlatıyor: istekler arası %.1f sn", host, yeni)
        self._basari[host] = 0

    def _basarili(self, host: str, gecikme: float) -> None:
        if host not in self.ek:
            return
        self._basari[host] = self._basari.get(host, 0) + 1
        if self._basari[host] >= 50:   # 50 başarılı istekten sonra %10 hızlan
            self._basari[host] = 0
            self.ek[host] *= 0.9
            if self.ek[host] <= gecikme:
                del self.ek[host]

    def istek(self, yontem: str, url: str, *, gecikme: float | None = None,
              deneme: int = 8, **kw) -> requests.Response:
        host = urlparse(url).netloc
        gecikme = self.gecikme if gecikme is None else gecikme
        son_hata = None
        for i in range(deneme):
            sure_kontrol()
            self._bekle(host, gecikme)
            try:
                r = self.s.request(yontem, url, timeout=self.zaman_asimi, **kw)
                if r.status_code in (429, 500, 502, 503, 504, 520, 522, 524):
                    son_hata = f"HTTP {r.status_code}"
                    if r.status_code == 429:
                        self._yavasla(host, gecikme)
                    ra = r.headers.get("Retry-After", "")
                    bekle = max(int(ra) if ra.isdigit() else 0, min(300, 10 * 2 ** i))
                    log.warning("%s -> %s, %ss bekleniyor", url[:120], son_hata, bekle)
                    time.sleep(bekle)
                    continue
                self._basarili(host, gecikme)
                return r
            except requests.RequestException as e:
                son_hata = e
                bekle = min(300, 5 * 2 ** i)
                log.warning("%s -> %s, %ss sonra tekrar", url[:120], type(e).__name__, bekle)
                time.sleep(bekle)
        raise RuntimeError(f"{url} alınamadı: {son_hata}")


# --------------------------------------------------------------------------------------
# Durum veritabanı
# --------------------------------------------------------------------------------------

SEMA = """
CREATE TABLE IF NOT EXISTS dosya(anahtar TEXT PRIMARY KEY, yol TEXT, durum TEXT,
                                 boyut INTEGER, zaman TEXT);
CREATE TABLE IF NOT EXISTS kayit(kaynak TEXT, anahtar TEXT, kod TEXT, tur TEXT,
                                 no TEXT, ad TEXT, rg_tarih TEXT, rg_sayi TEXT,
                                 klasor TEXT, ham TEXT, ilk_gorulme TEXT, son_gorulme TEXT,
                                 PRIMARY KEY(kaynak, anahtar));
CREATE TABLE IF NOT EXISTS kontrol(anahtar TEXT PRIMARY KEY, ozet TEXT, zaman TEXT,
                                   degisiklik_sayisi INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS arsiv(original TEXT, ts TEXT, kod TEXT, tip TEXT,
                                 digest TEXT, mime TEXT, PRIMARY KEY(original, ts));
CREATE INDEX IF NOT EXISTS arsiv_kod ON arsiv(kod, tip, digest);
CREATE TABLE IF NOT EXISTS ilerleme(ad TEXT PRIMARY KEY, deger TEXT);
"""


class Durum:
    def __init__(self, yol: Path | str):
        self.db = sqlite3.connect(str(yol), timeout=120)
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.executescript(SEMA)

    def kapat(self):
        self.db.commit()
        self.db.close()

    def dosya_al(self, anahtar):
        return self.db.execute("SELECT yol, durum FROM dosya WHERE anahtar=?", (anahtar,)).fetchone()

    def dosya_yaz(self, anahtar, yol, durum, boyut=0):
        self.db.execute("INSERT OR REPLACE INTO dosya VALUES(?,?,?,?,?)",
                        (anahtar, str(yol) if yol else None, durum, boyut, simdi()))
        self.db.commit()

    def kayit_yaz(self, kaynak, anahtar, kod, tur, no, ad, rg_tarih, rg_sayi, klasor, ham) -> bool:
        """Yeni veya değişmişse True döner."""
        ham_json = json.dumps(ham, ensure_ascii=False, sort_keys=True, default=str)
        eski = self.db.execute("SELECT ham, ilk_gorulme FROM kayit WHERE kaynak=? AND anahtar=?",
                               (kaynak, anahtar)).fetchone()
        an = simdi()
        if eski and eski[0] == ham_json:
            self.db.execute("UPDATE kayit SET son_gorulme=? WHERE kaynak=? AND anahtar=?",
                            (an, kaynak, anahtar))
            self.db.commit()
            return False
        self.db.execute("INSERT OR REPLACE INTO kayit VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (kaynak, anahtar, kod, tur, no, ad, rg_tarih, rg_sayi, klasor, ham_json,
                         eski[1] if eski else an, an))
        self.db.commit()
        return True

    def kontrol_al(self, anahtar):
        return self.db.execute("SELECT ozet, zaman, degisiklik_sayisi FROM kontrol WHERE anahtar=?",
                               (anahtar,)).fetchone()

    def kontrol_yaz(self, anahtar, ozet, degisti=False):
        self.db.execute("""INSERT INTO kontrol VALUES(?,?,?,?)
                           ON CONFLICT(anahtar) DO UPDATE SET ozet=excluded.ozet, zaman=excluded.zaman,
                           degisiklik_sayisi=degisiklik_sayisi+?""",
                        (anahtar, ozet, simdi(), 0, 1 if degisti else 0))
        self.db.commit()

    def ilerleme_al(self, ad):
        r = self.db.execute("SELECT deger FROM ilerleme WHERE ad=?", (ad,)).fetchone()
        return r[0] if r else None

    def ilerleme_yaz(self, ad, deger):
        self.db.execute("INSERT OR REPLACE INTO ilerleme VALUES(?,?)", (ad, deger))
        self.db.commit()


# --------------------------------------------------------------------------------------
# İndirme
# --------------------------------------------------------------------------------------

class Indirici:
    def __init__(self, http: Http, durum: Durum, kok: Path, bulut: bool = False):
        self.http, self.durum, self.kok, self.bulut = http, durum, kok, bulut
        self.sayac = defaultdict(int)
        self.son_yeni = False

    def tamam_mi(self, anahtar) -> tuple[bool, Path | None]:
        onceki = self.durum.dosya_al(anahtar)
        if not onceki:
            return False, None
        yol, d = onceki
        if d == "yok":
            return True, None
        if d == "ok" and yol and (self.bulut or (self.kok / yol).exists()):
            return True, self.kok / yol
        return False, None

    def getir(self, url: str, gecikme: float | None = None) -> tuple[str, bytes]:
        try:
            r = self.http.istek("GET", url, gecikme=gecikme)
        except RuntimeError as e:
            log.error("%s", e)
            self.sayac["hata"] += 1
            return "hata", b""
        if r.status_code in (403, 404, 410) or (r.status_code == 200 and hata_sayfasi_mi(r.content, r.url)):
            return "yok", b""
        if r.status_code != 200:
            log.error("%s -> HTTP %s", url, r.status_code)
            self.sayac["hata"] += 1
            return "hata", b""
        return "ok", r.content

    def indir(self, url: str, hedef_kok: Path, varsayilan_uzanti: str, *,
              beklenen: str | None = None, gecikme: float | None = None,
              anahtar: str | None = None, zorla: bool = False) -> Path | None:
        sure_kontrol()
        self.son_yeni = False
        anahtar = anahtar or url
        if not zorla:
            tamam, yol = self.tamam_mi(anahtar)
            if tamam:
                self.sayac["atlandi"] += 1
                return yol
        d, veri = self.getir(url, gecikme)
        if d == "yok":
            self.durum.dosya_yaz(anahtar, None, "yok")
            self.sayac["yok"] += 1
            return None
        if d != "ok":
            return None
        return self.kaydet(anahtar, veri, hedef_kok, varsayilan_uzanti, beklenen)

    def kaydet(self, anahtar, veri: bytes, hedef_kok: Path, varsayilan_uzanti: str,
               beklenen: str | None = None) -> Path | None:
        uz = uzanti_bul(veri, varsayilan_uzanti)
        if beklenen == "pdf" and uz != "pdf":
            self.durum.dosya_yaz(anahtar, None, "yok")
            self.sayac["yok"] += 1
            return None
        hedef = hedef_kok.with_name(hedef_kok.name + "." + uz)
        hedef.parent.mkdir(parents=True, exist_ok=True)
        gecici = hedef.with_name(hedef.name + ".part")
        gecici.write_bytes(veri)
        gecici.replace(hedef)
        self.durum.dosya_yaz(anahtar, hedef.relative_to(self.kok).as_posix(), "ok", len(veri))
        self.sayac["indirildi"] += 1
        self.son_yeni = True
        return hedef


class Parca:
    """Bu çalışmada çıkarılan maddeleri tek bir .jsonl.gz parçasına yazar."""

    def __init__(self, kok: Path, kaynak: str):
        self.yol = kok / "parcalar" / kaynak / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%f") + ".jsonl.gz")
        self.f = None
        self.zaman = simdi()
        self.belge_sayisi = 0

    def belge(self, belge: str, meta: dict, satirlar: list[str]) -> int:
        a = maddelere_ayir(satirlar)
        if self.f is None:
            self.yol.parent.mkdir(parents=True, exist_ok=True)
            self.f = gzip.open(self.yol, "wt", encoding="utf-8")
        ortak = {"belge": belge, **meta, "cikarma_zamani": self.zaman}
        if a["maddeler"]:
            for m in a["maddeler"]:
                self.f.write(json.dumps({**ortak, **m}, ensure_ascii=False) + "\n")
        else:
            self.f.write(json.dumps({**ortak, "madde_no": None, "madde_turu": None, "baslik": None,
                                     "bolum": None, "mulga": None, "metin": "\n".join(satirlar)},
                                    ensure_ascii=False) + "\n")
        if a["dipnotlar"]:
            self.f.write(json.dumps({**ortak, "madde_no": "_dipnotlar", "madde_turu": "dipnot",
                                     "baslik": None, "bolum": None, "mulga": None,
                                     "metin": "\n".join(a["dipnotlar"])}, ensure_ascii=False) + "\n")
        self.belge_sayisi += 1
        return len(a["maddeler"])

    def kapat(self):
        if self.f:
            self.f.close()
            self.f = None
            log.info("Madde parçası: %s (%s belge)", self.yol.name, self.belge_sayisi)


# --------------------------------------------------------------------------------------
# 1) mevzuat.gov.tr (güncel)
# --------------------------------------------------------------------------------------

class MevzuatGovTr:
    def __init__(self, http: Http, tarayici: bool = False):
        self.http = http
        self.token = ""
        self.tarayici = tarayici
        self._oturum_acik = False

    def oturum(self, tarayici: bool = False) -> None:
        if tarayici:
            self._tarayici_oturumu()
            return
        r = self.http.istek("GET", MBS + "/")
        m = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', r.text) \
            or re.search(r'value="([^"]+)"[^>]*name="__RequestVerificationToken"', r.text)
        if m:
            self.token = m.group(1)
        else:
            for c in self.http.s.cookies:
                if "antiforgery" in c.name.lower():
                    self.token = c.value
        self._oturum_acik = True

    def _tarayici_oturumu(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError("--tarayici için: pip install playwright && playwright install chromium")
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            sayfa = b.new_page(user_agent=UA)
            sayfa.goto(MBS + "/", wait_until="networkidle", timeout=90000)
            self.token = sayfa.evaluate(
                "() => (document.querySelector('input[name=__RequestVerificationToken]')||{}).value || ''")
            for c in sayfa.context.cookies():
                self.http.s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
                if not self.token and "antiforgery" in c["name"].lower():
                    self.token = c["value"]
            b.close()
        self._oturum_acik = True

    def _sayfa(self, tur: str, baslangic: int, uzunluk: int) -> dict:
        sutun = {"data": None, "name": "", "searchable": True, "orderable": False,
                 "search": {"value": "", "regex": False}}
        govde = {
            "draw": 1, "columns": [sutun, sutun, sutun], "order": [],
            "start": baslangic, "length": uzunluk,
            "search": {"value": "", "regex": False},
            "parameters": {
                "MevzuatTur": tur, "YonetmelikMevzuatTur": "OsmanliKanunu",
                "AranacakIfade": "", "TamCumle": "false", "AranacakYer": "2",
                "MevzuatNo": "", "KurumId": "0", "AltKurumId": "0",
                "BaslangicTarihi": "", "BitisTarihi": "",
                "antiforgerytoken": self.token,
            },
        }
        r = self.http.istek("POST", MBS_LISTE, json=govde, headers={
            "X-Requested-With": "XMLHttpRequest", "Origin": MBS, "Referer": MBS + "/",
            "Content-Type": "application/json; charset=UTF-8",
            "RequestVerificationToken": self.token,
        })
        if r.status_code != 200:
            raise RuntimeError(f"Liste HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except ValueError:   # requests.JSONDecodeError de ValueError alt sınıfıdır
            raise RuntimeError(
                f"Liste JSON değil (HTTP {r.status_code}, {len(r.text)} bayt): {r.text[:200]!r}")

    def listele(self, tur: str, limit: int | None = None, sayfa_boyu: int = 100):
        if not self._oturum_acik:
            self.oturum(self.tarayici)
        baslangic, verilen = 0, 0
        while True:
            j = None
            son_hata = None
            for deneme in range(6):
                try:
                    j = self._sayfa(tur, baslangic, sayfa_boyu)
                    break
                except (RuntimeError, ValueError, requests.RequestException) as e:
                    son_hata = e
                    bekle = min(300, 15 * (2 ** deneme))
                    log.warning("Liste alınamadı (%s) [deneme %d/6]; %d sn beklenip oturum yenilenecek",
                                e, deneme + 1, bekle)
                    time.sleep(bekle)
                    sure_kontrol()
                    try:
                        self.http.s.cookies.clear()
                        # 3. denemeden sonra tarayıcı oturumuna geç
                        if deneme >= 2 and not self.tarayici:
                            self.tarayici = True
                        self.oturum(self.tarayici)
                    except Exception as e2:
                        log.warning("Oturum yenilenemedi: %s", e2)
            if j is None:
                log.error("%s listesi %d. kayıttan sonra alınamadı, bu tür atlanıyor: %s",
                          tur, baslangic, son_hata)
                return
            veri = j.get("data") or []
            toplam = int(j.get("recordsTotal") or j.get("recordsFiltered") or 0)
            if baslangic == 0:
                log.info("mevzuat.gov.tr / %s: %s kayıt", tur, toplam)
            for d in veri:
                yield d
                verilen += 1
                if limit and verilen >= limit:
                    return
            baslangic += len(veri)
            if not veri or baslangic >= toplam:
                return


# Liste türüne göre varsayılan sayısal tür kodu (kayıtta kod bulunamazsa)
MBS_VARSAYILAN_KOD = {
    "Kanun": "1", "CumhurbaskaniKararnameleri": "19",
    "CumhurbaskanligiVeBakanlarKuruluYonetmelik": "21", "CumhurbaskaniKararlari": "20",
    "CumhurbaskanligiGenelgeleri": "22", "KHK": "4", "Tuzuk": "2",
    "KurumVeKurulusYonetmeligi": "7", "Teblig": "9",
}


def tur_kodu_bul(d: dict, tur: str) -> tuple[str, str]:
    """Kaydın sayısal tür kodunu ve tertibini bulur. Önce kayıttaki herhangi bir alanda geçen
    'MevzuatTur=NN' adresine, sonra sayısal 'tur' alanına, en son liste türüne bakar."""
    metin = json.dumps(d, ensure_ascii=False, default=str)
    m = re.search(r"MevzuatTur=(\d+)", metin, re.I)
    t = re.search(r"MevzuatTertip=(\d+)", metin, re.I)
    tertip = (t.group(1) if t else str(d.get("mevzuatTertip") or "5")).strip()
    if m:
        return m.group(1), tertip
    ham = str(d.get("tur") or d.get("mevzuatTur") or "").strip()
    if ham.isdigit():
        return ham, tertip
    return MBS_VARSAYILAN_KOD.get(tur, "1"), tertip


def calistir_guncel(args, http, durum, ind: Indirici, cikti: Path):
    mbs = MevzuatGovTr(http, tarayici=args.tarayici)
    parca = Parca(cikti, "guncel")
    degisiklikler = []
    try:
        if durum.ilerleme_al("goc_tur_kodu") != "tamam":
            # 2.0'daki hata: Kanun dışı türler yanlışlıkla 1.x koduyla kaydedilmişti
            n = durum.db.execute("DELETE FROM kayit WHERE kaynak='guncel' AND tur!='Kanun' "
                                 "AND kod LIKE '1.%'").rowcount
            durum.ilerleme_yaz("goc_tur_kodu", "tamam")
            if n:
                log.info("Yanlış tür kodlu %s kayıt temizlendi (yeniden indirilecek)", n)
        for tur in [t for t in MBS_TURLER if not args.tur or t in args.tur]:
            klasor = MBS_TURLER[tur]
            ornek_yaz = True
            for d in mbs.listele(tur, limit=args.limit):
                sure_kontrol()
                no = str(d.get("mevzuatNo") or "").strip()
                tur_kodu, tertip = tur_kodu_bul(d, tur)
                if ornek_yaz:
                    log.info("Örnek kayıt (%s): %s", tur, json.dumps(d, ensure_ascii=False, default=str)[:600])
                    ornek_yaz = False
                kod = f"{tur_kodu}.{tertip}.{no}"
                ad = (d.get("mevAdi") or "").strip()
                rel = Path("guncel") / klasor / f"{guvenli(no)}_{slug(ad)}"
                hedef = cikti / rel
                sayfa_url = f"{MBS}/mevzuat?MevzuatNo={no}&MevzuatTur={tur_kodu}&MevzuatTertip={tertip}"
                if durum.kayit_yaz("guncel", kod, kod, tur, no, ad, d.get("resmiGazeteTarihi"),
                                   d.get("resmiGazeteSayisi"), rel.as_posix(), d):
                    json_yaz(hedef / "bilgi.json", {
                        "kod": kod, "ad": ad, "tur": tur, "no": no, "tertip": tertip,
                        "kabul_tarihi": d.get("kabulTarih"), "rg_tarihi": d.get("resmiGazeteTarihi"),
                        "rg_sayisi": d.get("resmiGazeteSayisi"), "kaynak": sayfa_url,
                        "guncelleme_zamani": simdi(), "ham": d})

                # Metin (HTML) kontrolü: ilk kez ya da --guncelle-gun dolmuşsa
                html_url = (f"{MBS}/anasayfa/MevzuatFihristDetayIframe?MevzuatTur={tur_kodu}"
                            f"&MevzuatNo={no}&MevzuatTertip={tertip}")
                k = durum.kontrol_al(kod)
                gerek = k is None
                if k and args.guncelle_gun:
                    yas = (datetime.now(timezone.utc) -
                           datetime.strptime(k[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc))
                    gerek = yas.total_seconds() > args.guncelle_gun * 86400
                zorla = False
                if gerek and "html" in args.bicim:
                    sonuc, veri = ind.getir(html_url)
                    if sonuc == "ok":
                        satirlar = html_satirlar(veri)
                        ozet = metin_ozeti(satirlar)
                        yeni = k is None or not k[0]
                        if yeni or ozet != k[0]:
                            ind.kaydet(html_url, veri, hedef / "metin", "html")
                            meta = {"kaynak": "guncel", "kod": kod, "mevzuat_no": no, "mevzuat_adi": ad,
                                    "tur": tur, "rg_tarihi": d.get("resmiGazeteTarihi"),
                                    "rg_sayisi": d.get("resmiGazeteSayisi"),
                                    "surum_tarihi": simdi()[:10], "kaynak_url": sayfa_url}
                            parca.belge(f"guncel:{kod}", meta, satirlar)
                            if not yeni:
                                zorla = True
                                degisiklikler.append({"kod": kod, "ad": ad, "tespit": simdi(),
                                                      "klasor": rel.as_posix()})
                                log.info("DEĞİŞİKLİK: %s %s", kod, ad)
                        durum.kontrol_yaz(kod, ozet, degisti=zorla)
                    elif sonuc == "yok":
                        durum.dosya_yaz(html_url, None, "yok")
                        durum.kontrol_yaz(kod, "")
                if "doc" in args.bicim:
                    ind.indir(f"{MBS}/MevzuatMetin/{kod}.doc", hedef / "metin", "doc", zorla=zorla)
                if "pdf" in args.bicim:
                    ind.indir(f"{MBS}/MevzuatMetin/{kod}.pdf", hedef / "metin", "pdf",
                              beklenen="pdf", zorla=zorla)
                    if tur == "CumhurbaskanligiGenelgeleri":
                        t = tarih_yyyymmdd(d.get("resmiGazeteTarihi"))
                        if t:
                            ind.indir(f"{MBS}/MevzuatMetin/CumhurbaskanligiGenelgeleri/{t}-{no}.pdf",
                                      hedef / "genelge", "pdf", beklenen="pdf", zorla=zorla)
            log.info("guncel/%s bitti. Sayaç: %s", tur, dict(ind.sayac))
    finally:
        parca.kapat()
        if degisiklikler:
            yol = cikti / "degisiklikler" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + ".json")
            json_yaz(yol, degisiklikler)
            log.info("%s mevzuatta değişiklik bulundu -> %s", len(degisiklikler), yol.name)


# --------------------------------------------------------------------------------------
# 2) mevzuat.adalet.gov.tr (bedesten)
# --------------------------------------------------------------------------------------

class Bedesten:
    def __init__(self, http: Http, gecikme: float = 3.0):
        self.http = http
        self.gecikme = gecikme

    def _post(self, uc: str, data: dict) -> dict:
        govde = {"data": data, "applicationName": "UyapMevzuat"}
        if uc == "searchDocuments":
            govde["paging"] = True
        r = self.http.istek("POST", f"{BEDESTEN}/{uc}", headers=BEDESTEN_HEADERS, json=govde,
                            gecikme=self.gecikme)
        if r.status_code != 200:
            raise RuntimeError(f"bedesten {uc} HTTP {r.status_code}: {r.text[:200]}")
        j = r.json()
        meta = j.get("metadata") or {}
        if meta.get("FMTY") not in (None, "SUCCESS"):
            raise RuntimeError(f"bedesten {uc}: {meta.get('FMTE')}")
        return j.get("data") or {}

    def listele(self, tur: str, limit: int | None = None, sayfa_boyu: int = 20):
        # bedesten sayfa başına en fazla 20 kayıt kabul ediyor
        sayfa, verilen = 1, 0
        while True:
            d = self._post("searchDocuments", {
                "pageSize": sayfa_boyu, "pageNumber": sayfa, "mevzuatTurList": [tur],
                "sortFields": ["RESMI_GAZETE_TARIHI"], "sortDirection": "asc"})
            liste = d.get("mevzuatList") or []
            toplam = int(d.get("total") or 0)
            if sayfa == 1:
                log.info("adalet / %s: %s kayıt", tur, toplam)
            for x in liste:
                yield x
                verilen += 1
                if limit and verilen >= limit:
                    return
            if not liste or sayfa * sayfa_boyu >= toplam:
                return
            sayfa += 1

    def icerik(self, mevzuat_id) -> bytes:
        d = self._post("getDocumentContent", {"documentType": "MEVZUAT", "id": str(mevzuat_id)})
        icerik = d.get("content") or ""
        return base64.b64decode(icerik) if icerik else b""


def _duz(x):
    if isinstance(x, dict):
        return x.get("name") or x.get("description") or json.dumps(x, ensure_ascii=False)
    return x


def calistir_adalet(args, http, durum, ind: Indirici, cikti: Path):
    b = Bedesten(http, gecikme=args.adalet_gecikme)
    parca = Parca(cikti, "adalet")
    try:
        for tur in [t for t in ADALET_TURLER if not args.adalet_tur or t in args.adalet_tur]:
            for d in b.listele(tur, limit=args.limit):
                sure_kontrol()
                mid = d.get("mevzuatId")
                no = str(d.get("mevzuatNo") or "").strip()
                ad = (d.get("mevzuatAdi") or "").strip()
                kod = kod_adresten(d.get("url"))
                rel = Path("adalet") / tur.lower() / f"{guvenli(no)}_{slug(ad)}_{guvenli(mid)}"
                hedef = cikti / rel
                if durum.kayit_yaz("adalet", str(mid), kod, tur, no, ad, _duz(d.get("resmiGazeteTarihi")),
                                   _duz(d.get("resmiGazeteSayisi")), rel.as_posix(), d):
                    json_yaz(hedef / "bilgi.json", {
                        "mevzuat_id": mid, "kod": kod, "ad": ad, "tur": tur, "no": no,
                        "mulga_kategorisi": tur == "MULGA", "guncelleme_zamani": simdi(), "ham": d})
                anahtar = f"bedesten:{mid}"
                if ind.tamam_mi(anahtar)[0]:
                    ind.sayac["atlandi"] += 1
                    continue
                try:
                    veri = b.icerik(mid)
                except RuntimeError as e:
                    log.error("%s", e)
                    ind.sayac["hata"] += 1
                    continue
                if not veri:
                    durum.dosya_yaz(anahtar, None, "yok")
                    continue
                yol = ind.kaydet(anahtar, veri, hedef / "metin", "html")
                if yol and yol.suffix == ".html":
                    parca.belge(f"adalet:{mid}", {
                        "kaynak": "adalet", "kod": kod, "mevzuat_no": no, "mevzuat_adi": ad,
                        "tur": tur, "rg_tarihi": _duz(d.get("resmiGazeteTarihi")),
                        "rg_sayisi": _duz(d.get("resmiGazeteSayisi")), "surum_tarihi": simdi()[:10],
                        "mulga_kategorisi": tur == "MULGA", "kaynak_url": d.get("url")},
                        html_satirlar(veri))
            log.info("adalet/%s bitti. Sayaç: %s", tur, dict(ind.sayac))
    finally:
        parca.kapat()


# --------------------------------------------------------------------------------------
# 3) Internet Archive
# --------------------------------------------------------------------------------------

def cdx_tara(http: Http, durum: Durum, onek: str, gecikme: float, kod_filtresi=None):
    adim = f"cdx:{onek}"
    resume = durum.ilerleme_al(adim)
    if resume == "BITTI":
        return
    while True:
        sure_kontrol()
        params = {"url": onek, "matchType": "prefix", "output": "json",
                  "fl": "timestamp,original,mimetype,digest",
                  "filter": "statuscode:200", "collapse": "digest",
                  "limit": "5000", "showResumeKey": "true"}
        if resume:
            params["resumeKey"] = resume
        r = http.istek("GET", CDX, params=params, gecikme=gecikme)
        if r.status_code != 200:
            raise RuntimeError(f"CDX HTTP {r.status_code}: {r.text[:200]}")
        satirlar = r.json() if r.text.strip() else []
        yeni_resume = None
        if len(satirlar) >= 2 and satirlar[-2] == []:
            yeni_resume = satirlar[-1][0]
            satirlar = satirlar[:-2]
        if satirlar and satirlar[0] and satirlar[0][0] == "timestamp":
            satirlar = satirlar[1:]
        for s in satirlar:
            if len(s) < 4:
                continue
            ts, original, mime, digest = s[:4]
            kod, tip = kod_coz(original)
            if not kod or (kod_filtresi and not kod_filtresi(kod)):
                continue
            durum.db.execute("INSERT OR IGNORE INTO arsiv VALUES(?,?,?,?,?,?)",
                             (original, ts, kod, tip, digest, mime))
        durum.db.commit()
        durum.ilerleme_yaz(adim, yeni_resume or "BITTI")
        log.info("Arşiv listesi %s: +%s kopya", onek, len(satirlar))
        if not yeni_resume:
            return
        resume = yeni_resume


def calistir_arsiv(args, http, durum, ind: Indirici, cikti: Path):
    g = args.arsiv_gecikme

    def filtre(kod: str) -> bool:
        if args.kod and kod not in args.kod:
            return False
        if args.tur_kodu and kod.split(".")[0] not in args.tur_kodu:
            return False
        return True

    if args.kod:
        for kod in args.kod:
            for onek in (f"mevzuat.gov.tr/MevzuatMetin/{kod}.",
                         f"mevzuat.basbakanlik.gov.tr/MevzuatMetin/{kod}."):
                cdx_tara(http, durum, onek, g, filtre)
        if not args.hizli:
            for onek in ARSIV_ONEKLERI[1:4]:
                cdx_tara(http, durum, onek, g, None)
    else:
        for onek in ARSIV_ONEKLERI:
            cdx_tara(http, durum, onek, g, None)

    tipler = set(args.arsiv_tip)
    satirlar = durum.db.execute("""
        SELECT kod, tip, digest, MIN(ts) AS ts, original FROM arsiv
        WHERE kod IS NOT NULL GROUP BY kod, tip, digest ORDER BY kod, ts""").fetchall()
    satirlar = [s for s in satirlar if s[1] in tipler and filtre(s[0])]
    kalan = sum(1 for s in satirlar if not ind.tamam_mi(f"wb:{s[0]}:{s[1]}:{s[2]}")[0])
    log.info("Arşivde benzersiz sürüm: %s, indirilecek: %s (tahmini %.1f saat)",
             len(satirlar), kalan, kalan * (g + 1.0) / 3600)
    durum.ilerleme_yaz("arsiv_kalan", str(kalan))

    parca = Parca(cikti, "arsiv")
    dokunulan = set()
    sinir = defaultdict(int)
    try:
        for i, (kod, tip, digest, ts, original) in enumerate(satirlar, 1):
            if args.limit:
                sinir[tur_klasoru(kod)] += 1
                if sinir[tur_klasoru(kod)] > args.limit * 3:
                    continue
            ad = f"{ts[:8]}_{ts[8:14]}_{tip}_{(digest or 'x')[:8]}"
            hedef = cikti / "surumler" / tur_klasoru(kod) / guvenli(kod) / ad
            url = WAYBACK.format(ts=ts, url=original)
            vars_uz = "pdf" if tip == "pdf" else ("doc" if tip.startswith("doc") else "html")
            yol = ind.indir(url, hedef, vars_uz, gecikme=g, anahtar=f"wb:{kod}:{tip}:{digest}")
            if ind.son_yeni and yol:
                dokunulan.add(kod)
                satirlar_metin = None
                if yol.suffix == ".html":
                    satirlar_metin = html_satirlar(yol.read_bytes())
                elif yol.suffix == ".doc":
                    satirlar_metin = doc_satirlar(yol)
                if satirlar_metin:
                    parca.belge(f"arsiv:{kod}:{tip}:{digest}", {
                        "kaynak": "arsiv", "kod": kod,
                        "mevzuat_no": kod.split(".")[-1], "tur": tur_klasoru(kod),
                        "mevzuat_adi": re.sub(r"\s*\[\d+\]", "", next(
                            (s for s in satirlar_metin[:15] if 5 < len(s) < 200 and "KANUN" in tr_upper(s)),
                            satirlar_metin[0][:200])),
                        "surum_tarihi": f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}", "bicim": tip,
                        "kaynak_url": url}, satirlar_metin)
            if i % 200 == 0:
                log.info("Arşiv %s/%s. Sayaç: %s", i, len(satirlar), dict(ind.sayac))
    finally:
        parca.kapat()
        gruplar = defaultdict(list)
        for kod, tip, digest, ts, original in satirlar:
            if kod not in dokunulan:
                continue
            kayit = durum.dosya_al(f"wb:{kod}:{tip}:{digest}")
            gruplar[kod].append({
                "tarih": f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}", "zaman_damgasi": ts, "tip": tip,
                "icerik_ozeti": digest, "orijinal_adres": original,
                "arsiv_adresi": WAYBACK.format(ts=ts, url=original),
                "dosya": kayit[0] if kayit and kayit[1] == "ok" else None,
            })
        for kod, liste in gruplar.items():
            json_yaz(cikti / "surumler" / tur_klasoru(kod) / guvenli(kod) / "surumler.json",
                     {"kod": kod, "surum_sayisi": len(liste),
                      "not": "Tarih = arşivin kopyayı aldığı gün; değişikliğin yürürlük tarihi değildir.",
                      "surumler": sorted(liste, key=lambda x: x["zaman_damgasi"])})


# --------------------------------------------------------------------------------------
# Katalog ve toplu madde dosyaları
# --------------------------------------------------------------------------------------

def durumlari_birlestir(klasor: Path) -> Durum:
    bellek = Durum(":memory:")
    for yol in sorted(klasor.glob("durum_*.sqlite")):
        bellek.db.execute("ATTACH DATABASE ? AS x", (str(yol),))
        for tablo in ("kayit", "arsiv", "kontrol"):
            try:
                bellek.db.execute(f"INSERT OR IGNORE INTO main.{tablo} SELECT * FROM x.{tablo}")
            except sqlite3.OperationalError as e:
                log.warning("%s/%s okunamadı: %s", yol.name, tablo, e)
        bellek.db.commit()
        bellek.db.execute("DETACH DATABASE x")
    return bellek


def katalog_uret(durum: Durum, hedef_klasor: Path) -> Path:
    db = durum.db
    kodlar: dict[str, dict] = {}

    def k(kod):
        return kodlar.setdefault(kod, {"kod": kod, "ad": "", "tur": "", "guncel_mevzuat_gov_tr": "hayir",
                                       "son_gorulme": "", "adalet_kategorisi": "",
                                       "mulga_kategorisinde": "hayir", "metin_degisiklik_sayisi": 0,
                                       "arsiv_surum_sayisi": 0, "ilk_arsiv": "", "son_arsiv": "",
                                       "klasor": ""})

    en_son = db.execute("SELECT MAX(son_gorulme) FROM kayit WHERE kaynak='guncel'").fetchone()[0]
    for kod, tur, ad, klasor, son in db.execute(
            "SELECT kod, tur, ad, klasor, son_gorulme FROM kayit WHERE kaynak='guncel'"):
        x = k(kod)
        x.update(ad=ad or x["ad"], tur=tur, klasor=klasor, son_gorulme=son or "",
                 guncel_mevzuat_gov_tr="evet")
        if en_son and son and (datetime.fromisoformat(en_son.rstrip("Z")) -
                               datetime.fromisoformat(son.rstrip("Z"))).days > 3:
            x["guncel_mevzuat_gov_tr"] = "listeden_kalkti"
    for kod, n in db.execute("SELECT anahtar, degisiklik_sayisi FROM kontrol"):
        if kod in kodlar:
            kodlar[kod]["metin_degisiklik_sayisi"] = n
    for kod, tur, ad, klasor, mid in db.execute(
            "SELECT kod, tur, ad, klasor, anahtar FROM kayit WHERE kaynak='adalet'"):
        x = k(kod or f"adalet:{mid}")
        x["ad"] = x["ad"] or ad or ""
        x["adalet_kategorisi"] = ",".join(sorted(set(filter(None, x["adalet_kategorisi"].split(",") + [tur]))))
        if tur == "MULGA":
            x["mulga_kategorisinde"] = "evet"
        x["klasor"] = x["klasor"] or klasor
    for kod, n, ilk, son in db.execute("""
            SELECT kod, COUNT(DISTINCT tip||digest), MIN(ts), MAX(ts) FROM arsiv
            WHERE kod IS NOT NULL GROUP BY kod"""):
        x = k(kod)
        x.update(arsiv_surum_sayisi=n, ilk_arsiv=ilk[:8], son_arsiv=son[:8])
        x["tur"] = x["tur"] or tur_klasoru(kod)
        x["klasor"] = x["klasor"] or f"surumler/{tur_klasoru(kod)}/{guvenli(kod)}"

    guncel_var = en_son is not None
    for x in kodlar.values():
        if not guncel_var:
            x["durum_tahmini"] = "bilinmiyor (guncel adimi henuz calismadi)"
        elif x["guncel_mevzuat_gov_tr"] == "evet":
            x["durum_tahmini"] = "yururlukte"
        elif x["guncel_mevzuat_gov_tr"] == "listeden_kalkti":
            x["durum_tahmini"] = "mevzuat.gov.tr listesinden kalkti (muhtemelen mulga oldu)"
        elif x["mulga_kategorisinde"] == "evet":
            x["durum_tahmini"] = "mulga/kaldirilan hukumler"
        elif x["arsiv_surum_sayisi"]:
            x["durum_tahmini"] = "muhtemelen mulga (mevzuat.gov.tr'de yok)"
        else:
            x["durum_tahmini"] = "sadece adalet sitesinde"

    hedef_klasor.mkdir(parents=True, exist_ok=True)
    yol = hedef_klasor / "katalog.csv"
    alanlar = ["kod", "ad", "tur", "durum_tahmini", "guncel_mevzuat_gov_tr", "son_gorulme",
               "adalet_kategorisi", "mulga_kategorisinde", "metin_degisiklik_sayisi",
               "arsiv_surum_sayisi", "ilk_arsiv", "son_arsiv", "klasor"]

    def sirala(s):
        return [int(p) if p.isdigit() else 0 for p in re.split(r"[.:\-]", s)] if s else []

    with open(yol, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=alanlar, delimiter=";")
        w.writeheader()
        for kod in sorted(kodlar, key=lambda s: (str(sirala(s)), s)):
            w.writerow({a: kodlar[kod].get(a, "") for a in alanlar})
    log.info("Katalog: %s (%s mevzuat)", yol, len(kodlar))
    return yol


def _parca_oku(yol: Path):
    try:
        with gzip.open(yol, "rt", encoding="utf-8") as f:
            for satir in f:
                try:
                    yield json.loads(satir)
                except json.JSONDecodeError:
                    continue
    except (EOFError, OSError) as e:
        log.warning("Parça yarım/bozuk, okunabildiği kadar alındı: %s (%s)", yol.name, e)


def toplu_uret(cikti: Path, hedef_klasor: Path) -> None:
    """Tüm parçaları birleştirir; her belge için en yeni parçadaki maddeler kalır."""
    parcalar = sorted((cikti / "parcalar").glob("*/*.jsonl.gz"), key=lambda p: p.name)
    if not parcalar:
        log.warning("Birleştirilecek parça yok (%s)", cikti / "parcalar")
        return
    en_son: dict[str, str] = {}
    for p in parcalar:
        for r in _parca_oku(p):
            en_son[r["belge"]] = str(p)
    hedef_klasor.mkdir(parents=True, exist_ok=True)
    cikislar = {"guncel": hedef_klasor / "maddeler_guncel.jsonl.gz",
                "surumler": hedef_klasor / "maddeler_surumler.jsonl.gz"}
    yazicilar = {k: gzip.open(str(v) + ".part", "wt", encoding="utf-8") for k, v in cikislar.items()}
    sayac = defaultdict(int)
    try:
        for p in parcalar:
            for r in _parca_oku(p):
                if en_son.get(r["belge"]) != str(p):
                    continue
                hedef = "surumler" if r.get("kaynak") == "arsiv" else "guncel"
                yazicilar[hedef].write(json.dumps(r, ensure_ascii=False) + "\n")
                sayac[hedef] += 1
    finally:
        for y in yazicilar.values():
            y.close()
    for k, v in cikislar.items():
        Path(str(v) + ".part").replace(v)
    json_yaz(hedef_klasor / "toplu_bilgi.json", {
        "uretim_zamani": simdi(), "belge_sayisi": len(en_son), "satir_sayisi": dict(sayac),
        "alanlar": ["belge", "kaynak", "kod", "mevzuat_no", "mevzuat_adi", "tur", "rg_tarihi",
                    "rg_sayisi", "surum_tarihi", "madde_no", "madde_turu", "baslik", "bolum",
                    "mulga", "metin", "kaynak_url"],
        "not": "madde_no=null satırı maddeye ayrılamayan belgenin tam metnidir. "
               "Madde ayrıştırma sezgiseldir; künye için kaynak_url'deki resmi metne bakın."})
    log.info("Toplu dosyalar yazıldı: %s", dict(sayac))


# --------------------------------------------------------------------------------------
# Komut satırı
# --------------------------------------------------------------------------------------

def liste(s: str | None):
    return [p.strip() for p in s.split(",") if p.strip()] if s else []


def arguman_al(argv=None):
    p = argparse.ArgumentParser(description="Türk mevzuatı toplu indirici (güncel + mülga + eski sürümler)")
    p.add_argument("--cikti", default="mevzuat_arsivi", help="İndirilen dosyaların klasörü")
    p.add_argument("--durum-klasoru", help="durum_*.sqlite ve bot.log klasörü (vars.: çıktı klasörü)")
    p.add_argument("--toplu-klasoru", help="katalog.csv ve maddeler_*.jsonl.gz klasörü (vars.: çıktı/toplu)")
    p.add_argument("--kaynak", default="guncel,adalet,arsiv,katalog,toplu",
                   help="Virgülle: guncel, adalet, arsiv, katalog, toplu")
    p.add_argument("--tur", help="mevzuat.gov.tr türleri: " + ",".join(MBS_TURLER))
    p.add_argument("--adalet-tur", help="Adalet türleri: " + ",".join(ADALET_TURLER))
    p.add_argument("--bicim", default="doc,pdf,html", help="guncel için biçimler (vars.: doc,pdf,html)")
    p.add_argument("--guncelle-gun", type=float, default=0,
                   help="guncel: metni her N günde bir yeniden kontrol et (0 = kontrol etme)")
    p.add_argument("--tur-kodu", help="Arşiv: tür kodları, örn. 1 (kanun), 4 (KHK), 19 (CBK)")
    p.add_argument("--kod", help="Arşiv: belirli mevzuat kodları, örn. 1.5.5237,1.3.765")
    p.add_argument("--arsiv-tip", default="doc,pdf,html,html_eski", help="Arşivden indirilecek biçimler")
    p.add_argument("--gecikme", type=float, default=1.0, help="Resmi sitelerde istekler arası saniye")
    p.add_argument("--adalet-gecikme", type=float, default=3.0,
                   help="mevzuat.adalet.gov.tr istekler arası saniye (site 429 veriyorsa artar)")
    p.add_argument("--arsiv-gecikme", type=float, default=2.5, help="archive.org istekler arası saniye")
    p.add_argument("--sure", type=float, help="En fazla N dakika çalış, sonra düzgünce dur")
    p.add_argument("--bulut", action="store_true",
                   help="Dosyalar her çalışmadan sonra başka yere taşınıyor; durum kaydına güven")
    p.add_argument("--limit", type=int, help="Her türden en fazla N kayıt (deneme için)")
    p.add_argument("--test", action="store_true", help="Hızlı deneme: --limit 2, arşivde sadece TCK")
    p.add_argument("--hizli", action="store_true", help="--kod ile: eski HTML arşivini tarama")
    p.add_argument("--tarayici", action="store_true", help="mevzuat.gov.tr oturumu için Playwright kullan")
    p.add_argument("-v", "--ayrintili", action="store_true")
    a = p.parse_args(argv)
    a.kaynak = liste(a.kaynak)
    a.tur, a.adalet_tur, a.bicim = liste(a.tur), liste(a.adalet_tur), liste(a.bicim)
    a.tur_kodu, a.kod, a.arsiv_tip = liste(a.tur_kodu), liste(a.kod), liste(a.arsiv_tip)
    if a.test:
        a.limit = a.limit or 2
        if not a.kod and not a.tur_kodu:
            a.kod, a.hizli = ["1.5.5237"], True
    bilinmeyen = set(a.tur) - set(MBS_TURLER)
    if bilinmeyen:
        p.error(f"Bilinmeyen --tur: {bilinmeyen}")
    return a


def main(argv=None) -> int:
    global SON_AN
    args = arguman_al(argv)
    cikti = Path(args.cikti).expanduser().resolve()
    cikti.mkdir(parents=True, exist_ok=True)
    durum_klasoru = Path(args.durum_klasoru).expanduser().resolve() if args.durum_klasoru else cikti
    durum_klasoru.mkdir(parents=True, exist_ok=True)
    toplu_klasoru = Path(args.toplu_klasoru).expanduser().resolve() if args.toplu_klasoru else cikti / "toplu"
    for h in list(log.handlers):
        log.removeHandler(h)
    logging.basicConfig(
        level=logging.DEBUG if args.ayrintili else logging.INFO, force=True,
        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(), logging.FileHandler(durum_klasoru / "bot.log", encoding="utf-8")])
    SON_AN = time.monotonic() + args.sure * 60 if args.sure is not None else None
    log.info("mevzuat_bot %s -> %s | kaynaklar: %s | süre: %s dk",
             __version__, cikti, args.kaynak, args.sure or "sınırsız" if args.sure is None else args.sure)

    http = Http(gecikme=args.gecikme)
    adimlar = {"guncel": calistir_guncel, "adalet": calistir_adalet, "arsiv": calistir_arsiv}
    toplam = defaultdict(int)
    hata = False
    for kaynak in args.kaynak:
        if kaynak in ("katalog", "toplu"):
            continue
        if kaynak not in adimlar:
            log.error("Bilinmeyen kaynak: %s", kaynak)
            continue
        durum = Durum(durum_klasoru / f"durum_{kaynak}.sqlite")
        ind = Indirici(http, durum, cikti, bulut=args.bulut)
        try:
            adimlar[kaynak](args, http, durum, ind, cikti)
        except SureDoldu:
            log.info("Süre doldu; kaldığı yer kaydedildi, sonraki çalışmada devam edecek.")
            durum.kapat()
            break
        except KeyboardInterrupt:
            log.warning("Durduruldu. Aynı komutla kaldığı yerden devam eder.")
            durum.kapat()
            break
        except Exception:
            log.exception("%s adımı hata verdi", kaynak)
            hata = True
        finally:
            for k, v in ind.sayac.items():
                toplam[k] += v
        durum.kapat()
    if "katalog" in args.kaynak:
        birlesik = durumlari_birlestir(durum_klasoru)
        katalog_uret(birlesik, toplu_klasoru)
        birlesik.kapat()
    if "toplu" in args.kaynak:
        toplu_uret(cikti, toplu_klasoru)
    log.info("Bitti. Sayaç: %s", dict(toplam))
    return 1 if hata else 0


if __name__ == "__main__":
    sys.exit(main())
