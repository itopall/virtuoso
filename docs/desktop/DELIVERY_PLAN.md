# Virtuoso Masaüstü Teslimat Planı (M0 – M5)

- **Tarih:** 2026-11-04
- **Durum:** M0 Taslağı
- **Bağlantılı Issue:** https://github.com/itopall/virtuoso/issues/1
- **Temel Dal:** `master` (`08e91ba175dfb39707e1d62c5be92312c8aa02f0`)

Bu belge, Virtuoso'nun gelişmiş bir masaüstü çoklu ajan orkestrasyon ortamına dönüştürülmesini sağlayan küçük, bağımsız ve doğrulanabilir geliştirme aşamalarını tanımlamaktadır.

---

## 1. Genel İlkeler ve Kabul Kriterleri

1. **Çekirdeği Koru:** Python orkestrasyon çekirdeği sıfırdan yazılmayacak; mevcut kanıtlanmış durum geçişleri (`CoordinationService`, `TaskSupervisor`, `GitWorktreeManager`) temel alınacaktır.
2. **Antigravity Sınırı:** Antigravity yalnızca salt-okunur plan eleştirmeni (`critic`) kalacak; ayrı onaylanmış bir mimari olmadan kod değiştirme yetkisi verilmeyecektir.
3. **Ayrık Onay ve Yayınlama:** Görev tamamlama ve doğrulama asla otomatik yayınlama (`publish` / `push`) yapmayacaktır. İnsan onayı ve yayınlama adımları kesin olarak ayrı tutulacaktır.
4. **Bağımsız PR'lar:** Her aşama (M0'dan M5'e) bağımsız bir Git dalı ve PR olarak açılacak; insan incelemesi olmadan `master` dalına birleştirilmeyecektir.
5. **Lisans Hijyeni:** AGPL/GPL veya ELv2 lisanslı hiçbir kod depoya kopyalanmayacaktır.

---

## 2. Aşamalı Yol Haritası (Milestones)

### M0 — Mevcut Durum Denetimi ve Masaüstü Mimari Kararı (Bu Aşama)
- **Hedef:** Mevcut çekirdeğin, testlerin, güvenlik sınırlarının ve referans projelerin analizi; masaüstü çerçeve kararının tespiti.
- **Kapsam:**
  - Mevcut 702 testin taze çalıştırılması ve doğrulanması.
  - PySide6 / Qt 6, Electron ve Tauri v2 karşılaştırması ve ADR yazımı.
  - 8 referans projenin analiz edilip özellik matrisinin oluşturulması.
  - `docs/desktop/ARCHITECTURE_DECISION.md`, `docs/desktop/FEATURE_MATRIX.md`, `docs/desktop/DELIVERY_PLAN.md` belgelerinin sunulması.
- **Doğrulama / Kanıt:** 702/702 test başarıyla geçti (197.0s). Kod değişikliği içermeyen, salt dokümantasyon PR'ı.

---

### M1 — Linux Masaüstü MVP'si (İlk Çalışan Masaüstü Arayüzü)
- **Hedef:** Kullanıcının tarayıcıya ihtiyaç duymadan yerel bir Ubuntu masaüstü penceresi üzerinden projelerini, planlarını ve ajan çalıştırmalarını yönetebilmesi.
- **Bileşenler ve Arayüz:**
  1. **Tek Pencere (Single-Window) Düzeni:**
     - Sol Panel: Proje listesi ve aktif hedefler (`QTreeView`).
     - Orta Üst Panel: Hedef DAG ve plan grafiği görselleştiricisi (`QGraphicsView` / interaktif düğümler).
     - Orta Alt Panel: Seçili görevin canlı logları ve PTY akışı (`QPlainTextEdit`).
     - Sağ Panel: İnceleme kuyruğu (Review queue), doğrulama çıktısı ve Git snapshot diff görüntüleyici.
  2. **Yerel Süpervizör Yönetimi:**
     - Masaüstü uygulaması yerel Python backend sürecini denetler (başlatma, can damarı/health-check kontrolü, güvenli kapatma).
     - İletişim yerel Unix Domain Socket (`/run/user/$UID/virtuoso.sock`) veya güvenli localhost üzerinden yürütülür.
  3. **İnsan Onay Aksiyonları:**
     - Plan Onayı / Yeniden Planlama (Approve / Replan).
     - Görev Kabulü / Yeniden Çalışma İsteği (Accept / Rework).
     - Açıkça ayrılmış Yayınlama butonu (Publish).
- **Kabul Kriterleri (M1 MVP):**
  - Ubuntu üzerinde harici hiçbir bulut veya web servisi gerektirmeden `virtuoso-desktop` komutuyla açılması.
  - Boşta bellek tüketiminin 120 MB altında kalması.
  - Basit bir hedef ve planın masaüstü penceresinden başlatılıp, ajan çalıştırma loglarının canlı akması, snapshot diff'inin incelenip onaylanabilmesi.
  - Çekirdek birim testlerinin (%100) yeşil kalması.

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
  - AnythingLLM tarzı yerel, hafif proje doküman indeksleme ve arama (zorunlu harici bağımlılık olmadan).
  - OpenHuman esintisi: Ajanlara gönderilen istemlerin bağlam budaması (context pruning) ile token tasarrufu.
  - İsteğe bağlı Telegram botu ve yerel D-Bus bildirimleri üzerinden uzaktan onay mekanizması.
- **Doğrulama:** İndekslenen dokümanların doğruluğu, bellek tüketim testleri ve yetkisiz uzaktan erişimlerin engellenmesi.

---

## 3. İlk Çalışan Masaüstü MVP'si (M1) Detaylı Tanımı

```text
+-------------------------------------------------------------------------------+
| Virtuoso Desktop - [Project: warehouse-inventory]                 [ v0.2-m1 ] |
+-----------------------+-------------------------------+-----------------------+
| PROJECTS / GOALS      | PLAN GRAPH (DAG)              | REVIEW / DIFF         |
|                       |                               |                       |
| > warehouse-inventory | [inspect_project] (Accepted)  | Task: stock_levels    |
|   * Goal: Add Adjust  |        |                      | Status: Completed     |
|     - Plan v1 (Active)|        v                      | Agent: codex (att 1)  |
|                       | [build_foundation] (Accepted) | Snapshot: a74ca75...  |
| ACTIVE RUNS           |        |                      | Fingerprint: MATCH    |
|                       |        v                      +-----------------------+
| [*] stock_levels_api  | [stock_levels_api] (Running)  | Changes: +45, -2 lines|
|     (Codex - 2m 14s)  |                               |                       |
|                       |                               | [ Accept Task ]       |
| PENDING REVIEWS       |                               | [ Request Rework ]    |
| [1] stock_levels_api  |                               +-----------------------+
|                       |                               | [ PUBLISH TO MASTER ] |
+-----------------------+-------------------------------+-----------------------+
| LIVE AGENT LOGS (stock_levels_api)                                            |
| [14:52:10] Running /usr/local/bin/codex --sandbox workspace-write ...         |
| [14:52:15] Edited warehouse_inventory/api/stock.py                            |
| [14:52:20] Validation: 16/16 tests PASSED in 0.42s                            |
+-------------------------------------------------------------------------------+
```

### M1 Geliştirme Adımları:
1. `virtuoso/ui/desktop/` modülünün oluşturulması.
2. `PySide6` temel penceresi ve yerel backend denetleyicisinin (`DesktopBackendController`) yazılması.
3. Proje ve görev ağacının `QTreeView` ile bağlanması.
4. Anlık log akışının yerel soket üzerinden `QPlainTextEdit`'e bağlanması.
5. Görev onay/ret butonlarının `CoordinationService` uçlarına bağlanması.
6. Ayrı bir "Publish" modal diyaloğunun eklenmesi.
