# Virtuoso vs Ordewell Benchmark (`benchmarks/virtuoso-vs-ordewell/`)

Takip Issue: [itopall/virtuoso#13](https://github.com/itopall/virtuoso/issues/13)

> **V1 ve V2 Kesin Ayrımı:**
> - **V1 (`virtuoso-vs-ordewell-stock-reserve-2026-11-10`):** `reproducible: false` / `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS`. `/tmp` temizliğinde silinen V1 starter (`6f41fcf1...`), V1 Task 1 promptu (`5bf76282...`), V1 sürücüler, V1 snapshot'lar (`c89e2226...`, `bad828b1...`) ve V1 test paketleri kurtarılamamıştır (`MISSING`).
> - **V2 (`virtuoso-vs-ordewell-stock-reserve-v2`):** `v2_reproducible: true` / `RECONSTRUCTED_V2` & `NEW_INDEPENDENT_TESTS`. GitHub üzerinden klonlanıp yeniden kurulabilen, dondurulmuş Task 1/2/3 istemleri, nötr starter iskeleti, bağımsız black-box verifier ve fail-closed kanonik sürücülerdir. **V2'nin hazır olması, kayıp V1 kanıtlarının kurtarıldığı anlamına gelmez ve V2 üzerinde henüz gerçek model/benchmark koşusu yapılmamıştır.**

---

## 1. Dizin Yapısı ve Durum Matrisi

| Yol | İçerik | Provenance / Durum |
|---|---|---|
| `manifest.json` | V1 tarihsel provenance (`reproducible: false`) + V2 dondurulmuş SHA256 manifesti (`v2_reproducible: true`) | `VERIFIED` |
| `specifications/benchmark-spec.md` | V1 Issue #13 şartname özeti | `PARTIAL` (V1 prompt `MISSING`) |
| `specifications/v2-benchmark-spec.md` | V2 Task 1/2/3 DAG, API/error sözleşmeleri, TTL/concurrency ve retention politikası | `RECONSTRUCTED_V2` |
| `specifications/prompts/` | Dondurulmuş V2 Task 1 (`domain_concurrency`), Task 2 (`http_api`), Task 3 (`integration_readme`) promptları | `RECONSTRUCTED_V2` |
| `starter/MISSING.json` | V1 kayıp starter (`6f41fcf1...`) kaydı | `MISSING` (V1) |
| `starter/stock-reserve-service/` | Nötr Python standart kütüphane V2 starter deposu (çözüm kodu içermez) | `RECONSTRUCTED_V2` |
| `verifier/verify_benchmark.py` | Aşama duyarlı V2 siyah kutu doğrulayıcı (`--stage task1\|task2\|task3\|all`, `--self-test`, JSON rapor, exit 0/1/2) | `NEW_INDEPENDENT_TESTS` |
| `drivers/MISSING.json` | V1 kayıp sürücüler kaydı | `MISSING` (V1) |
| `drivers/virtuoso_driver.py` | Gerçek Virtuoso Python API (`CoordinationService`, `TaskSupervisor`, `GitWorktreeManager`, `ValidationPipeline`, `ReviewStore`) sürücüsü | `RECONSTRUCTED_V2` |
| `drivers/ordewell_driver.py` | Ordewell `v0.13.1` sürücüsü (`git >= 2.38` + `@ordewell/cli@0.13.1` preflight, `StageGateGuard` Task 2 koruma kapısı) | `RECONSTRUCTED_V2` |
| `drivers/bwrap_wrapper.sh` | Fail-closed Bubblewrap (`--unshare-net --unshare-pid --unshare-ipc`) sarmalayıcısı | `RECONSTRUCTED_V2` |
| `drivers/allowlist_proxy.py` | Kullanıcı alanı AF_UNIX CONNECT allowlist proxy'si (`api.openai.com:443`, `chatgpt.com:443`, `api.anthropic.com:443`, `claude.ai:443`) | `RECONSTRUCTED_V2` |
| `drivers/preflight_security_check.py` | Dosya ve ağ izolasyonu negatif kontrol güvenlik paketi | `RECONSTRUCTED_V2` |
| `results/historical-task1-results.json` | V1 tarihsel rapor değerleri | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| `results/v2-results-schema.json` | V2 sanitize edilmiş sonuç şeması (`0` koşu) | `READY` (V2) |

---

## 2. Güvenli Doğrulama Komutları (Model Çağrısı YOK)

Aşağıdaki komutların hiçbiri gerçek model/ajan veya Ordewell daemon başlatmaz:

```bash
# 1. Starter public smoke testleri (3 test)
(cd benchmarks/virtuoso-vs-ordewell/starter/stock-reserve-service && python3 -B -m unittest discover -s tests -v)

# 2. V2 siyah kutu verifier self-test (negatif starter kontrolü + pozitif referans)
python3 -B benchmarks/virtuoso-vs-ordewell/verifier/verify_benchmark.py --self-test

# 3. Allowlist egress proxy offline self-test
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/allowlist_proxy.py --self-test

# 4. Bubblewrap dosya & ağ izolasyonu negatif testleri
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/preflight_security_check.py

# 5. Virtuoso sürücü preflight (auth yoksa fail-closed BLOCKED exit 1; --dry-run-only ile READY) & model-free dry-run
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/virtuoso_driver.py --preflight --dry-run-only
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/virtuoso_driver.py --dry-run

# 6. Ordewell sürücü preflight (git < 2.38 / eksik CLI'da fail-closed BLOCKED exit 1) & StageGateGuard dry-run
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/ordewell_driver.py --preflight
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/ordewell_driver.py --dry-run

# 7. Depo testleri (manifest, SHA256, negatif kontrol, sürücüler)
python3 -B -m unittest discover -s tests -p "test_benchmark_*.py" -v
```

---

## 3. V2 Tasarım Kararları ve V1'den Farklar

1. **Enjekte Edilebilir Monotonik Saat (`clock=time.monotonic`):** `StockPool.__init__` varsayılan `time.monotonic` ile deterministik TTL ve sahte saat testlerine olanak tanır.
2. **Belirgin `InsufficientStockError(ValueError)` İstisnası:** V1'de belirsiz olan yetersiz stok istisna sınıfı starter'da sabitlenmiştir.
3. **Ordewell Otomatik Task 2 Koruması (`StageGateGuard`):** V1'de Ordewell `TaskOrchestrator` Task 1 bitiminde Task 2'ye otomatik geçmeye çalışmıştı; V2 `ordewell_driver.py` içindeki `StageGateGuard`, operatör aşama jetonu olmadan Task 2/3 girişini ve izin dışı dosya değişimlerini engeller.
4. **Sıfır Çözüm Kuralı:** `starter/stock-reserve-service/` içinde çözüm bulunmaz; verifier kasıtlı olarak eksik starter üzerinde her aşamada `exit 1` döndürür.

---

## 4. Kalıcılık, CI ve Artifact Retention Politikası

- **Git (`itopall/virtuoso`):** Şartnameler, dondurulmuş promptlar, V2 starter, sürücüler, verifier, `manifest.json` ve küçük sanitize edilmiş JSON özetleri tutulur.
- **GitHub Actions CI (`.github/workflows/benchmark-fixtures.yml`):** Yalnızca model çağrısız fixture, manifest, verifier self-test ve fail-closed preflight testlerini çalıştırır; workflow artifact retention süresi açıkça sınırlıdır (varsayılan GitHub limiti en fazla 90 gün).
- **GitHub Releases:** Uzun süreli saklanması gereken büyük sanitize edilmiş sonuç paketleri kalıcı Release varlıkları olarak yayımlanır.
- **Kesin Yasak:** API anahtarları, auth JSON dosyaları, `.env`, SSH anahtarları, özel host yolları, daemon DB'leri ve ham ajan oturum logları Git'e veya artifact'lara **asla** konulmaz.
