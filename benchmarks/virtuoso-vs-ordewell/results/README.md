# Tarihsel Sonuç Raporları ve Doğrulama Statüsü

Bu dizin, 10 Kasım 2026 tarihinde yürütülen Virtuoso vs Ordewell Task 1 (`domain_concurrency`) benchmark koşularının GitHub Issue #13 üzerindeki rapor kaynaklarını ve güncel doğrulama statülerini kaydeder.

## Güncel Doğrulama Statüsü: `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS`

Aşağıdaki tarihsel metrikler Issue #13 yorumlarında raporlanmış olup, kaynak snapshot commit'leri, prompt metni, sürücüler ve 21 bağımsız test paketi `/tmp` temizliğinde silindiği için **mevcut durumda yeniden çalıştırılamaz ve bağımsız olarak doğrulanamaz**:

| Aday | Rapor Kaynağı | Bildirilen Süre (Wall / Agent) | Bildirilen Yerel Testler | Bildirilen 21 Bağımsız Test | Güncel Statü |
|---|---|---|---|---|---|
| **Virtuoso (`codex-cli 0.147.0`, `gpt-5.6-sol`)** | [#6770800081](https://github.com/itopall/virtuoso/issues/13#issuecomment-6770800081), [#6771925551](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771925551) | `91.18s` / `88.40s` | `9/9 PASS` | `21/21 PASS` | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |
| **Ordewell (`v0.13.1`, `codex-cli 0.147.0`, `gpt-5.6-sol`)** | [#6771647981](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771647981), [#6771925551](https://github.com/itopall/virtuoso/issues/13#issuecomment-6771925551) | `95.71s` / `94.93s` | `10/10 PASS` | `18/21 PASS` (3 negatif stok hatası) | `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` |

- **Kayıp Kanıt / Engel Raporu:** [#6792360214](https://github.com/itopall/virtuoso/issues/13#issuecomment-6792360214)
- **Hariç Tutulan Kanonik Olmayan İlk Deneme:** `run-task1-20261110-131039` ([#6768294072](https://github.com/itopall/virtuoso/issues/13#issuecomment-6768294072), [#6768578329](https://github.com/itopall/virtuoso/issues/13#issuecomment-6768578329)) dış sürücü üzerinden doğrudan `codex exec` çağırdığı için `NOT_CANONICAL` olarak işaretlenmiş ve karşılaştırma dışında tutulmuştur.
- **Kayıp Ham Sonuç Dosyaları:** `ordewell_canonical_task1_report.json` ve `benchmark_metrics.jsonl` `/tmp` içinde kaldığı için silinmiştir (`MISSING`).
