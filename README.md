# mevzuat-indirici

GitHub Actions üzerinde çalışan mevzuat botu. Yürürlükteki ve mülga mevzuatı, güncel ve eski sürümleriyle indirir; Google Drive'a koyar; emsal sitesi için **madde madde** ayrılmış veri dosyası üretir.

## Ne yapar

| İş | Ne zaman | Drive'da nereye |
|---|---|---|
| **guncel**: mevzuat.gov.tr'deki tüm türlerin güncel metni (.doc, .pdf, .html) | Her 6 saatte bir, kaldığı yerden | `Mevzuat/veri/guncel/` |
| **Değişiklik takibi**: her mevzuatın metni 7 günde bir yeniden kontrol edilir; değiştiyse yeni hali indirilir, eski hali saklanır | Aynı iş içinde | eski hal: `Mevzuat/eski_surumler/<tarih>/`, liste: `Mevzuat/veri/degisiklikler/` |
| **adalet**: mevzuat.adalet.gov.tr, "Mülga Mevzuat" kategorisi dahil | Her 6 saatte bir | `Mevzuat/veri/adalet/` |
| **arsiv**: İnternet Arşivi'ndeki eski sürümler ve siteden silinmiş mülga metinler | Her 6 saatte bir | `Mevzuat/veri/surumler/` |
| **katalog + toplu**: `katalog.csv` ve madde dosyaları | Haftada bir (pazartesi) | `Mevzuat/toplu/` |

Üç indirme işi aynı anda, birbirinden bağımsız çalışır. İş 6 saatte bir kesilse de sorun olmaz: ilerleme kaydı (`Mevzuat/_durum/`) her çalışmanın sonunda Drive'a yazılır, bir sonraki çalışma oradan devam eder.

## Emsal sitesi için çıktı: `Mevzuat/toplu/`

- **`maddeler_guncel.jsonl.gz`**: Yürürlükteki ve Adalet sitesindeki (mülga dahil) mevzuatın madde madde hali. Her satır bir madde.
- **`maddeler_surumler.jsonl.gz`**: Arşivdeki eski sürümlerin madde madde hali. `surum_tarihi` alanında arşivin kopyayı aldığı gün yazar.
- **`katalog.csv`**: Her mevzuat için durumu (yürürlükte / mülga / listeden kalktı), değişiklik sayısı, arşivdeki sürüm sayısı ve klasörü.

Bir satır örneği:

```json
{"kaynak": "guncel", "kod": "1.5.5237", "mevzuat_no": "5237", "mevzuat_adi": "TÜRK CEZA KANUNU",
 "rg_tarihi": "12.10.2004", "madde_no": "18", "madde_turu": "asil", "baslik": "Geri verme",
 "bolum": "BİRİNCİ KİTAP - Genel Hükümler > ... ", "mulga": true,
 "metin": "(Mülga: 23/4/2016-6706/36 md.)", "surum_tarihi": "2026-11-26",
 "kaynak_url": "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=5237&MevzuatTur=1&MevzuatTertip=5"}
```

`madde_turu`: asil / ek / gecici / mukerrer. `mulga: true` maddenin tamamen mülga olduğunu gösterir. Maddeye ayrılamayan belgeler (genelge vb.) tek satırda `madde_no: null` ile tam metin olarak gelir. Bu dosyayı Colab'da karar diziniyle aynı yöntemle (BGE-M3) vektörleştirebilirsiniz.

Madde ayrıştırma metnin biçimine göre yapılır, yani sezgiseldir. Künyeyi her zaman `kaynak_url`'deki resmi metinden doğrulayın.

## Kurulum (bir kez, yaklaşık 15 dakika)

### 1. Depoyu oluşturun

1. GitHub'da yeni bir depo açın, adı `mevzuat-indirici` olsun.
2. **Public seçmenizi öneririm.** Depoda sadece kod var; şifre (secret) ve indirilen veri depoda durmaz, Drive'a gider. Private depolarda Actions ayda 2.000 dakikayla sınırlı. Bu bot günde yaklaşık 40 saat çalıştığı için private depoda bir iki günde kota biter.
3. Zip'ten çıkan dosyaları depoya yükleyin: **Add file → Upload files**. `.github` klasörü de yüklenmeli. Mac Finder'da gizli klasörleri görmek için **Cmd + Shift + .** tuşlarına basın, sonra klasörü sürükleyin.

### 2. Drive bağlantısı (rclone)

Mac'te Terminal'i açın:

```bash
brew install rclone
rclone config
```

Sorulara şöyle cevap verin:
- `n` (yeni bağlantı) → isim: **`drive`** (tam olarak bu)
- Storage: listeden **Google Drive** numarasını yazın
- client_id ve client_secret: boş bırakıp Enter
- scope: **1** (tam erişim)
- service_account_file: boş, Enter
- Edit advanced config: **n**
- Use web browser to authenticate: **y** → açılan tarayıcıda av.erhaneren@gmail.com ile giriş yapıp izin verin
- Shared Drive: **n** → onaylayın: **y** → çıkış: **q**

Sonra kontrol edin ve ayar dosyasını kopyalayın:

```bash
rclone lsd drive:
cat ~/.config/rclone/rclone.conf
```

`[drive]` satırından başlayan metnin tamamını kopyalayın.

GitHub'da depo → **Settings → Secrets and variables → Actions → New repository secret**:
- Name: `RCLONE_CONF`
- Secret: kopyaladığınız metin

### 3. Deneme çalıştırması

**Actions → Mevzuat indir → Run workflow**, **Deneme** kutusunu işaretleyip çalıştırın. 10–20 dakika içinde Drive'da `Mevzuat_deneme` klasörü oluşur. Sonra **Katalog ve toplu madde dosyası** işini de deneme işaretli çalıştırın ve `Mevzuat_deneme/toplu/` klasörüne bakın.

Her işin özet sayfasında (Summary) kaç kayıt bulunduğu ve hatalar yazar. Ayrıntılı günlük Drive'da `_gunluk/` klasöründedir.

Deneme düzgün çalıştıysa başka bir şey yapmanıza gerek yok; zamanlanmış çalışmalar kendiliğinden başlar. `Mevzuat_deneme` klasörünü silebilirsiniz.

### İsteğe bağlı ayarlar

**Settings → Secrets and variables → Actions → Variables** altında:

| Değişken | Varsayılan | Anlamı |
|---|---|---|
| `DRIVE_KLASORU` | `Mevzuat` | Drive'daki ana klasör |
| `GUNCELLE_GUN` | `7` | Metinler kaç günde bir yeniden kontrol edilsin |
| `ARSIV_TIP` | `doc,pdf,html,html_eski` | Arşivden hangi biçimler indirilsin (yer kazanmak için `doc,html_eski`) |
| `SURE_DAKIKA` | `200` | Her çalışmada indirmeye ayrılan süre; kalan süre Drive'a yüklemeye kalır |

## Süre tahmini

- **guncel**: Yaklaşık 21 bin mevzuat × 3 dosya. 2–3 günde biter, sonra sadece haftalık kontrol yapar.
- **adalet**: 1–2 gün.
- **arsiv**: En uzun adım. Sürüm sayısına bağlı olarak 1–3 hafta sürebilir. Kalan iş ve tahmini süre her çalışmanın özetinde "indirilecek: N (tahmini X saat)" satırında yazar.

## Sık sorunlar

- **Liste gelmiyor / 403**: Resmi siteler GitHub sunucularını engelliyor olabilir. Günlükte görürseniz bana gönderin.
- **"RCLONE_CONF secret'ı eksik"**: 2. adımı tamamlayın.
- **Drive kotası doldu**: Ücretsiz 15 GB büyük ihtimalle yetmez. Google One ile alan artırabilir ya da `ARSIV_TIP` değişkenini `doc,html_eski` yaparak arşivden PDF'leri atlayabilirsiniz.

## Bilgisayarda çalıştırma

```bash
pip install requests
python mevzuat_bot.py --test --cikti deneme
```

Bütün seçenekleri görmek için: `python mevzuat_bot.py --help`
