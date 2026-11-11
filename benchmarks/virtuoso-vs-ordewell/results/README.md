# Sonuç Raporları ve V1 / V2 Doğrulama Statüleri

Bu dizin, V1 tarihsel kayıtlarını ve V2 yeni benchmark sonuç şemasını **kesinlikle ayrı** dosyalar halinde saklar.

## 1. V1 Tarihsel Sonuçlar (`historical-task1-results.json`): `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS`

10 Kasım 2026 tarihinde yürütülen V1 Task 1 (`domain_concurrency`) koşularının kaynak snapshot commit'leri (`c89e2226...`, `bad828b1...`), prompt metni (`5bf76282...`), starter (`6f41fcf1...`), sürücüler ve 21 bağımsız test paketi `/tmp` temizliğinde silindiği için **mevcut durumda yeniden çalıştırılamaz ve bağımsız olarak doğrulanamaz**:

| Aday (V1) | Rapor Kaynağı | Bildirilen Süre (Wall / Agent) | Bildirilen Yerel Testler | Bildirilen 21 Bağımsız Test | Güncel Statü |
|---|---|---|---|---|---|
| **Virtuoso (`codex-cli 0.147.0`, `gpt-5.6-sol`)** | [#6770800081](https://github.com/itopall/virtuoso/issues/13#issuecomment-6770800081), [#6771925551](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771925551) | `91.18s` / `88.40s` | `9/9 PASS` | `21/21 PASS` | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| **Ordewell (`v0.13.1`, `codex-cli 0.147.0`, `gpt-5.6-sol`)** | [#6771647981](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771647981), [#6771925551](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771925551) | `95.71s` / `94.93s` | `10/10 PASS` | `18/21 PASS` (3 negatif stok hatası) | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |

- **Kayıp Kanıt / Engel Raporu:** [#6792360214](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792360214)
- **Hariç Tutulan Kanonik Olmayan İlk Deneme:** `run-task1-20261110-131039` (`NOT_CANONICAL`)

---

## 2. V2 Yeniden Üretilebilir Sonuç Şeması (`v2-results-schema.json`)

- **Durum:** `0` gerçek V2 model/ajan koşusu yapılmıştır (`executed_runs: []`).
- V2 koşuları başlatıldığında elde edilecek sanitize edilmiş JSON sonuçları **yalnız V2 altında** kaydedilecek ve V1 tarihsel sayılarıyla karşılaştırılıp aynı deneymiş gibi sunulmayacaktır.
- Büyük ham çıktı arşivleri için GitHub Actions Artifacts (en fazla 90 gün retention) veya kalıcı GitHub Releases (sır/token/auth/özel yol hariç) politikası uygulanır.
