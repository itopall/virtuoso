# Virtuoso vs Ordewell Benchmark (`benchmarks/virtuoso-vs-ordewell/`)

**Durum:** `BLOCKED` / `reproducible: false` (Önceki `/tmp` tabanlı benchmark kaynakları ve kanıt dosyaları yeniden başlatmada silinmiştir; bu dizin GitHub üzerinde kalıcı, denetlenebilir benchmark iskeletini ve geçmiş raporların doğrulama durumlarını saklar.)

Takip Issue: [itopall/virtuoso#13](https://github.com/itopall/virtuoso/issues/13)

---

## 1. Kapsam ve Amaç

Bu dizin, **Virtuoso** ile **Ordewell (`v0.13.1`)** orkestrasyon sistemlerini tarafsız bir Python stok rezervasyon servisi (`stock-reserve-service`) görevi üzerinde karşılaştıran benchmark'ın GitHub tabanlı kalıcı kaynağıdır.

10–11 Kasım 2026 tarihlerinde yapılan ilk Task 1 (`domain_concurrency`) koşularının kaynakları, sürücüleri, snapshot'ları ve bağımsız testleri `/tmp/benchmark`, `/tmp/benchmark-env`, `/tmp/benchmark-verifier` ve `/tmp/analysis_task1` altında tutulduğu için sistem yeniden başlatması sırasında `systemd-tmpfiles` (`/usr/lib/tmpfiles.d/tmp.conf`: `D /tmp 1777 root root -`) tarafından silinmiştir. Operatör kararı ([#6792551915](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792551915), [#6792589407](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792589407)) gereği:

- Tek kalıcı kaynak **GitHub (`itopall/virtuoso`)** deposudur.
- Kaybolan starter, sürücü, test ve snapshot dosyaları **kurtarılmış veya yeniden üretilmiş gibi gösterilmez**; yalnızca gerçekten doğrulanabilen provenance ve `MISSING` kayıtları tutulur.

---

## 2. `REPORTED` ile `VERIFIED` Ayrımı

Bu benchmark dizininde tüm sonuçlar ve kanıtlar iki kesin statü ile ayrılır:

| Statü | Anlamı | Ne Zaman Kullanılır? |
|---|---|---|
| **`VERIFIED`** | Depodaki sürümlü kaynak kod, dondurulmuş prompt/starter, bağımsız test paketi ve doğrulanabilir hash/commit kanıtlarıyla doğrudan yeniden üretilebilen ve doğrulanabilen sonuç. | Yalnızca tüm starter, prompt, driver, test ve çıktı snapshot/log kanıtları doğrulandığında. |
| **`REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS`** | Önceki Issue #13 raporlarında bildirilen, ancak dayanak snapshot commit'leri, prompt metni, bağımsız testler ve sürücüler `/tmp` temizliğinde kaybolduğu için artık bağımsız olarak doğrulanamayan tarihsel kayıt. | 10 Kasım 2026 Task 1 raporları ([#6770800081](https://github.com/itopall/virtuoso/issues/13#issuecomment-6770800081), [#6771647981](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771647981), [#6771925551](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771925551)) için. |

> **Önemli:** Tarihsel metrikler (`91.18s` vs `95.71s`, `21/21` vs `18/21`) ve referans hash/commit değerleri (`6f41fcf1...`, `a8035c12...`, `5bf76282...`, `c89e2226...`, `bad828b1...`) yalnızca tarihsel rapor referansıdır; kesin doğrulanmış güncel PASS kanıtı olarak kabul edilmez.

---

## 3. Dizin Yapısı ve Mevcut Durum

| Yol | İçerik | Mevcut Durum |
|---|---|---|
| `manifest.json` | Makine okunur benchmark, provenance, metrik ve kayıp kanıt manifesti | `VERIFIED` (JSON sözdizimi ve şema testiyle doğrulandı) |
| `specifications/` | Benchmark görev tanımı, DAG ve güvenlik protokolü özeti | `PARTIAL` (Şartname Issue #13'ten derlendi; birebir Task 1 prompt metni `MISSING`) |
| `starter/` | `stock-reserve-service` başlangıç deposu provenance kaydı | `MISSING` (Orijinal `6f41fcf1...` deposu `/tmp` kaybında silindi) |
| `drivers/` | Orkestrasyon sürücüleri ve sandbox/proxy betikleri manifesti | `MISSING` (`virtuoso_driver.py`, `ordewell_prep.sh`, `bwrap_wrapper.sh` silindi) |
| `tests/` | Kabul ve bağımsız kalite testleri manifesti | `MISSING` (21 kalite testi ve 25 HTTP verifier testi silindi) |
| `results/` | Issue #13 tarihsel sonuç kaynakları ve doğrulama statüleri | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| `reports/` | Kanıt özeti ve makine okunur kayıp dosya envanteri | `VERIFIED` (Kayıp durumu [#6792360214](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792360214) ile uyumlu) |

---

## 4. Yeniden Üretilebilirlik İçin Gereken Eksikler

Mevcut durumda `manifest.json` içinde `"reproducible": false` tanımlıdır. Yeni ve yeniden üretilebilir bir benchmark koşusu yapılmadan önce şu eksikler Git altında sürümlenerek tamamlanmalıdır:

1. **`starter/` yeniden yazımı ve dondurulması:** `stock-reserve-service` Python başlangıç iskeleti (`models.py` arayüzü, başlangıç HTTP sunucusu ve public starter testleri) oluşturulup Git'e commit edilmelidir.
2. **Dondurulmuş görev prompt'ları (`specifications/`):** Task 1 (`domain_concurrency`), Task 2 (`http_api`) ve Task 3 (`integration_readme`) için kesin prompt metinleri ve SHA256 özetleri eklenmelidir.
3. **Sürücü ve sandbox sarmalayıcıları (`drivers/`):**
   - Virtuoso kanonik Python API sürücüsü (gerçek `PlanService` → `TaskSupervisor` → `CoordinationService` → `ValidationPipeline` → snapshot/fingerprint → `ReviewStore`),
   - Ordewell `v0.13.1` hazırlık/çalıştırma sürücüsü,
   - Fail-closed Bubblewrap (`bwrap --unshare-net --unshare-pid --unshare-ipc`) ve AF_UNIX allowlist egress proxy betikleri (gizli bilgi ve özel host yolu içermeden).
4. **Bağımsız test paketleri (`tests/`):** Task 1 domain/concurrency kalite testleri ve dış HTTP black-box kabul testleri temizden yazılıp sürümlenmelidir.
5. **İzole araç zinciri gereksinimi:** Ordewell worktree izolasyonu `git >= 2.38` gerektirir; Ubuntu 22.04 sistem Git'i (`2.34.1`) yerine izole `git >= 2.38` ve sabitlenmiş `@ordewell/cli@0.13.1` (`/tmp` dışında geçici çalışma alanı veya CI runner üzerinde) sağlanmalıdır.

---

## 5. Doğrulama Komutları (Yalnız Manifest ve Şema Kontrolü)

Bu aşamada **hiçbir benchmark veya model çalıştırması yapılmaz**. Yalnızca depodaki manifest ve JSON dosyalarının sözdizimi/provenance bütünlüğü doğrulanır:

```bash
python3 -B -m unittest discover -s tests -p "test_benchmark_manifest.py"
git diff --check
```

---

## 6. Gelecekte CI ve Artifact Saklama Politikası

Gelecek benchmark turlarında aynı `/tmp` veri kaybının tekrarlanmaması için aşağıdaki kalıcılık kuralları uygulanır:

1. **Git Deposu (`itopall/virtuoso`):**
   - Benchmark şartnameleri, dondurulmuş prompt dosyaları ve SHA256 özetleri,
   - `starter/` kaynak kodu, `drivers/` ve sandbox/proxy betikleri (yalnız şablonlanmış, sır ve kişisel host yolu içermeyen),
   - Bağımsız test paketleri (`tests/`),
   - Makine okunur `manifest.json` ve küçük, temizlenmiş (sanitized) özet sonuç raporları (`results/`, `reports/`).
2. **GitHub Actions Artifacts / GitHub Releases:**
   - Büyük stdout/stderr logları, ham zamanlama izleri ve per-run arşiv paketleri Git deposunu şişirmemek için GitHub Actions Artifacts veya GitHub Releases üzerinde tutulabilir.
   - **Retention Uyarısı:** GitHub Actions artifacts **süresiz değildir** (GitHub tarafından yapılandırılan retention süresi sonunda — varsayılan olarak en fazla 90 gün — otomatik olarak silinirler). Uzun ömürlü kalıcılık gereken sanitized kanıt arşivleri ya küçük özetler olarak Git'e işlenmeli ya da kalıcı GitHub Releases varlıkları olarak yayımlanmalıdır.
3. **Kesin Yasaklar (Güvenlik Hijyeni):**
   - API anahtarları, OAuth/session auth dosyaları, `.env`, SSH anahtarları, özel host kullanıcı yolları, daemon SQLite veritabanları, canlı ajan worktree'leri ve ham (maskelenmemiş) model oturum logları **asla** Git'e veya herkese açık artifact'lara konulmaz.
