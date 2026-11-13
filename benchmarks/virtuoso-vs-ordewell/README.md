# Virtuoso vs Ordewell Benchmark (`benchmarks/virtuoso-vs-ordewell/`)

Takip Issue: [itopall/virtuoso#13](https://github.com/itopall/virtuoso/issues/13)

> **V1 ve V2 Kesin Ayrımı:**
> - **V1 (`virtuoso-vs-ordewell-stock-reserve-2026-11-10`):** `reproducible: false` / `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS`. `/tmp` temizliğinde silinen V1 starter (`6f41fcf1...`), V1 Task 1 promptu (`5bf76282...`), V1 sürücüler, V1 snapshot'lar (`c89e2226...`, `bad828b1...`) ve V1 test paketleri kurtarılamamıştır (`MISSING`).
> - **V2 (`virtuoso-vs-ordewell-stock-reserve-v2`):** `v2_reproducible: true` / `RECONSTRUCTED_V2` & `NEW_INDEPENDENT_TESTS`. GitHub üzerinden klonlanıp yeniden kurulabilen, dondurulmuş Task 1/2/3 istemleri, nötr starter iskeleti, bağımsız black-box verifier ve fail-closed sürücülerdir. **V2 üzerinde henüz gerçek model/ajan benchmark koşusu yapılmamıştır (`executed_runs: []`), ayrıca Ordewell `TaskOrchestrator`/`StructuredRunner` canlı entegrasyonu ve Virtuoso canlı `--run` modu şu aşamada `BLOCKED` statüsündedir.**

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
| `drivers/virtuoso_driver.py` | Virtuoso Python API (`CoordinationService`, `TaskSupervisor`, `GitWorktreeManager`, `ValidationPipeline`, `ReviewStore`) dry-run & preflight sürücüsü (`--run` `BLOCKED_NO_LIVE_RUN_MODE`) | `RECONSTRUCTED_V2` |
| `drivers/ordewell_driver.py` | Ordewell `v0.13.1` preflight + `StageGateGuard` / `OrdewellOrchestrationBoundary` / `IsolatedOrdewellDaemon` (yalnız `run_task` allowlist'i, terminal duruma kadar poll, efektif ayar geri-okuması, entegrasyon dalı diff doğrulaması; kapı durumu `BLOCKED_UNSAFE_AUTOPROGRESSION`, `--daemon-smoke` = `REAL_DAEMON_SCRIPT_SMOKE_VERIFIED`) | `RECONSTRUCTED_V2` |
| `drivers/readiness_report.py` | Tek komutluk modelsiz V2 canlı önkoşul kontrolü (`READY` / `BLOCKED` / `NOT_VERIFIED`; her kontrol READY değilse sıfır olmayan çıkış kodu, otomatik `/tmp` keşfi yok, sıfır gizli veri sızıntısı) | `RECONSTRUCTED_V2` |
| `drivers/bwrap_wrapper.sh` | Fail-closed Bubblewrap (`--clearenv --unshare-net --unshare-pid --unshare-ipc`, `--ro-workspace`, loopback köprü) sarmalayıcısı | `RECONSTRUCTED_V2` |
| `drivers/allowlist_proxy.py` | Tamponsuz AF_UNIX HTTP CONNECT allowlist proxy (`api.openai.com:443`, `chatgpt.com:443`, `api.anthropic.com:443`, `claude.ai:443`) + `--bridge-unix` loopback köprüsü | `RECONSTRUCTED_V2` |
| `drivers/preflight_security_check.py` | Dosya, env (`--clearenv`), `--ro-workspace`, loopback egress köprü ve ağ izolasyonu negatif kontrol güvenlik paketi | `RECONSTRUCTED_V2` |
| `drivers/review_hold/` | Opt-in daemon-side review hold POC (`@ordewell/core@0.13.1`): `review_hold_gate.js` bloğu `TaskOrchestrator.claim`/`startRefusal`'a eklenir; `review_hold_patch.py` yalnız ayrı kopyaya uygular (pinli ön/son SHA256, idempotent, `rollback`), `review_hold_operator.py` Ed25519 operatör ACCEPT'i imzalar. Gerçek daemon testleri: `tests/test_benchmark_ordewell_review_hold.py`. Hüküm `BLOCKED_EVIDENCE` (operatör anahtar saklama, MCP taşıma, AI runner kanıtlanmadı); kapı `BLOCKED_UNSAFE_AUTOPROGRESSION` kalır | `POC` |
| `reports/ordewell-gate-verification.md` | `@ordewell/web@0.13.1` Task 1 -> Task 2 kapısı: sürücü tarafı kapsamı, gerçek daemon script/HTTP kanıtı ve doğrulanmayan kapsam (`BLOCKED_UNSAFE_AUTOPROGRESSION`) | `RECONSTRUCTED_V2` |
| `results/historical-task1-results.json` | V1 tarihsel rapor değerleri | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| `results/v2-results-schema.json` | V2 sanitize edilmiş sonuç şeması (`0` koşu) | `READY` (V2) |

---

## 2. Güvenli Doğrulama Komutları (Model Çağrısı YOK)

Aşağıdaki komutların hiçbiri gerçek model/ajan veya canlı Ordewell daemon başlatmaz:

```bash
# 1. Starter public smoke testleri (3 test)
(cd benchmarks/virtuoso-vs-ordewell/starter/stock-reserve-service && python3 -B -m unittest discover -s tests -v)

# 2. V2 siyah kutu verifier self-test (negatif starter kontrolü + pozitif referans)
python3 -B benchmarks/virtuoso-vs-ordewell/verifier/verify_benchmark.py --self-test

# 3. Allowlist egress proxy offline self-test (403, pipelined CONNECT+TLS, loopback köprü)
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/allowlist_proxy.py --self-test

# 4. Bubblewrap dosya, env (--clearenv), egress bridge ve ağ izolasyonu negatif testleri
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/preflight_security_check.py

# 5. Virtuoso sürücü preflight (codex+claude CLI, auth ve VIRTUOSO_BENCHMARK_EGRESS_SOCK yoksa BLOCKED exit 1; --dry-run-only ile READY) & dry-run
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/virtuoso_driver.py --preflight --dry-run-only
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/virtuoso_driver.py --dry-run

# 6. Ordewell sürücü preflight, harici StageGateGuard dry-run ve modelsiz gerçek daemon smoke
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/ordewell_driver.py --preflight
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/ordewell_driver.py --dry-run
# (gerçek daemon artefaktları açıkça verilmelidir; SHA256 pinli değilse REAL_DAEMON_NOT_VERIFIED)
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/ordewell_driver.py --daemon-smoke \
  --web-server-main <prefix>/node_modules/@ordewell/web/dist/server/main.js \
  --core-index-js <prefix>/node_modules/@ordewell/core/dist/index.js

# 7. Tek komutluk modelsiz canlı hazırlık raporu (READY / BLOCKED / NOT_VERIFIED)
python3 -B benchmarks/virtuoso-vs-ordewell/drivers/readiness_report.py

# 8. Depo testleri (manifest, SHA256, negatif kontrol, sürücüler, yarış/stres)
python3 -B -m unittest discover -s tests -p "test_benchmark_*.py" -v
```

---

## 3. V2 Tasarım Kararları, V1'den Farklar ve Açık Canlı-Entegrasyon Sınırları

1. **Enjekte Edilebilir Monotonik Saat (`clock=time.monotonic`):** `StockPool.__init__` varsayılan `time.monotonic` ile deterministik TTL ve sahte saat testlerine olanak tanır.
2. **Belirgin `InsufficientStockError(ValueError)` İstisnası:** V1'de belirsiz olan yetersiz stok istisna sınıfı starter'da sabitlenmiştir.
3. **Ordewell Otomatik Task 2 Koruması (`BLOCKED_UNSAFE_AUTOPROGRESSION`, yalnız sürücü tarafı):** `@ordewell/core@0.13.1` içinde `run_task` yanıtı yalnızca *spawn onayıdır*; sürücü görevi terminal duruma (`completed` + geçen verdict + boşta koşu) kadar sınırlı süreyle poll eder, `failed`/zaman aşımı/bilinmeyen durumda fail-closed kalır. `IsolatedOrdewellDaemon` izole `HOME` + `ORDEWELL_SETTINGS_PATH`, `ORDEWELL_AUTONOMOUS_MODE=false`, `ORDEWELL_APPROVAL_MODE=deny`, `supervisorLevel=off`, `autorun=false`, `mergeAtGatesAutomatically=false` zorlar ve `GET /api/settings` ile efektif değerleri geri okur. `StageGateGuard` Task 2/3 için önceki aşamanın terminal + açık operatör `ACCEPT` + aynı workspace/oturum/commit bağlamını şart koşar. **Bu kapı yalnız Python sürücüsündedir:** daemon bearer token'ını okuyabilen herhangi bir istemci (CLI/UI/ajan alt süreci) Task 2'yi doğrudan başlatabilir; bu nedenle `ORDEWELL_GATE_VERIFIED` iddia edilmez. Modelsiz gerçek daemon kanıtı yalnız script/HTTP kapsamındadır (`REAL_DAEMON_SCRIPT_SMOKE_VERIFIED`); `type: ai` / `StructuredRunner` / AI worktree merge kapısı `NOT_VERIFIED`. Canlı `--run` çift kilitli ve fail-closed kalır (`BLOCKED_LIVE_CONFIRMATION_REQUIRED` / `BLOCKED_UNSAFE_AUTOPROGRESSION`); host üzerinde `git >= 2.38`, `ordewell` CLI, izole auth ve egress soketi eksikleri nedeniyle canlı hazırlık `BLOCKED` raporlanır. Ayrıntı: `reports/ordewell-gate-verification.md`.
4. **Virtuoso Kanonik Orkestrasyon (`VirtuosoCanonicalOrchestrator`) ve Çift Kilitli `--run`:** `virtuoso_driver.py` gerçek `CoordinationService`, `PlanService`, `TaskSupervisor`, `GitWorktreeManager`, `CodexAdapter` (Task 1/3), `ClaudeCodeAdapter` (Task 2), `ValidationPipeline`, `ReviewStore` ve `PlanPublishService` (yalnızca preflight) bağlantılarını içerir. Task 2 yalnızca Task 1 `ReviewStatus.ACCEPTED` sonrası, Task 3 yalnızca Task 2 `ReviewStatus.ACCEPTED` sonrası açılır; incelemeler otomatik onaylanmaz (`PENDING` kalır). Canlı `--run` hem `--confirm-live` hem tam canlı preflight ile çift kilitlidir (`BLOCKED_LIVE_CONFIRMATION_REQUIRED` / `BLOCKED`).
5. **Sıfır Çözüm Kuralı:** `starter/stock-reserve-service/` içinde çözüm bulunmaz; verifier kasıtlı olarak eksik starter üzerinde her aşamada `exit 1` döndürür.

---

## 4. Kalıcılık, CI ve Artifact Retention Politikası

- **Git (`itopall/virtuoso`):** Şartnameler, dondurulmuş promptlar, V2 starter, sürücüler, verifier, `manifest.json` ve küçük sanitize edilmiş JSON özetleri tutulur.
- **GitHub Actions CI (`.github/workflows/benchmark-fixtures.yml`):** Yalnızca model çağrısız fixture, manifest, güvenlik önkontrolü, verifier self-test ve PR diff (`origin/<base>...HEAD`) denetimini çalıştırır; workflow artifact retention süresi açıkça `14` gün ile sınırlıdır.
- **GitHub Releases:** Uzun süreli saklanması gereken büyük sanitize edilmiş sonuç paketleri kalıcı Release varlıkları olarak yayımlanır.
- **Kesin Yasak:** API anahtarları, auth JSON dosyaları, `.env`, SSH anahtarları, özel host yolları, daemon DB'leri ve ham ajan oturum logları Git'e veya artifact'lara **asla** konulmaz.
