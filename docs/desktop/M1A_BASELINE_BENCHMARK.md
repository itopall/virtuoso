# Virtuoso Desktop [M1a] — İlk Ampirik Ölçüm Raporu (Baseline Benchmark Report)

Bu rapor, Virtuoso Desktop M1a dikey diliminin (Vertical Slice MVP) Ubuntu/Linux ortamındaki soğuk başlangıç ve boşta bellek (RSS) tüketiminin ampirik ölçüm sonuçlarını ve metodolojisini belgeler.

---

## 1. Test Ortamı ve Donanım Özellikleri

- **İşletim Sistemi:** Linux (Ubuntu 22.04 / 24.04 uyumlu, x86_64, glibc 2.35+)
- **Grafik / Pencereleme:** Offscreen / Wayland / X11 (`QT_QPA_PLATFORM=offscreen`)
- **Python Sürümü:** Python 3.10.12
- **PySide6 Sürümü:** 6.12.0 (Qt 6.12 mimarisi)
- **Ölçüm Aracı:** `scripts/benchmark_desktop.py` (`psutil` ve `time.perf_counter`)

---

## 2. Ampirik Ölçüm Sonuçları

| Metrik | Ölçülen Değer | Açıklama |
| :--- | :--- | :--- |
| **Soğuk Başlangıç Süresi (Cold Startup)** | **35.34 ms** | `QApplication` başlatılması, widget ağacının oluşturulması ve ilk render tamamlama süresi |
| **İlk Bellek Tüketimi (Initial RSS)** | **72.25 MB** | Pencere açıldıktan ve ilk görevler yüklendikten hemen sonraki süreç RSS boyutu |
| **Boşta Bellek Tüketimi (Idle RSS)** | **75.84 MB** | Render sonrası boşta bekleme durumundaki kararlı süreç RSS boyutu |
| **Ekran Görüntüsü Boyutu** | **108.8 KB** (111,435 bytes) | `docs/desktop/screenshots/virtuoso_desktop_m1a.png` render doğrulaması |

> [!NOTE]
> M0 mimari planında (`docs/desktop/DELIVERY_PLAN.md`) kararlaştırıldığı gibi, peşin ve afaki bellek garantileri (örn. peşin `<120 MB`) verilmemiş; gerçek ampirik ölçümle **75.84 MB** seviyesinde oldukça hafif ve verimli bir taban belirlenmiştir. Bu veri, M1b (PTY ve DAG) ve M2 için somut optimizasyon bütçesi sağlayacaktır.

---

## 3. Doğrulama Prosedürü

Testi temiz bir ortamda tekrarlamak için:

```bash
# 1. Sanal ortam veya bağımlılıkların yüklenmesi
pip install -r requirements-desktop.txt

# 2. Benchmark ve offscreen render çalıştırılması
python3 scripts/benchmark_desktop.py
```

---

## 4. Ekran Görüntüsü ve Görsel Kanıt

Aşağıdaki ekran görüntüsü, `scripts/benchmark_desktop.py` tarafından offscreen modda oluşturulan gerçek pencere render'ıdır:

![Virtuoso Desktop M1a Penceresi](screenshots/virtuoso_desktop_m1a.png)
