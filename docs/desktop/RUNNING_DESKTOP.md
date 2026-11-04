# Virtuoso Desktop [M1a] Çalıştırma ve Kurulum Kılavuzu

Bu belge, Ubuntu / Linux ortamında `virtuoso-desktop` uygulamasının temiz kurulumunu, arka plan daemon/gateway bağlantısını ve test adımlarını açıklar.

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
     - `[!]` İnceleme Bekleyen (Review Pending)
     - `[>]` Çalışmakta olan (Running)
     - `[-]` Sırada / Engellenmiş (Queued / Blocked)
2. **Görev Detayı ve Plan Aksiyonları (Orta Panel):**
   - Görev seçildiğinde durum, ajan, attempt ve çalışma alanı (worktree) bilgisi gösterilir.
   - Eğer görev bir planla ilişkiliyse "Planı Onayla" veya "Revizyon İste" butonları kullanılabilir.
3. **İnceleme ve Karar Verme (Sağ Panel):**
   - Görev `REVIEW_PENDING` durumundayken:
     - **Accept Task:** Görevi kabul eder. Kesinlikle otomatik publish yapmaz.
     - **Request Rework:** Ajanın yapması gereken revizyon gerekçesini sorar ve yeniden çalışma kuyruğuna alır.
     - **Publish Modal (Korumalı Yayınlama):** Ayrı ve korumalı modal pencere açar. Preflight kontrolü yapılmadan ve operatör onay kutusu işaretlenmeden yayınlama yapılamaz.
4. **Görev Logları (Alt Panel):**
   - Seçili görevin gerçek attempt logları formatlanmış ve hassas verilerden arındırılmış (redacted) olarak gösterilir.
   - Metin arama/filtreleme kutusu ile loglar içinde hızlı filtreleme yapılabilir.

---

## 5. Test ve Doğrulama

Masaüstü istemcisi, gateway uçları ve UI smoke testlerini çalıştırmak için:

```bash
# Tüm masaüstü testleri (istemci, ağaç, diyaloglar, gateway uçları ve gerçek daemon E2E):
python3 -m unittest discover -s tests -p "test_desktop*.py"

# Fixture verisi ile UI smoke ve ilk çizim ölçümü:
python3 scripts/benchmark_desktop.py

# Canlı daemon ile uçtan uca (E2E) read-only doğrulama:
python3 scripts/verify_desktop_e2e.py

# Gerçek Ubuntu masaüstü (X11 / Wayland veya offscreen) canlı E2E doğrulama betiği:
python3 scripts/test_live_desktop_ubuntu.py [--offscreen]
```
