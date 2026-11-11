# Kanıt Özeti ve Kayıp Dosyalar Raporu

**Kapsam:** Issue #13 kapsamında 10–11 Kasım 2026 tarihlerinde yürütülen Virtuoso vs Ordewell Task 1 benchmark sürecinin tam kanıt ve kayıp envanteri.

---

## 1. Birincil Issue #13 Rapor Zinciri

| Aşama | Issue #13 Yorumu | Tarih (UTC) | Statü |
|---|---|---|---|
| Kanonik olmayan ilk Task 1 denemesi ve reddi (`NOT_CANONICAL`) | [#6768294072](https://github.com/itopall/virtuoso/issues/13#issuecomment-6768294072), [#6768578329](https://github.com/itopall/virtuoso/issues/13#issuecomment-6768578329) | 2026-11-10T13:15–13:27Z | `EXCLUDED_NOT_CANONICAL` |
| Virtuoso model çağrısız kanonik dry-run zinciri | [#6769610095](https://github.com/itopall/virtuoso/issues/13#issuecomment-6769610095), [#6770054956](https://github.com/itopall/virtuoso/issues/13#issuecomment-6770054956) | 2026-11-10T14:14–14:32Z | `HISTORICAL_DRY_RUN` |
| **Virtuoso gerçek Codex Task 1 raporu** | [#6770800081](https://github.com/itopall/virtuoso/issues/13#issuecomment-6770800081) | 2026-11-10T15:03:15Z | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| **Ordewell gerçek Task 1 raporu** | [#6771647981](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771647981) | 2026-11-10T15:36:21Z | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| **Task 1 Bağımsız Kalite Karşılaştırması** | [#6771925551](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771925551) | 2026-11-10T15:47:33Z | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| **Kayıp Kanıt / `BLOCKED` Raporu** | [#6792360214](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792360214) | 2026-11-11T09:36:24Z | `VERIFIED_BLOCKED` |
| **GitHub Kalıcılık Kararı ve PR Onayı** | [#6792551915](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792551915), [#6792589407](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792589407) | 2026-11-11T09:45–09:47Z | `ACTIVE_DECISION` |

---

## 2. Veri Kaybının Doğrulanan Kök Nedeni

- Tüm izole benchmark varlıkları (`/tmp/benchmark`, `/tmp/benchmark-env`, `/tmp/benchmark-verifier`, `/tmp/analysis_task1`) geçici `/tmp` dosya sisteminde tutuldu.
- Ana bilgisayarın kapatılıp yeniden başlatılması sırasında `/usr/lib/tmpfiles.d/tmp.conf` içindeki `D /tmp 1777 root root -` kuralı `/tmp` dizinini tamamen temizledi.
- Yorum [#6792360214](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792360214) kapsamında yapılan aramada starter repo, snapshot commit'leri (`c89e22261dae4117a1e7cc9dc9b002101033af33`, `bad828b1936ed3567dfa466fecef0a654637d2a2`), 21 bağımsız test ve 25 HTTP verifier için kalıcı yedek bulunamadı.

---

## 3. Şu Anda Doğrulanabilenler vs Doğrulanamayanlar

### Doğrulanabilenler (`VERIFIED`)
1. `itopall/virtuoso` çekirdek kaynak kodu (`virtuoso/core/reviews.py`, `virtuoso/core/task_service.py`, `virtuoso/core/plan_service.py`) içindeki insan onay kapısı ve snapshot bağımlılık sözleşmeleri.
2. `/usr/lib/tmpfiles.d/tmp.conf` üzerindeki `D /tmp 1777 root root -` yapılandırması ve `/tmp/benchmark*` ile `/tmp/analysis*` dizinlerinin diskte mevcut olmaması.
3. Sistem Git sürümünün `2.34.1` olması (Ordewell `MINIMUM_GIT = '2.38'` gereksinimi için izole Git gerekliliği devam etmektedir).

### Doğrulanamayanlar (`REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` / `MISSING`)
1. Virtuoso `c89e22261dae4117a1e7cc9dc9b002101033af33` ve Ordewell `bad828b1936ed3567dfa466fecef0a654637d2a2` Git nesneleri, diff'leri ve kalıcı store/DB kayıtları.
2. Starter `6f41fcf1ca361886b0e91cec10cf1884fb823306` (tree `a8035c126b381b84bfd3bbda852272751d1ce86d`) kaynak dosyaları.
3. SHA256 `5bf7628232597435eaafef814167435bbc344bf05b1532ba9633b508526db77f` özetli Task 1 birebir istem metni.
4. 21 bağımsız Task 1 kalite testi (ve Ordewell'in başarısız olduğu bildirilen 3 negatif stok testinin gerçek stack trace çıktıları).
5. 25 harici HTTP black-box kabul testi.
6. `virtuoso_driver.py`, `ordewell_prep.sh`, `bwrap_wrapper.sh`, `allowlist_proxy.py`, `preflight_security_check.py`, `benchmark_metrics.jsonl` ve `ordewell_canonical_task1_report.json`.

---

## 4. V2 Yeniden İnşa Notu (`RECONSTRUCTED_V2` / `NEW_INDEPENDENT_TESTS`)

- Kaybolan V1 dosyaları yukarıdaki `MISSING` statüsünü kalıcı olarak korur ve kurtarılmış sayılmaz.
- Ayrı bir **V2 Benchmark Paketi** (`manifest.json` → `v2_benchmark`) olarak nötr `starter/stock-reserve-service/`, dondurulmuş Task 1/2/3 prompt'ları (`specifications/prompts/`), `verifier/verify_benchmark.py` (`NEW_INDEPENDENT_TESTS`) ve fail-closed kanonik sürücüler (`drivers/`) oluşturulmuştur; V2 üzerinde henüz gerçek model koşusu yapılmamıştır.
