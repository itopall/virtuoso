# Virtuoso Desktop [M1a / M1b] Çalıştırma ve Kurulum Kılavuzu

Bu belge, Ubuntu / Linux ortamında `virtuoso-desktop` uygulamasının temiz kurulumunu, görsel operasyon katmanını (DAG), arka plan daemon/gateway bağlantısını ve test adımlarını açıklar.

---

## 1. Sistem Gereksinimleri

- **İşletim Sistemi:** Ubuntu 22.04 LTS veya 24.04 LTS (x86_64, Wayland veya X11)
- **Python Sürümü:** Python 3.10 veya üzeri
- **Grafik / Ekran:** Fiziksel monitör veya headless/offscreen (`QT_QPA_PLATFORM=offscreen`)

> [!NOTE]
> Ubuntu üzerinde yerel X11 pencere yöneticisi kullanılıyorsa `libxcb-cursor0` sistem paketinin kurulu olması gerekebilir:
> `sudo apt-get install -y libxcb-cursor0`

---

## 2. Kurulum Adımları

Temiz bir ortamda:

```bash
# 1. Depoyu klonlayın ve kök dizinine geçin
cd virtuoso

# 2. Virtuoso arka plan bağımlılıklarını kurun
pip install -r requirements.txt

# 3. Virtuoso Desktop PySide6 bağımlılıklarını kurun
pip install -r requirements-desktop.txt
```

---

## 3. Çalıştırma

### Adım 1: Arka Plan Virtuoso Servisini Başlatın

Masaüstü uygulaması yalnızca bir istemcidir. Gerçek orkestrasyon, veriler ve ajan oturumları arka plandaki Virtuoso daemon/gateway servisi tarafından yönetilir:

```bash
./start_system.sh
# veya yalnızca web gateway için:
python3 server.py
```

Web gateway varsayılan olarak `http://127.0.0.1:8000` adresinde çalışacaktır.

### Adım 2: Virtuoso Desktop'ı Başlatın

Yeni bir terminal sekmesinde:

```bash
# Standart HTTP bağlantısı:
./bin/virtuoso-desktop

# veya belirli bir sunucu adresi ve proje ile:
./bin/virtuoso-desktop --server http://127.0.0.1:8000 --project warehouse-inventory

# Unix Domain Socket (UDS) üzerinden yerel IPC ile:
./bin/virtuoso-desktop --socket /run/user/1000/virtuoso.sock
```

> [!TIP]
> Eğer masaüstü ortamı olmayan bir CI veya sunucu ortamında smoke test yapıyorsanız:
> ```bash
> QT_QPA_PLATFORM=offscreen ./bin/virtuoso-desktop --help
> ```

---

## 4. Kullanım ve Temel Akışlar

1. **Projeler ve Görev Listesi (Sol Panel):**
   - Sol taraftaki ağaç görünümünde projeler ve projeye ait görevler listelenir.
   - Durum ikonları:
     - `[✓]` Tamamlanmış (Completed / Accepted)
     - `[!]` İnceleme Bekleyen (Review Pending / Succeeded)
     - `[>]` Çalışmakta olan (Running)
     - `[-]` Sırada / Engellenmiş (Queued / Blocked)
2. **Görsel Bağımlılık Grafiği - DAG (Orta Panel):**
   - PySide6 / Qt Graphics View üzerinde görev bağımlılıkları yönlü eğriler ve düğümlerle deterministik katmanlarda çizilir.
   - Durum rozetleri ve renkleri (Queued, Running, Review Pending, Succeeded, Failed, Cancelled).
   - **Tıklama ile Senkronizasyon:** Herhangi bir DAG düğümüne tıklandığında görev ağacı, görev detayı ve log paneli anında o göreve odaklanır.
   - **Tolerans:** Planda döngü (cycle) veya eksik bağımlılık düğümü (missing node) tespit edildiğinde çökmeden sarı uyarı şeridi gösterilir.
3. **Görev Detayı, Canlı Ajan Oturumu ve Plan Aksiyonları (Sağ Panel):**
   - Görev seçildiğinde durum, canlı ajan (`codex`, `claude`, vb.), attempt, aktif Run ID, başlangıç/bitiş zamanları, çalışma alanı (worktree) ve hata özeti gösterilir.
   - Eğer görev bir planla ilişkiliyse "Planı Onayla" veya "Revizyon İste" butonları kullanılabilir.
   - **İnceleme ve Karar Verme:**
     - Görev `REVIEW_PENDING` / `SUCCEEDED` durumundayken `Accept Task`, `Request Rework` (zorunlu gerekçe formu) ve `Reject Task` aksiyonları aktiftir.
     - **Publish Modal (Korumalı Yayınlama):** Ayrı ve korumalı modal pencere açar. Preflight kontrolü yapılmadan ve operatör onay kutusu işaretlenmeden yayınlama yapılamaz.
4. **Görev ve Ajan Logları (Alt Panel):**
   - Seçili görevin attempt logları formatlanmış ve `ConservativeContextRedactor` ile hassas verilerden arındırılmış (redacted) olarak gösterilir.
   - **Tail Seçici:** 100, 500, 1000, 2000 veya 5000 satır sınırı seçilebilir.
   - **Akış Filtresi:** Tümü / Yalnızca STDOUT / Yalnızca STDERR ayrımı yapılabilir.
   - **Canlı Filtreleme & Auto-scroll:** Metin arama kutusu ve otomatik aşağı kaydırma seçeneği mevcuttur.
   - **Bağlantı Dayanıklılığı:** Daemon bağlantısı kesildiğinde log tamponu korunur; yeniden bağlanıldığında log akışı sürer.

> [!IMPORTANT]
> **Kapsam Dışı Beyanı (PTY):**
> Gerçek PTY (pseudo-terminal) ve terminal komut çalıştırma yetkisi ilk aşamada **kapsam dışıdır**. Arayüzde *"● Salt Okunur İzleme (Gerçek PTY kapsam dışıdır)"* uyarısı açıkça gösterilir. Masaüstü istemcisine yeni terminal çalıştırma veya kabuk yetkisi verilmemiştir.

---

## 5. Test ve Doğrulama

Masaüstü istemcisi, gateway uçları ve UI smoke testlerini çalıştırmak için:

```bash
# Tüm masaüstü testleri (istemci, ağaç, DAG, diyaloglar, gateway uçları ve gerçek daemon E2E):
python3 -m unittest discover -s tests -p "test_desktop*.py"

# Fixture verisi ile UI smoke ve ilk çizim ölçümü:
python3 scripts/benchmark_desktop.py

# Gerçek Ubuntu masaüstü (X11 / Wayland veya offscreen) canlı E2E doğrulama betiği:
python3 scripts/test_live_desktop_ubuntu.py [--offscreen]

# Tam depo test paketini çalıştırmak için:
python3 -m pytest -p no:anyio
```
