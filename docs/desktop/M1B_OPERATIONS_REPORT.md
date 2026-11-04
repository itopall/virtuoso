# Virtuoso Desktop [M1b] Görsel Operasyon, Canlı Ajan Oturumları ve Log Takip Raporu

Bu belge, **Virtuoso Desktop M1b** (#5) görsel operasyon katmanının mimari tasarımını, gerçek grafik arayüz kanıtlarını, ampirik performans ölçümlerini ve kapsam dışı bırakılan unsurları ayrıntılandırır.

---

## 1. Mimari Genel Bakış ve Kapsam

Virtuoso Desktop M1b, M1a dikey dilimi üzerine aşağıdaki operasyonel bileşenleri ekler:

```
+--------------------------------------------------------------------------------------------------+
| Virtuoso Desktop [M1b] Primary Window                                                           |
+--------------------------+------------------------------------+----------------------------------+
| Sol Panel: Ağaç Görünümü | Orta Panel: Görsel DAG             | Sağ Panel: Ajan & Karar          |
|                          | (PySide6 / Qt Graphics View)       |                                  |
| • Projeler & Görevler    | • Deterministik Katmanlı Yerleşim  | • Canlı Ajan & Attempt Detayı    |
| • Durum Rozetleri        | • Node & Directed Edge Çizimi      | • Oturum Modu (Salt Okunur)     |
|   ([✓], [!], [>], [-])   | • Durum Renkleri (Succeeded/...)   | • Run ID, Worktree, Zamanlar     |
|                          | • Tıklama ile Senkronizasyon       | • Plan & Review Aksiyonları      |
|                          | • Cycle / Missing Node Güvenliği   |   (Accept / Rework / Reject)     |
+--------------------------+------------------------------------+----------------------------------+
| Alt Panel: Salt Okunur Log İzleyicisi (Gerçek PTY Kapsam Dışıdır)                                |
| • Tail Seçici (100 - 5000 satır) • Akış Filtresi (Tümü / STDOUT / STDERR)                        |
| • Canlı Arama / Filtreleme       • Otomatik Kaydırma (Auto-scroll) • Secret Redaction             |
+--------------------------------------------------------------------------------------------------+
```

### 1.1. DAG Paneli (`virtuoso/ui/desktop/dag_view.py`)
- **Qt Graphics View Mimarisi:** `QGraphicsScene` ve `QGraphicsView` tabanlı, anti-aliasing ve metin düzeltmesi etkinleştirilmiş interaktif tuval.
- **Deterministik Yerleşim (Topological Rank / Layering):** Düğümler arasındaki yönlü bağımlılıklara göre Kahn algoritması kullanılarak deterministik katmanlar (rank layers) hesaplanır. Her katmandaki düğümler öncelik ve düğüm anahtarına göre deterministik sıralanır; rastgele sıçrama veya titreşim engellenir.
- **Döngü (Cycle) ve Eksik Düğüm (Missing Node) Güvenliği:**
  - Eğer planda döngüsel bağımlılık varsa (`has_cycle=True`), Kahn algoritması döngüyü tespit eder; uygulama çökmeden kullanıcıya sarı uyarı şeridi gösterilir (`⚠️ Planda döngüsel bağımlılık tespit edildi!`).
  - Eğer bir kenar var olmayan bir düğümü gösteriyorsa, eksik düğüm hayalet düğüm (`[Eksik Düğüm]`) olarak kesikli çizgiyle güvenle çizilir ve kullanıcı uyarılır.
  - Boş planda (`empty=True`), kullanıcıya temiz bir bilgilendirme mesajı verilir.
- **Çift Yönlü Senkronizasyon:** DAG düğümüne tıklandığında, sol paneldeki görev ağacında ilgili görev seçilir, sağ paneldeki detaylar ve alt paneldeki loglar anında o göreve odaklanır. Tersine ağaçta seçim değiştiğinde DAG'daki düğüm kalın mavi çerçeve ile vurgulanır (`select_node`).
- **UI Thread Güvenliği:** DAG verisi arka planda `AsyncWorker` (`QThreadPool`) ile çekilir; UI asla bloklanmaz.

### 1.2. Canlı Ajan ve Attempt Görünümü
- Canonical backend kayıtlarından (`TaskDetails`, `TaskState`, `RunState`, `attempts`):
  - **Ajan Adı:** Görevi yürüten veya atanmış ajan (örn. `codex`, `claude`, `specialist-agent`).
  - **Attempt Sayısı:** Güncel deneme indeksi.
  - **Aktif Run ID:** Orkestrasyon koşum kimliği.
  - **Zamanlar:** Başlangıç (`started_at`) ve Bitiş (`completed_at`) zaman damgaları.
  - **Çalışma Alanı (Workspace):** İzole edilmiş git worktree yolu.
  - **Hata Özeti:** Varsa hata mesajı belirgin biçimde vurgulanır.
- **Kapsam Dışı Beyanı (PTY):** Gerçek PTY (pseudo-terminal) desteği ve terminal emülasyonu ilk aşamada **kapsam dışıdır**. Arayüzde *"● Salt Okunur İzleme (Gerçek PTY kapsam dışıdır)"* etiketi ile operatöre açıkça sunulur. Yeni terminal açma veya komut yürütme yetkisi kesinlikle verilmemiştir.

### 1.3. Salt Okunur Log İzleme
- **Sınırlandırılmış Tail (Bounded Tail):** Backend'deki `max_log_tail = 5000` kuralı korunarak arayüzden 100, 500, 1000, 2000 veya 5000 satır seçilebilir.
- **Stdout / Stderr Ayrımı:** Çoklu attempt ve akış seçimi (Tümü / Yalnızca STDOUT / Yalnızca STDERR) desteklenir.
- **Arama / Filtreleme:** Arama kutusuna yazılan terime göre log satırları anlık filtrelenir.
- **Otomatik Kaydırma (Auto-scroll):** Yeni loglar geldikçe görünüm otomatik olarak en alta kaydırılır; operatör dilerse kutucuğu kaldırarak yukarıda inceleme yapabilir.
- **Kopma ve Yeniden Bağlanmada Tampon Korunumu:** Daemon bağlantısı koptuğunda mevcut log tamponu silinmez; kırmızı bağlantı durumu gösterilir. Yeniden bağlanıldığında log akışı pürüzsüzce devam eder.
- **Hassas Veri Maskeleme (Secret Redaction):** `ConservativeContextRedactor` hem backend log uçlarında hem attempt yapılarında tam olarak korunur.

### 1.4. Eşzamanlılık ve Yarış Durumu Koruması (Race Condition Guard)
- Proje veya görev değiştiğinde eski asenkron yanıtların yanlış panele yazılmasını engellemek için istek üretim belirteci (`self._task_request_id` ve `self._refresh_generation`) uygulanmıştır. Eski nesile ait bir yanıt döndüğünde derhal yok sayılır.
- Periyodik polling sırasında önceki istek tamamlanmamışsa yeni istek açılmasını önleyen bayrak (`_fetch_in_progress`) worker birikmesini engeller.

---

## 2. Ampirik Performans ve Ölçümler

Benchmark ölçümleri **Fixture UI Smoke** ve **Gerçek Backend E2E** olarak iki ayrı kategoride raporlanmıştır:

### A. Fixture UI Smoke Ölçümü (`scripts/benchmark_desktop.py`)
- **Sınıflandırma:** Offscreen UI smoke with fixture data (PySide6 widget ağacı ve DAG ilk çizimi).
- **İlk Çizim Süresi (First Paint Time):** **124.73 ms** (M1a: 35.34 ms + M1b DAG Scene render).
- **Başlangıç Bellek Ayak İzi (Initial RSS):** **75.86 MB**.
- **Boşta Bellek Ayak İzi (Idle RSS):** **79.85 MB**.
- **Ekran Doğrulama Kanıtı:** `docs/desktop/screenshots/virtuoso_desktop_m1b.png` (123,714 bayt).

### B. Gerçek Ubuntu Backend E2E Ölçümü (`scripts/test_live_desktop_ubuntu.py`)
- **Sınıflandırma:** Native Ubuntu X11 / Wayland üzerinde gerçek bağımsız daemon gateway, soket sahipliği, HTTP IPC ve canlı veri senkronizasyonu.
- **API Roundtrip & Render:** Tam canlı döngü < 150 ms.
- **Kriptografik Tohum Veri Bütünlüğü:** SHA-256 doğrulandı (%100 korundu).
- **Ekran Doğrulama Kanıtı:** `docs/desktop/screenshots/virtuoso_desktop_m1b_real_dag.png` (139,105 bayt).

---

## 3. Doğrulama ve Test Özeti

- **Yeni M1b Masaüstü & Gateway Testleri:** 17 test (`tests/test_desktop_m1b.py`)
  - DAG node ve edge çizimi, seçim durumu testi.
  - Boş plan, döngü (cycle) ve eksik node tolerans testleri.
  - DAG node tıklama senkronizasyonu testi.
  - Yarış durumu (stale async response) düşürme testi.
  - Canlı ajan oturumu ve hata özeti gösterim testi.
  - Log akışı stdout/stderr filtreleme ve auto-scroll testi.
  - Bağlantı kopması ve yeniden bağlanmada tampon koruma testi.
  - `/projects/{project}/dag` endpoint yetkilendirme (403 Forbidden) ve veri testi.
  - Attempt ve log secret redaction koruma testi.
  - 120+ düğümlü büyük DAG ve 5000+ satırlık log performans testi.
  - **Review Durum Güvenliği & Negatif Durum Testleri:** Yalnızca `REVIEW_PENDING` durumundaki görevler için Accept/Rework/Reject aksiyonları etkinleştirilir; `succeeded`, `completed`, `failed`, `running`, `queued`, `blocked` durumlarında butonlar kesinlikle devre dışıdır.
  - **Sınırlandırılmış (Bounded) Multi-Attempt Log Güvenliği:** Çoklu ve büyük attempt çıktılarında (örn. 5 attempt, binlerce satır) yalnızca seçili tail penceresindeki stdout/stderr satırları döndürülür; attempt metadata ve hata mesajları sınırlandırılır, yanıt boyutu ve RAM tüketimi kompakt tutulur (< 25 KB).
  - **DAG Hata Görünürlüğü (Authorization & API Visibility):** `get_project_dag` hatası (özellikle 403 yetki hatası veya bağlantı kopması) sessizce boş plan olarak yutulmaz; hem durum çubuğunda hem kırmızı uyarı şeridinde hem de çizim tuvalinde belirgin hata olarak gösterilir.
- **Masaüstü Test Paketi Toplamı:** **48 / 48 PASSED**.
- **Tam Depo Test Suite:** **750 / 750 PASSED** (bağımsız `python3 -m unittest discover -s tests -p "test_*.py"` ile 180.2s sürede doğrulanmıştır). Sıfır regresyon.
  - *Not (Test Keşif Metodu Karşılaştırması):* Python standart `unittest discover` mekanizması `tests/test_acceptance_e2e.py` içindeki standart `load_tests` protokolünü (PEP 3110) işleterek üst sınıftan kalıtılan 82 mükerrer unit test fonksiyonunu atlar ve tek E2E kabul senaryosunu (750 test) yürütür. `pytest` ise `load_tests` protokolünü doğrudan yorumlamadığından kalıtılan sınıfları da toplayarak 832 test listeler. İki keşif arasında kayıp veya atlanan test bulunmamaktadır.
