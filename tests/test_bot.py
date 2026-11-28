import base64, csv, gzip, json, sys, shutil
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
import mevzuat_bot as mb
import requests

# ---------------- madde ayrıştırıcı ----------------
TCK_HTML = """<html><head><title>x</title><script>var a=1;</script></head><body>
<p>TÜRK CEZA KANUNU<a href="#_ftn1">[1]</a></p>
<p>Kanun Numarası : 5237</p><p>Kabul Tarihi : 26/9/2004</p>
<p>BİRİNCİ KİTAP</p><p>Genel Hükümler</p>
<p>BİRİNCİ KISIM</p><p>Temel İlkeler, Tanımlar ve Uygulama Alanı</p>
<p>BİRİNCİ BÖLÜM</p><p>Temel İlkeler ve Tanımlar</p>
<p>Ceza Kanununun amacı</p>
<p><b>Madde 1-</b> (1) Ceza Kanununun amacı; kişi hak ve özgürlüklerini korumaktır.</p>
<p>Kanunun bağlayıcılığı</p>
<p>Madde 4- (1) Ceza kanunlarını bilmemek mazeret sayılmaz.</p>
<p>(2) (Mülga : 29/6/2005 – 5377/1 md.)</p>
<p>Yabancı tarafından işlenen suç</p>
<p><span>Madde</span><span> 12- (1) Bir yabancı ... cezalandırılır.</span></p>
<p>İKİNCİ BÖLÜM</p><p>Kanunun Uygulama Alanı</p>
<p>Geri verme</p>
<p>Madde 18- (Mülga: 23/4/2016-6706/36 md.)</p>
<p>Ek ödeme</p>
<p>EK MADDE 1 – (Ek: 1/1/2020-7000/1 md.) Ek hüküm metni.</p>
<p>GEÇİCİ MADDE 2 – Geçiş hükmü.</p>
<p>Yürürlük</p><p>MADDE 5/A- Yürürlük metni.</p>
<p>[1] Bu Kanunun yürürlük ve uygulama şekli için 5252 sayılı Kanuna bakınız.</p>
<p>2020 Tüm Hakları Saklıdır.</p>
</body></html>""".encode("utf-8")

a = mb.maddelere_ayir(mb.html_satirlar(TCK_HTML))
for m in a["maddeler"]:
    print(m["madde_turu"], m["madde_no"], "|", m["baslik"], "|", m["bolum"], "| mulga=", m["mulga"], "|", m["metin"][:50].replace("\n", " / "))
print("dipnot:", a["dipnotlar"])
nos = [(m["madde_turu"], m["madde_no"]) for m in a["maddeler"]]
assert nos == [("asil", "1"), ("asil", "4"), ("asil", "12"), ("asil", "18"), ("ek", "1"), ("gecici", "2"), ("asil", "5/A")], nos
d = {m["madde_no"]: m for m in a["maddeler"] if m["madde_turu"] == "asil"}
assert d["1"]["baslik"] == "Ceza Kanununun amacı"
assert d["1"]["bolum"].startswith("BİRİNCİ KİTAP - Genel Hükümler > BİRİNCİ KISIM")
assert d["18"]["mulga"] and not d["4"]["mulga"] and "(2) (Mülga" in d["4"]["metin"]
assert d["18"]["bolum"].endswith("İKİNCİ BÖLÜM - Kanunun Uygulama Alanı")
assert d["12"]["baslik"] == "Yabancı tarafından işlenen suç"
assert len(a["dipnotlar"]) == 1 and "Tüm Hakları" not in json.dumps(a, ensure_ascii=False)

# eski site cp1254
eski = ('<html><head><meta charset="windows-1254"></head><body><p>Madde 1 - Gerçek kişi şöyledir.</p></body></html>').encode("cp1254")
assert "Gerçek kişi" in mb.html_satirlar(eski)[0]

# ---------------- sahte sunucu ----------------
PDF = b"%PDF-1.4 " + b"x" * 500
DOC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"y" * 500
ERR = b"<html><title>Mevzuat Bilgi Sistemi</title>404 - Sayfa Bulunamad\xc4\xb1" + b" " * 300
STATE = {"degisik": False}
calls = []


class R:
    def __init__(self, code=200, content=b"", url="", js=None):
        self.status_code, self.content, self.url, self._js = code, content, url, js
        self.headers = {}
        self.text = json.dumps(js) if js is not None else content.decode("utf-8", "ignore")

    def json(self):
        return self._js


def fake(self, method, url, **kw):
    calls.append(url)
    if url == mb.MBS + "/":
        return R(content=b'<input name="__RequestVerificationToken" type="hidden" value="TOK" />', url=url)
    if url == mb.MBS_LISTE:
        b = kw["json"]
        if b["parameters"]["MevzuatTur"] != "Kanun":
            return R(js={"recordsTotal": 0, "data": []})
        rows = [{"mevzuatNo": str(5237 + i), "mevAdi": f"KANUN {i}", "tur": 1, "mevzuatTertip": 5,
                 "resmiGazeteTarihi": "12.10.2004", "resmiGazeteSayisi": "25611"} for i in range(3)]
        return R(js={"recordsTotal": 3, "data": rows[b["start"]:b["start"] + b["length"]]})
    if "MevzuatFihristDetayIframe" in url and "archive" not in url:
        h = TCK_HTML
        if STATE["degisik"] and "MevzuatNo=5237" in url:
            h = h.replace("mazeret sayılmaz".encode(), "mazeret sayılmaz (yeni)".encode())
        return R(content=h, url=url)
    if "/MevzuatMetin/" in url and "archive" not in url:
        if url.endswith("5238.pdf"):
            return R(content=ERR, url=mb.MBS + "/anasayfa/errorpage?code=404")
        return R(content=PDF if url.endswith(".pdf") else DOC, url=url)
    if url.endswith("/searchDocuments"):
        tur = kw["json"]["data"]["mevzuatTurList"][0]
        if tur != "MULGA":
            return R(js={"metadata": {"FMTY": "SUCCESS"}, "data": {"total": 0, "mevzuatList": []}})
        lst = [{"mevzuatId": "M1", "mevzuatNo": "765", "mevzuatAdi": "TÜRK CEZA KANUNU",
                "url": "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=765&MevzuatTur=1&MevzuatTertip=3"}]
        return R(js={"metadata": {"FMTY": "SUCCESS"}, "data": {"total": 1, "mevzuatList": lst}})
    if url.endswith("/getDocumentContent"):
        return R(js={"metadata": {"FMTY": "SUCCESS"}, "data": {"content": base64.b64encode(TCK_HTML).decode()}})
    if url == mb.CDX:
        p = kw["params"]
        if "MevzuatMetin" in p["url"] and "basbakanlik" not in p["url"]:
            return R(js=[["timestamp", "original", "mimetype", "digest"],
                         ["20150101000000", "http://www.mevzuat.gov.tr/MevzuatMetin/1.5.5237.doc", "x", "AAA"],
                         ["20100101000000", "http://www.mevzuat.gov.tr/MevzuatMetin/1.3.765.pdf", "x", "CCC"]])
        if "Metin.Aspx" in p["url"] and "basbakanlik" not in p["url"]:
            return R(js=[["timestamp", "original", "mimetype", "digest"],
                         ["20120505000000", "http://www.mevzuat.gov.tr/Metin.Aspx?MevzuatKod=1.5.5237&MevzuatIliski=0", "t", "EEE"]])
        return R(js=[])
    if "web.archive.org/web/" in url:
        if "Metin.Aspx" in url:
            return R(content=TCK_HTML, url=url)
        return R(content=PDF if url.endswith(".pdf") else DOC, url=url)
    raise AssertionError(url)


mb.Http._bekle = lambda *a, **k: None
kok = Path(__import__("tempfile").mkdtemp())
shutil.rmtree(kok, ignore_errors=True)
drive = kok / "drive"   # Drive'ı taklit eder: her çalışmadan sonra cikti buraya taşınır


def calistir(kaynak, ek=()):
    with mock.patch.object(requests.Session, "request", fake):
        rc = mb.main(["--bulut", "--kaynak", kaynak, "--cikti", str(kok / "cikti"), "--durum-klasoru",
                      str(kok / "durum"), "--gecikme", "0", "--arsiv-gecikme", "0", "--guncelle-gun", "7", *ek])
    # rclone move taklidi
    for f in list((kok / "cikti").rglob("*")):
        if f.is_file():
            hedef = drive / f.relative_to(kok / "cikti")
            hedef.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), hedef)
    return rc


for k in ("guncel", "adalet", "arsiv"):
    assert calistir(k) == 0
print(sorted(p.relative_to(drive).as_posix() for p in drive.rglob("*") if p.is_file()))

# 2. çalışma: hiçbir şey yeniden indirilmemeli, bilgi.json yeniden yazılmamalı
calls.clear()
for k in ("guncel", "adalet", "arsiv"):
    calistir(k)
indirme = [c for c in calls if "MevzuatMetin" in c or "web.archive.org/web" in c or "getDocument" in c or "Iframe" in c]
assert not indirme, indirme
assert not list((kok / "cikti").rglob("*.json")), "gereksiz bilgi.json"

# Değişiklik takibi: 8 gün sonrası gibi davran, 5237 metni değişsin
import sqlite3
db = sqlite3.connect(kok / "durum" / "durum_guncel.sqlite")
db.execute("UPDATE kontrol SET zaman='2000-01-01T00:00:00Z'"); db.commit(); db.close()
STATE["degisik"] = True
calls.clear()
calistir("guncel")
yeniden = [c for c in calls if "MevzuatMetin" in c]
print("değişiklik sonrası yeniden indirilen:", yeniden)
assert yeniden == [mb.MBS + "/MevzuatMetin/1.5.5237.doc", mb.MBS + "/MevzuatMetin/1.5.5237.pdf"]
assert list((drive / "degisiklikler").glob("*.json"))

# Süre sınırı: 0 dakika -> hemen durmalı, hata kodu 0
shutil.rmtree(kok / "durum2", ignore_errors=True)
with mock.patch.object(requests.Session, "request", fake):
    assert mb.main(["--kaynak", "guncel", "--cikti", str(kok / "c2"), "--durum-klasoru", str(kok / "durum2"),
                    "--sure", "0"]) == 0

# Katalog + toplu (Drive'daki parçalardan)
assert mb.main(["--kaynak", "katalog,toplu", "--cikti", str(drive), "--durum-klasoru", str(kok / "durum"),
                "--toplu-klasoru", str(kok / "toplu")]) == 0
for r in csv.DictReader(open(kok / "toplu/katalog.csv", encoding="utf-8-sig"), delimiter=";"):
    print("KATALOG", r["kod"], r["ad"], "|", r["durum_tahmini"], "| değişiklik", r["metin_degisiklik_sayisi"], "| arşiv", r["arsiv_surum_sayisi"], "|", r["klasor"])
g = [json.loads(l) for l in gzip.open(kok / "toplu/maddeler_guncel.jsonl.gz", "rt")]
s = [json.loads(l) for l in gzip.open(kok / "toplu/maddeler_surumler.jsonl.gz", "rt")]
m4 = [r for r in g if r["kod"] == "1.5.5237" and r["madde_no"] == "4" and r["kaynak"] == "guncel"]
assert len(m4) == 1 and "(yeni)" in m4[0]["metin"], m4   # sadece en yeni sürüm kalmalı
print("guncel satır:", len(g), "sürüm satır:", len(s), "| örnek:", json.dumps(s[0], ensure_ascii=False)[:300])
print(json.load(open(kok / "toplu/toplu_bilgi.json"))["satir_sayisi"])
print("OK")
