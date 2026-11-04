# Virtuoso Masaüstü Teslimat Planı (M0 – M5)

- **Tarih:** 2026-11-04
- **Durum:** M0 Taslağı (Rework Revizyonu)
- **Bağlantılı Issue:** https://github.com/itopall/virtuoso/issues/1
- **Temel Dal:** `master` (`08e91ba175dfb39707e1d62c5be92312c8aa02f0`)

Bu belge, Virtuoso'nun gelişmiş bir masaüstü çoklu ajan orkestrasyon ortamına dönüştürülmesini sağlayan küçük, bağımsız ve doğrulanabilir geliştirme aşamalarını tanımlamaktadır.

---

## 1. Genel İlkeler ve Kabul Kriterleri

1. **Çekirdeği Koru:** Python orkestrasyon çekirdeği sıfırdan yazılmayacak; mevcut kanıtlanmış durum geçişleri (`CoordinationService`, `TaskSupervisor`, `GitWorktreeManager`) temel alınacaktır.
2. **Antigravity Sınırı:** Antigravity yalnızca salt-okunur plan eleştirmeni (`critic`) kalacak; ayrı onaylanmış bir mimari olmadan kod değiştirme yetkisi verilmeyecektir.
3. **Ayrık Onay ve Yayınlama:** Görev tamamlama ve doğrulama asla otomatik yayınlama (`publish` / `push`) yapmayacaktır. İnsan onayı ve yayınlama adımları kesin olarak ayrı tutulacaktır.
4. **Bağımsız PR'lar:** Her aşama (M0'dan M5'e) bağımsız bir Git dalı ve PR olarak açılacak; insan incelemesi olmadan `master` dalına birleştirilmeyecektir.
5. **Lisans Hijyeni:** AGPL/GPL veya ELv2 lisanslı hiçbir kod depoya kopyalanmayacaktır. MIT/Apache lisanslı referanslarda ise telif ve bildirim yükümlülüklerine sıkı sıkıya uyulacaktır.
6. **Yetkili API Sınırı:** Masaüstü arayüzü doğrudan çekirdek durumunu (JSON/state dosyaları) mutasyona uğratamaz; tüm işlemler `virtuoso.core.task_service.CoordinationService` veya yetkili IPC gateway uçları üzerinden yürütülür.

---

## 2. Aşamalı Yol Haritası (Milestones)

### M0 — Mevcut Durum Denetimi ve Masaüstü Mimari Kararı (Bu Aşama)
- **Hedef:** Mevcut çekirdeğin, testlerin, güvenlik sınırlarının ve referans projelerin analizi; masaüstü çerçeve kararının tespiti.
- **Kapsam:**
  - Mevcut 702 testin taze çalıştırılması ve doğrulanması.
  - PySide6 / Qt 6, Electron ve Tauri v2 karşılaştırması ve ADR yazımı.
  - 8 referans projenin analiz edilip lisans doğrulamalarıyla birlikte özellik matrisinin oluşturulması.
  - `docs/desktop/ARCHITECTURE_DECISION.md`, `docs/desktop/FEATURE_MATRIX.md`, `docs/desktop/DELIVERY_PLAN.md` belgelerinin sunulması.
- **Doğrulama / Kanıt:** 702/702 test başarıyla geçti (197.0s). Kod değişikliği içermeyen, salt dokümantasyon PR'ı.

---

### M1 — Linux Masaüstü MVP'si (İki Aşamalı Teslimat: M1a ve M1b)

MVP'nin 7 günlük teslimat takvimini riske atmamak için M1 iki aşamaya bölünmüştür:

#### M1a — Dikey Dilim Masaüstü MVP'si (Vertical Slice MVP)
- **Hedef:** En kritik kullanıcı yolculuğunu (User Journey) uçtan uca çalışır hale getiren, hafif ve odaklı ilk masaüstü arayüzü.
- **Kapsam:**
  1. **Proje ve Görev Ağacı:** Projeleri, aktif hedefleri ve görevleri listeleyen yerel ağaç görünümü (`QTreeView`).
  2. **Tek Görev Log İzleyici:** Seçili tek bir görevin log çıktısını metin olarak takip etme (`QPlainTextEdit` tail/log viewer).
  3. **İnceleme ve Karar Verme (Review Decisions):**
     - Görevi Kabul Et (`Accept Task`).
     - Yeniden Çalışma İste (`Request Rework`).
  4. **Plan Kararı Verme (Plan Decisions):**
     - Plan Onayı (`Approve Plan`).
     - Revizyon Talebi (`Request Replan`).
  5. **Ayrık ve Korumalı Yayınlama (Publish Action):**
     - Ayrı ve korumalı onay diyaloğu üzerinden `publish` aksiyonu.
  6. **Arka Plan Daemon Bağlantısı:**
     - Ayrı çalışan `virtuoso-daemon` sürecine UDS üzerinden bağlanma, can damarı (heartbeat) ve bağlantı durumu göstergesi.
- **Ölçüm ve Doğrulama Prosedürü (Hedef Yerine Ölçüm Raporu):**
  - Peşin ve afaki bellek/hız barajları konulmayacak; M1a tamamlandığında bir **İlk Ampirik Ölçüm Raporu (Baseline Benchmark Report)** sunulacaktır.
  - *Prosedür:* Ubuntu 22.04/24.04 (standart masaüstü, Wayland/X11, 4 çekirdek CPU, 8-16 GB RAM) ortamında:
    - Boşta RAM (Idle RSS): `psutil.Process().memory_info().rss` ile 1 dakika boşta bekleme sonrası ölçüm.
    - Soğuk Başlangıç Süresi: Süreç başlangıcından ana pencerenin ilk render edilmesine kadar geçen duvar saati süresi (`time.perf_counter()`).
    - Elde edilen veriler M1b ve M2 için somut optimizasyon eşiklerini belirleyecektir.

#### M1b — Görsel ve Terminal İyileştirmeleri (Visual & PTY Enhancements)
- **Hedef:** Kullanıcı deneyimini zenginleştiren grafik ve terminal bileşenlerinin eklenmesi.
- **Kapsam:**
  1. **Plan ve Hedef DAG Görselleştiricisi:** `QGraphicsView` / interaktif düğüm grafiği üzerinden bağımlılıkların ve çalışma akışının şematik gösterimi.
  2. **Canlı PTY Terminal Akışı:** Yerel PTY süreç çıkışlarının iki yönlü anlık akışı ve ANSI renk destekli terminal konsolu.
  3. **Görsel Git Diff Görüntüleyici:** Snapshot değişikliklerinin satır bazlı karşılaştırması (side-by-side / unified diff view).
  4. **Sistem Tepsisi ve Bildirimler:** Arka plan durumunu gösteren tepsi simgesi (system tray) ve Linux D-Bus / `libnotify` bildirimleri.

---

### M2 — Ajan Oturumları ve Gelişmiş Çalışma Alanı Deneyimi (Workspace UX)
- **Hedef:** Codex ve Claude Code CLI oturumlarının tam yaşam döngüsü yönetimi ve güvenli worktree idaresi.
- **Kapsam:**
  - İlk sınıf Codex ve Claude Code oturum adaptörleri; akış (streaming), iptal (cancellation), yeniden bağlanma (reconnect) ve kota tespiti.
  - Antigravity salt-okunur plan eleştirmeni çıktılarının masaüstünde görsel uyarı paneli olarak sunulması.
  - Görev başına Git worktree'lerinin masaüstü dosya ağacında izole gösterimi ve temizliği.
  - Paralel ajan oturumlarının yan yana sekmeler halinde izlenebilmesi.
- **Doğrulama:** Ajan süreci beklenmedik şekilde sonlandığında çalışma alanının güvenli temizlenmesi ve durum makinesinin kilitlenmemesi.

---

### M3 — Yönetişim, Kotalar ve Bütçe Takibi
- **Hedef:** İnsan gözetimi, rol yetkileri ve kaynak harcama limitleri.
- **Kapsam:**
  - Token, istek ve tahmini maliyet kotalarının tanımlanması (Paperclip esintisi).
  - Sağlayıcı çıktılarından token metriklerinin güvenilir şekilde toplanması; güvenilemeyen metriklerde açıkça "Bilinmiyor" durumunun işaretlenmesi.
  - Rol bazlı yetkilendirme ekranı (`virtuoso/core/authorization.py` ile entegre).
  - Bütçe aşıldığında otomatik durdurma ve operatör onayı isteme.
- **Doğrulama:** Kota aşımında ajan sürecinin güvenli şekilde durdurulması ve audit outbox'a kayıt düşülmesi.

---

### M4 — Dayanıklı Çalıştırma, Süreç Kurtarma ve Denetim Makbuzları
- **Hedef:** Masaüstü çökse veya yeniden başlasa bile yürütmenin devam etmesi ve kriptografik doğrulanabilirlik.
- **Kapsam:**
  - Herdr tarzı PTY/oturum dayanıklılığı: Arka plan servisi çalışırken masaüstü penceresi kapanıp açıldığında oturuma yeniden bağlanma (reattach).
  - Codewhale esintisi: Her tamamlanan ajan çalıştırması için kriptografik SHA-256 doğrulama makbuzu üretilmesi.
  - Olay akışının yeniden oynatılabilmesi (event replay / timeline).
  - İşletim sistemi düzeyinde izolasyon ile Git worktree ayrımının netleştirilmesi.
- **Doğrulama:** Masaüstü arayüzü `kill -9` ile sonlandırıldığında arka plandaki ajan görevinin tamamlanması ve arayüz tekrar açıldığında sonucun doğru yüklenmesi.

---

### M5 — Proje Bilgi Bankası, Bağlam Optimizasyonu ve Uzaktan Erişim
- **Hedef:** Bilgi yönetimi ve isteğe bağlı uzaktan erişim.
- **Kapsam:**
  - AnythingLLM tarzı yerel, hafif proje doküman indeksleme ve arama (zorunlu harici bağımlılık olmadan, SQLite tabanlı).
  - OpenHuman esintisi: Ajanlara gönderilen istemlerin bağlam budaması (context pruning) ile token tasarrufu.
  - İsteğe bağlı Telegram botu ve yerel D-Bus bildirimleri üzerinden uzaktan onay mekanizması.
- **Doğrulama:** İndekslenen dokümanların doğruluğu, bellek tüketim testleri ve yetkisiz uzaktan erişimlerin engellenmesi.

---

## 3. M1 Ekran Aksiyonlarının Mevcut Çekirdek API Eşlemesi

Masaüstü arayüzü kesinlikle doğrudan veri tabanına veya JSON durum dosyalarına yazamaz. Tüm operatör etkileşimleri Virtuoso'nun yetkilendirilmiş API uçları ve `CoordinationService` servis metotları üzerinden yürütülür:

### 3.1. Operatör Aksiyonları ve API Eşleme Tablosu

| Operatör Aksiyonu | UI Bileşeni | Gateway HTTP Endpoint | Gateway Fonksiyonu (`virtuoso/gateways/web.py`) | Çekirdek Servis Fonksiyonu (`virtuoso/core/task_service.py`) |
| :--- | :--- | :--- | :--- | :--- |
| **Planı Onayla (Approve Plan)** | Karar Butonu / Modal | `POST /goals/{project}/{goal_id}/plans/{plan_id}/approved` | `decide_plan(project, goal_id, plan_id, decision="approved", ...)` | `CoordinationService.decide_plan(project, goal_id, plan_id, "approved", principal=...)` |
| **Plan Revizyon Talebi (Request Replan)** | Karar Butonu / Modal | `POST /goals/{project}/{goal_id}/versions/{version_id}/replans` | `request_replan(project, goal_id, version_id, reason=...)` | `CoordinationService.request_plan_replan(project, goal_id, version_id, reason, principal=...)` |
| **Planı Reddet (Reject Plan)** | Karar Butonu / Modal | `POST /goals/{project}/{goal_id}/plans/{plan_id}/rejected` | `decide_plan(project, goal_id, plan_id, decision="rejected", ...)` | `CoordinationService.decide_plan(project, goal_id, plan_id, "rejected", principal=...)` |
| **Planı Aktifleştir (Activate Plan)** | Aksiyon Butonu | `POST /goals/{project}/{goal_id}/versions/{version_id}/activate` | `activate_plan(project, goal_id, version_id)` | `CoordinationService.activate_plan(project, goal_id, version_id, principal=...)` |
| **Görevi Kabul Et (Accept Task)** | Karar Butonu | `POST /tasks/{project}/{task_id}/accept` | `accept_review(project, task_id)` -> `_review_operation` | `CoordinationService.review_task(project, task_id, decision="accepted", principal=...)` |
| **Yeniden Çalışma İste (Request Rework)** | Karar Butonu / Form | `POST /tasks/{project}/{task_id}/rework` | `rework_review(project, task_id, reason=...)` -> `_review_operation` | `CoordinationService.review_task(project, task_id, decision="rework_requested", reason=..., principal=...)` |
| **Görevi Reddet (Reject Task)** | Karar Butonu / Form | `POST /tasks/{project}/{task_id}/reject` | `reject_review(project, task_id, reason=...)` -> `_review_operation` | `CoordinationService.review_task(project, task_id, decision="rejected", reason=..., principal=...)` |
| **Entegrasyon Oluştur (Create Integration)** | Süreç Butonu | `POST /goals/{project}/{goal_id}/versions/{version_id}/integrations` | `create_plan_integration(project, goal_id, version_id, target_branch=...)` | `CoordinationService.create_plan_integration(project, goal_id, version_id, target_branch=..., principal=...)` |
| **Entegrasyonu Doğrula (Validate Integration)** | Süreç Butonu | `POST /goals/{project}/{goal_id}/integrations/{integration_id}/validate` | `validate_plan_integration(project, goal_id, integration_id)` | `CoordinationService.validate_plan_integration(project, goal_id, integration_id, principal=...)` |
| **Yayın Teklifi Oluştur (Create Publish Proposal)** | Yayınlama Modalı | `POST /goals/{project}/{goal_id}/integrations/{integration_id}/publishes` | `create_plan_publish(project, goal_id, integration_id)` | `CoordinationService.create_plan_publish_proposal(project, goal_id, integration_id, principal=...)` |
| **Yayın Ön Kontrolü (Preflight Publish)** | Yayınlama Modalı | `POST /goals/{project}/{goal_id}/plan-publishes/{publish_id}/preflight` | `preflight_plan_publish(project, goal_id, publish_id)` | `CoordinationService.preflight_plan_publish(project, goal_id, publish_id, principal=...)` |
| **Planı Yayınla (Execute Publish)** | Korumalı Onay Butonu | `POST /goals/{project}/{goal_id}/plan-publishes/{publish_id}/publish` | `publish_plan(project, goal_id, publish_id)` | `CoordinationService.publish_plan(project, goal_id, publish_id, principal=...)` |

### 3.2. Eksik API Uçları ve Yeni Gereksinimler (API Gap Analysis)

Masaüstü arayüzünün doğrudan durum dosyalarına gitmeksizin tamamen API üzerinden çalışabilmesi için mevcut gateway katmanında aşağıdaki 2 yeni uç gereksinimi tespit edilmiştir:

1. **Canlı Görev Log Akışı Ucu (`GET /tasks/{project}/{task_id}/logs/stream`):**
   - *Mevcut Durum:* Web arayüzü görev loglarını dosya okuma veya periyodik sayfa yenileme ile sunmaktadır.
   - *Gereksinim:* Masaüstü arayüzünün seçili görevin loglarını soket üzerinden canlı, düşük gecikmeli ve chunked/SSE formatında alabilmesi için UDS/FastAPI gateway'e bir log akış ucu eklenmelidir.
2. **Genel Olay Yayın Ucu (`GET /events/stream`):**
   - *Mevcut Durum:* İstemci durum değişikliklerini periyodik polling yaparak takip etmektedir.
   - *Gereksinim:* Plan durum geçişleri, görev tamamlanmaları ve onay bekleyen yeni işler için masaüstü istemcisine anlık bildirim sağlayan hafif SSE/UDS yayın ucu tanımlanmalıdır.

---

## 4. M1a İlk Çalışan Masaüstü Arayüzü Tasarımı

```text
+-------------------------------------------------------------------------------+
| Virtuoso Desktop [M1a] - Daemon: Connected (/run/user/1000/virtuoso.sock)    |
+-----------------------+-------------------------------+-----------------------+
| PROJELER VE HEDEFLER  | GÖREV / PLAN DETAYI           | İNCELEME VE KARAR     |
|                       |                               |                       |
| > warehouse-inventory | Görev: stock_levels_api       | Durum: Review Pending |
|   * Goal: Add Adjust  | Durum: Completed              | Ajan: codex (att 1)   |
|     - Plan v1 (Aktif) | Doğrulama: 16/16 PASSED       | Parmak İzi: MATCH     |
|                       | Worktree: isolated-wt-4a      +-----------------------+
| GÖREV LİSTESİ         |                               | [ Görevi Kabul Et ]   |
| [x] inspect_project   | PLAN AKSİYONLARI              | [ Yeniden Çalışma ]   |
| [x] build_foundation  | [ Planı Onayla ]              |                       |
| [>] stock_levels_api  | [ Revizyon İste ]             +-----------------------+
| [ ] audit_logging     |                               | [ YAYINLA (MODAL) ]   |
+-----------------------+-------------------------------+-----------------------+
| GÖREV LOGLARI (stock_levels_api - Son Çıktılar)                               |
| [14:52:10] Running /usr/local/bin/codex --sandbox workspace-write ...         |
| [14:52:15] Edited warehouse_inventory/api/stock.py                            |
| [14:52:20] Validation: 16/16 tests PASSED in 0.42s                            |
+-------------------------------------------------------------------------------+
```

### M1a Geliştirme Adımları:
1. `virtuoso/ui/desktop/` modül iskeletinin oluşturulması.
2. UDS üzerinden `CoordinationService` / Gateway uçlarına bağlanan `DesktopApiClient` yazımı (`SO_PEERCRED` ve yerel token destekli).
3. `PySide6` ana penceresi: Sol panelde proje/görev listesi (`QTreeView`), orta panelde görev detayları ve plan aksiyon butonları, sağ panelde inceleme butonları.
4. Alt panelde görev loglarının görüntülenmesi (`QPlainTextEdit`).
5. Ayrı, korumalı "Yayınla" modal onay penceresinin bağlanması.
6. İlk bellek ve başlangıç benchmark ölçüm raporunun hazırlanması.
