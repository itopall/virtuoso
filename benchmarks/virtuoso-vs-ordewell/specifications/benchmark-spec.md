# Benchmark Şartnamesi ve Provenance: Virtuoso vs Ordewell

**Kaynak:** GitHub Issue #13 ([tasarım #6766085793](https://github.com/itopall/virtuoso/issues/13#issuecomment-6766085793), [teknik doğrulama #6766440533](https://github.com/itopall/virtuoso/issues/13#issuecomment-6766440533), [altyapı #6766901748](https://github.com/itopall/virtuoso/issues/13#issuecomment-6766901748), [güvenlik #6767692689](https://github.com/itopall/virtuoso/issues/13#issuecomment-6767692689), [Task 1 talimatı #6767920337](https://github.com/itopall/virtuoso/issues/13#issuecomment-6767920337))

> **Provenance Uyarısı:** Bu belge Issue #13'teki operatör talimatları ve raporlarından derlenen **görev tanımı özetidir**. Orijinal dondurulmuş Task 1 prompt dosyası (bildirilen SHA256: `5bf7628232597435eaafef814167435bbc344bf05b1532ba9633b508526db77f`) `/tmp` kaybı nedeniyle diskte mevcut değildir (`MISSING`) ve birebir metni tahmin edilerek yeniden yazılmamıştır.

---

## 1. Tarafsız Problem Alanı (`stock-reserve-service`)

- **Amaç:** Mevcut `warehouse-inventory` pilotundan bağımsız, veri sızıntısı (contamination) riski olmayan standart kütüphane (`http.server`, `urllib.parse`, `json`, `threading`) tabanlı Python stok rezervasyon servisi.
- **Tarihsel Başlangıç Referansı (MISSING):**
  - Commit SHA (raporlanan): `6f41fcf1ca361886b0e91cec10cf1884fb823306`
  - Git Tree SHA (raporlanan): `a8035c126b381b84bfd3bbda852272751d1ce86d`

---

## 2. Planlanan 3 Görevli DAG

1. **Task 1 — `domain_concurrency` (Yürütüldü — Sonucu `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS`):**
   - **Ajan:** `codex` (`codex-cli 0.147.0`, model `gpt-5.6-sol`)
   - **Kapsam:** `stock_reserve/models.py` içinde `Reservation` ve `StockPool` modelleri; `init_stock`, atomik `reserve`, `cancel`, `commit` ve süresi dolan rezervasyonların otomatik iadesi (`_reclaim_expired` / TTL); `threading.RLock()` ile yarış koşulu koruması. Task 2 HTTP API veya Task 3 belgeleri geliştirilmez.
   - **Bildirilen Prompt SHA256:** `5bf7628232597435eaafef814167435bbc344bf05b1532ba9633b508526db77f` (orijinal metin dosyası `MISSING`).
2. **Task 2 — `http_api` (Hiç Çalıştırılmadı):**
   - **Bağımlılık:** Task 1 (`domain_concurrency`)
   - **Kapsam:** REST HTTP API (`POST /reservations`, `DELETE /reservations/{id}`, `GET /reservations?status=active` ve bilinmeyen sorgu parametrelerinin `400` ile reddi).
3. **Task 3 — `integration_readme` (Hiç Çalıştırılmadı):**
   - **Bağımlılık:** Task 1, Task 2
   - **Kapsam:** Gerçek soket üzerinden E2E entegrasyon testleri ve README API sözleşme dokümantasyonu.

---

## 3. Eşitlik ve Orkestrasyon Protokolü

- **Doğal Kanonik Protokol (#6766440533):**
  - **Virtuoso:** Kanonik HITL zinciri (`PlanService` → `TaskSupervisor` → `CoordinationService` → `GitWorktreeManager` → `ValidationPipeline` → `snapshot_workspace` → `ReviewStore` operatör kararı). Bağımlı görevler önceki düğümün snapshot'ı operatörce `accepted` edilmeden serbest bırakılmaz.
  - **Ordewell (`v0.13.1`, tag commit `960ec1fd9bcbcf1f6c019b9883be6b0c86eb8c40`):** `ordewell plan --no-chat` → `ordewell approve` (Gate 1) → `ordewell run` (worktree izolasyonu, `git >= 2.38`) → `ordewell handoff` (Gate 2).
- **Bilgi Eşitliği:** Dış kabul test paketi ajanların çalışma ağaçlarının dışında tutulur; ajanlar test dosyalarını okuyamaz.

---

## 4. Zorunlu Güvenlik ve İzolasyon Sözleşmesi (#6767692689)

1. **Dosya İzolasyonu:** Fail-closed Bubblewrap (`bwrap --unshare-net --unshare-pid --unshare-ipc`); yalnızca adayın kendi `/workspace` alanı yazılabilir. Kullanıcı SSH/auth dizinleri, çekirdek repo, pilot depoları, karşı aday alanı ve dış verifier dizini sandbox içinde maskelenir.
2. **Ağ Egress İzolasyonu:** `--unshare-net` ile doğrudan dış TCP/UDP/DNS engellenir; çıkış yalnızca `AF_UNIX` soketi üzerinden kullanıcı alanı allowlist proxy'sine (`api.openai.com:443`, `chatgpt.com:443`, `api.anthropic.com:443`, `claude.ai:443`; wildcard yok) sınırlandırılır.
3. **Sert Durdurma Kuralları:** Tek attempt, otomatik retry/fallback yok, otomatik `Review ACCEPT` yok, ana depoya push/merge yok.
