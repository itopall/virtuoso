# Virtuoso Desktop [M2] Operatör Görünümleri, Ajan Oturumları, Worktree ve PR İnceleme Doğrulama Raporu

**Tarih:** 4 Kasım 2026  
**Kapsam:** GitHub Issue #7 — *M2: Virtuoso Desktop ajan oturumları, worktree ve PR inceleme paneli*  
**Branch:** `feat/desktop-m2-operator-views`  
**Platform:** Ubuntu 24.04 LTS (x86_64, Linux 6.8.0-101-generic) / PySide6 (Qt 6.8)  
**Durum:** Tamamlandı, Doğrulandı, PR Hazır (Merge Yapılmadı)

---

## 1. Yönetici Özeti ve Hedef

Bu çalışma, Virtuoso Desktop M1b görsel DAG ve operasyon temeli üzerine inşa edilerek operatörün tek ekranda tüm orkestrasyon boyutlarını gözlemleyebilmesini sağlayan dikey M2 dilimini hayata geçirmiştir:

1. **Ajan Oturumları Görünümü (Agent Sessions Panel):** Canonical task, attempt ve run kayıtlarından Codex, Claude, Antigravity vb. ajanların durumunu (`AKTİF`, `BAŞARILI`, `HATA`, `SONLANDI`), başlangıç/bitiş sürelerini, attempt numarasını, Run ID'yi, bağlı workspace'i ve ConservativeContextRedactor ile sansürlenmiş son log/hata özetini listeler.
2. **İzole Git Worktree Yönetimi (Worktree Management View):** Canonical workspace kayıtlarından repository, branch, base commit, generation, clean/dirty durumu ve disk yolunu salt okunur gösterir. İstemcide asla kabuk (shell) komutu çalıştırılmaz; mevcut worktree'ler otomatik silinmez veya değiştirilmez.
3. **GitHub PR ve Kanonik İnceleme Paneli (PR & Reviews Panel):** GitHub CLI entegrasyonu ve canonical review/validation kayıtlarını tek merkezde sunar. PR başlığı, head/base branch, durum, CI checks ve canonical inceleme gerekçeleri (reason) görüntülenir. Ağ erişimi veya `gh` yetkilendirmesi olmadığında dürüstçe `Bağlanılamadı / Çevrimdışı` durumu gösterilir; asla sahte veri üretilmez. Otomatik merge/publish/deploy düğmesi kesinlikle yer almaz.
4. **Evrensel Çift Yönlü Navigasyon (Universal Jump Navigation):** Ağaç ↔ Görsel DAG ↔ Ajan Oturumları ↔ Worktree ↔ PR İnceleme ↔ Detay ↔ Loglar arasında kesintisiz odak senkronizasyonu; her görünümdeki `➔ Göreve Git` butonu veya çift tıklama ile ilgili göreve anında atlama.
5. **Eşzamanlılık ve Güvenlik Sınırları:** Polling backpressure (`_fetch_in_progress` ile mükerrer isteklerin engellenmesi), eski async yanıtların düşürülmesi (generation guard ile stale response drop), token sansürleme ve bağlantı kesilmesinde veri tamponunun korunması.

---

## 2. Mimari ve Bileşen Yapısı

```
┌─────────────────────────────────────────────────────────────────────────────────────────────────┐
│ Virtuoso Desktop [M2] - Unified Operator Screen                                                │
├─────────────────────────────────────────────────────────────────────────────────────────────────┤
│ [● Connected (http://127.0.0.1:8000)]   Proje: [ Tüm Projeler ▼ ]         [ Yenile (Refresh) ]  │
├───────────────────┬───────────────────────────────────────────────┬─────────────────────────────┤
│ PROJELER &        │ SEKMELİ MERKEZ PANEL                          │ GÖREV & OPERASYON DETAYI    │
│ GÖREVLER (Tree)   │ ┌───────────────────────────────────────────┐ │ Durum: REVIEW_PENDING       │
│                   │ │ 📊 Görsel DAG (M1b Katmanlı Graph)        │ │ Canlı Ajan: codex (Att: 1)  │
│ 📁 project-alpha  │ ├───────────────────────────────────────────┤ │ Run ID: run_abc123         │
│   [>] task_1      │ │ 🤖 Ajan Oturumları (SessionsPanel)        │ │ Worktree: /worktrees/wt_1  │
│   [!] task_2      │ │   ● AKTİF | codex | task_1 | Run_01 | ... │ ├─────────────────────────────┤
│   [✓] task_3      │ ├───────────────────────────────────────────┤ │ GEÇİŞ KISAYOLLARI:        │
│                   │ │ 📁 Worktree Yönetimi (WorktreePanel)      │ │ [📊 DAG] [🤖 Oturum]      │
│                   │ │   ws_1 | task_1 | ✓ Clean | feat/1 | ...  │ │ [📁 Worktree] [🔀 PR]     │
│                   │ ├───────────────────────────────────────────┤ ├─────────────────────────────┤
│                   │ │ 🔀 PR & İnceleme (PRReviewPanel)          │ │ İNCELEME VE PLAN:         │
│                   │ │   PR #42 (Open) | ✓ Kabul (Operator)      │ │ [✓ Kabul Et] [↺ Rework]   │
│                   │ └───────────────────────────────────────────┘ │ [✕ Reddet] [🚀 Yayınla...]  │
├───────────────────┴───────────────────────────────────────────────┴─────────────────────────────┤
│ GÖREV VE AJAN LOGLARI (ConservativeContextRedactor, Tail Seçici, STDOUT/STDERR Filtreleme)     │
└─────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### Eklenen ve Güncellenen Modüller

1. **`virtuoso/core/task_service.py`:**
   - `list_agent_sessions(project_name=None, principal=None, task_id=None, limit=100, offset=0)`: Görev, run ve attempt kayıtlarını tek bir kanonik oturum listesinde birleştirir, `TASK_READ` yetkisi denetler, log önizlemelerini ve hata mesajlarını `ConservativeContextRedactor` ile sansürler, bounded pagination uygular.
   - `list_workspaces(project_name=None, task_id=None)`: İsteğe bağlı `task_id` filtresi ile izole çalışma alanlarını tarar, `WORKSPACE_READ` yetkisine göre filtreler.
   - `get_project_pr_and_reviews(project_name, principal=None, task_id=None)`: Kanonik review kayıtlarını ve remote delivery PR durumunu toplar, `GhCliPullRequestProvider` sözleşmesini kontrol ederek dürüst provider durumu döndürür.
2. **`virtuoso/gateways/web.py`:**
   - `GET /sessions`: Proje ve görev bazlı ajan oturumlarını döndüren yetkilendirilmiş uç.
   - `GET /workspaces`: `task_id` parametresi desteklenerek genişletildi.
   - `GET /projects/{project}/pull-requests`: PR ve inceleme kayıtlarını sunan yetkilendirilmiş uç.
3. **`virtuoso/ui/desktop/api_client.py`:**
   - `list_sessions()`, `list_workspaces()`, `get_project_prs_and_reviews()` istemci metotları eklendi.
4. **`virtuoso/ui/desktop/sessions_view.py` (`SessionsPanel`):**
   - Ajan ve durum filtreleri, sayfalama (pagination), göreve atlama sinyali (`task_selected`), çevrimdışı kopma uyarısı.
5. **`virtuoso/ui/desktop/worktree_view.py` (`WorktreePanel`):**
   - Clean / Dirty filtreleme, generation/attempt bilgisi, salt okunur path gösterimi, göreve atlama sinyali.
6. **`virtuoso/ui/desktop/pr_review_view.py` (`PRReviewPanel`):**
   - GitHub bağlantı durumu şeridi (aktif veya bağlanılamadı), PR tablosu, kanonik inceleme geçmişi ve gerekçe kutusu. UI'dan asla otomatik merge yapılamaz.
7. **`virtuoso/ui/desktop/main_window.py`:**
   - `QTabWidget` ile 4 operatör sekmesi entegre edildi.
   - Sağ panelde hızlı geçiş kısayolları (`_jump_to_current_session`, `_jump_to_current_worktree`, `_jump_to_current_pr`).
   - Evrensel seçim senkronizasyonu (`_on_jump_to_task`).
   - Polling backpressure (`_fetch_in_progress`).

---

## 3. Test Keşif Metodu Analizi ve Karşılaştırma

Issue #7 kabul kriteri gereği iki keşif aracı arasındaki fark tespit edilmiş ve belgelenmiştir:

| Keşif Aracı | Toplanan Test Fonksiyonu | Açıklama |
|---|:---:|---|
| `pytest -p no:anyio --collect-only -q tests` | **855** | `pytest`, `tests/test_acceptance_e2e.py` içindeki standart `load_tests` protokolünü doğrudan yorumlamaz. Üst sınıftan (`TestCase`) kalıtılan 82 mükerrer unit test fonksiyonunu da bağımsız test olarak toplar. |
| `python3 -m unittest discover -s tests -p 'test_*.py'` | **773** | Standart Python `unittest` kütüphanesi PEP 3110 `load_tests` protokolünü işletir; mükerrer kalıtım testlerini atlayarak tam ve doğru E2E test suite'ini yürütür. |

İki araç arasında hiçbir fonksiyonel test kaybı veya eksik dosya bulunmamaktadır; aradaki 82 testlik fark yalnızca `test_acceptance_e2e.py` dosyasındaki kalıtım protokolünden kaynaklanmaktadır.

---

## 4. Doğrulama ve Test Sonuçları

### A. Masaüstü Unit & Entegrasyon Testleri (`tests/test_desktop_m*.py`)
- **Toplam Test:** 45 / 45 PASSED (3.1s)
  - `TestDesktopM1b`: 17 / 17 PASSED (DAG rendering, cycles, missing nodes, redaction, auto-scroll, disconnect/reconnect)
  - `TestDesktopSessionsPanel`: 7 / 7 PASSED (oturum listeleme, ajan/durum filtreleme, server-side pagination, >100 kayıt navigasyonu, jump navigation, offline buffer)
  - `TestDesktopWorktreePanel`: 4 / 4 PASSED (clean/dirty, read-only safety, jump navigation)
  - `TestDesktopPRReviewPanel`: 4 / 4 PASSED (PR/review gösterimi, dürüst unavailable state, no auto-merge, jump navigation)
  - `TestDesktopMainWindowM2Integration`: 9 / 9 PASSED (4 sekme, quick jump, universal sync, backpressure, stale response drop, server-side pagination limit/offset aktarımı, worktree 403 hata görünürlüğü & cache koruma, sessions 403 hata görünürlüğü & cache koruma, proje/sayfa hızlı geçişinde stale koruma)
  - `TestBackendM2Endpoints`: 4 / 4 PASSED (backend authorization, redaction, task filtering, web gateway)

### B. Canlı Ubuntu GUI & Web Gateway E2E Doğrulaması (`scripts/test_live_desktop_ubuntu.py`)
Gerçek arka plan Web Gateway servisi (PID doğrulaması ile port sahipliği kontrolü) ve gerçek PySide6 arayüzü üzerinde otomatik uçtan uca test icra edilmiştir:
- **Port ve Servis Güvenliği:** Dinamik port tahsisi, PID eşleşme doğrulaması.
- **Fixture ve Gerçek Kanonik Kayıt Ayrımı:**
  - *İzole Test Fixture'ları:* `scripts/test_live_desktop_ubuntu.py` tarafından geçici izole çalışma alanında oluşturulan `_desktop_e2e_smoke` projesi, `smoke_prereq_task`, `smoke_review_flow` görevleri, `run_smoke_001` oturumu, `ws_smoke_001` worktree kaydı ve `review_smoke_001` review kaydıdır.
  - *Gerçek Kanonik Projeler:* Disk üzerindeki mevcut `calculator`, `esp32-ile-rfid-takip` ve `hikaye-anlatici-bir-mobil` projeleri ve bunlara ait görev/worktree verileridir. Test süresince SHA-256 kriptografik özet kontrolüyle %100 salt-okunur kalmış, hiçbir şekilde mutasyona uğramamıştır.
- **Canlı Oturum ve Worktree E2E Kanıtı:** `smoke_review_flow` görevi üzerinden `run_smoke_001` ve `ws_smoke_001` izole Git worktree ilişkisi başarıyla doğrulanmıştır.
- **Kanonik Review Kanıtı:** `review_smoke_001` inceleme kaydı ve doğrulama kanıtı arayüzde görüntülenmiştir.
- **Dürüst GitHub PR Durumu:** GitHub sağlayıcısının çevrimdışı olduğu açıkça belirtilmiş, sahte PR durumu üretilmemiştir.
- **Güvenlik Bariyeri:** İnceleme panelinde `merge`, `publish` veya `deploy` aksiyonu bulunmadığı doğrulanmıştır.
- **Bağlantı Kopması ve Yeniden Bağlanma:** Backend `terminate` edildiğinde `○ Disconnected` durumuna geçilmiş, mevcut oturum/worktree verileri tamponda korunmuştur. Servis yeniden başlatıldığında `● Connected` durumuna dönülmüş ve veriler tazelenmiştir.
- **Veri Güvenliği:** Gerçek kullanıcı projeleri SHA-256 kriptografik özetleri ile %100 korunmuş ve dokunulmamıştır.

### C. Tam Test Koşumu (Full Suite PASS Kanıtı)
- `python3 -m unittest discover -s tests -p 'test_*.py'`: **778 testin tamamı BAŞARILI (161.674s)**
- `python3 -m pytest -p no:anyio --collect-only -q tests`: **860 test toplandı (1.07s)**
- `python3 -m unittest discover -s tests -p 'test_production_readiness.py'`: **11 / 11 BAŞARILI**

### C. Ekran Görüntüleri Kanıtı

Yakalanan ekran görüntüleri `docs/desktop/screenshots/` dizininde arşivlenmiştir:
- `virtuoso_desktop_real_connected.png` (İlk bağlantı ve genel arayüz)
- `virtuoso_desktop_task_logs_redacted.png` (Hassas anahtar sansürleme ve filtreleme)
- `virtuoso_desktop_m1b_real_dag.png` (Görsel DAG grafiği ve durum geçişleri)
- `virtuoso_desktop_m2_sessions.png` (Ajan oturumları paneli ve aktif/sonlanmış ayrımı)
- `virtuoso_desktop_m2_worktrees.png` (İzole Git worktree yönetim görünümü)
- `virtuoso_desktop_m2_pr_review.png` (GitHub PR ve kanonik inceleme kanıtları)
- `virtuoso_desktop_disconnected.png` (Daemon bağlantı kopması koruması)
- `virtuoso_desktop_reconnected.png` (Yeniden bağlanma senkronizasyonu)

---

## 5. Güvenlik ve Kabul Kriterleri Uyumu

| Kriter | Durum | Kanıt |
|---|:---:|---|
| Task → Run/Attempt → Workspace ilişkisi | **SAĞLANDI** | `scripts/test_live_desktop_ubuntu.py` Step 4c ve `test_desktop_m2.py` |
| Dürüst PR durumu (sahte veri sunulmaz) | **SAĞLANDI** | Provider çevrimdışı iken `Bağlanılamadı` gösterilir; sahte PR üretilmez. |
| Otomatik merge / publish / deploy tetiklenmez | **SAĞLANDI** | PR panelinde merge/deploy kodu veya butonu yoktur; testlerle doğrulanmıştır. |
| Secret Redaction (Hassas Token Sansürleme) | **SAĞLANDI** | `ConservativeContextRedactor` tüm log, hata ve PR/review özetlerinde devrededir. |
| Bounded Pagination / Lazy Loading | **SAĞLANDI** | Oturum ve worktree tablolarında sayfalama kontrolleri ile bellek kullanımı sabittir. |
| Polling Backpressure | **SAĞLANDI** | Devam eden fetch varken yeni istek kuyruğa alınmaz (`_fetch_in_progress`). |
| Eski Async Yanıtların Düşürülmesi (Stale Drop) | **SAĞLANDI** | `_refresh_generation` ve `_task_request_id` ile eski yanıtlar yutulur. |
| Kullanıcı verileri ve çalışan ajanlar korunur | **SAĞLANDI** | SHA-256 doğrulama ile %100 sıfır mutasyon; shell execution yoktur. |
| Merge yapılmaz | **SAĞLANDI** | Yalnızca `feat/desktop-m2-operator-views` üzerinde PR açılacaktır. |
