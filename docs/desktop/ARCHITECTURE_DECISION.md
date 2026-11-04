# ADR-001: Virtuoso Masaüstü Mimarisi ve Teknoloji Seçimi

- **Tarih:** 2026-11-04
- **Durum:** Önerildi (İnceleme Bekliyor)
- **Kapsam:** M0 — Mevcut Durum Denetimi ve Masaüstü Mimarisi
- **Bağlantılı Issue:** https://github.com/itopall/virtuoso/issues/1
- **Karar Verici:** Antigravity AI / Virtuoso Mimarlık Ekibi

---

## 1. Bağlam ve Problem Tanımı

Virtuoso, insan gözetimi ve katı yetkilendirme sınırları (`goal -> plan proposal -> read-only critic -> human approval -> explicit activation -> dependency scheduler -> isolated agent execution -> validation -> human review/acceptance -> explicit publish`) ile çalışan çoklu yapay zekâ (Codex, Claude Code, Antigravity) kodlama orkestrasyon sistemidir.

Mevcut çekirdek:
- Tamamen Python 3 standard kütüphanesi ve FastAPI üzerine kuruludur.
- Git worktree bazlı izolasyon, HMAC/SHA-256 doğrulamaları ve dayanıklı JSON/JSONL veri katmanlarına sahiptir.
- Tarayıcı tabanlı bir kontrol paneli (`virtuoso/gateways/web.py`) ve Telegram botu (`virtuoso/gateways/telegram.py`) sunmaktadır.

**Hedef:** Virtuoso'yu Linux (Ubuntu) ortamında birinci sınıf, güvenilir, düşük kaynak tüketen, kesintisiz çalışan ve 8 referans projenin (Vicoa, Paradev, Paperclip, Herdr, Happy, Codewhale, OpenHuman, AnythingLLM) en iyi özelliklerini bünyesinde toplayan bir **masaüstü orkestrasyon ortamına** dönüştürmektir.

---

## 2. Değerlendirilen Masaüstü Teknolojileri

Üç ana masaüstü çerçevesi incelenmiştir:
1. **PySide6 / Qt 6 (Python için Resmi Qt)**
2. **Electron (Chromium + Node.js)**
3. **Tauri v2 (Rust + WebKitGTK/Webview + Web Teknolojileri)**

### 2.1. Karşılaştırma Matrisi

| Kriter | PySide6 / Qt 6 | Electron | Tauri v2 |
| :--- | :--- | :--- | :--- |
| **Ubuntu / Linux Uyumluluğu** | **Mükemmel (10/10)**: Ubuntu 22.04/24.04 üzerinde native Wayland/X11 desteği, sistem temasıyla tam uyum, libnotify/D-Bus entegrasyonu. | **Orta-İyi (7/10)**: Ubuntu'da çalışır; ancak Chromium sandbox'ı Ubuntu 24.04'ün kısıtlı unprivileged user namespace politikasıyla çakışabilmektedir. | **Zayıf-Orta (5/10)**: Linux'ta WebKitGTK (`libwebkit2gtk-4.1-dev`) sistem kütüphanesine bağımlıdır. Dağıtım sürümleri arası uyumsuzluk riski yüksektir. |
| **Boşta Bellek Tüketimi (Idle RAM)** | **Çok Düşük (~60 - 110 MB)**: Native C++ widget motoru sayesinde minimum bellek tüketir. | **Çok Yüksek (~350 - 800 MB)**: Chromium tarayıcı çekirdeği + GPU prosesi + render motoru + Node.js çalışma zamanı. | **Düşük-Orta (~90 - 170 MB)**: WebKitGTK motoru ve Rust arka planı. Yoğun log akışında WebKitGTK bellek sızıntısına yatkındır. |
| **Soğuk Başlangıç Süresi (Cold Start)** | **Çok Hızlı (< 0.5 sn)**: Python modülleri ve Qt kütüphaneleri anında yüklenir. | **Yavaş (1.8 - 3.5 sn)**: Chromium çalışma zamanı ve V8 motorunun ilklendirilmesi zaman alır. | **Hızlı (0.6 - 1.2 sn)**: Rust ikili dosyası anında başlar; Webview motoru başlatılır. |
| **Virtuoso FastAPI / Python Entegrasyonu** | **Kusursuz / Doğal**: Aynı Python çalışma zamanında `CoordinationService` doğrudan çağrılabilir veya yerel loopback/UDS üzerinden FastAPI'ye bağlanabilir. | **Zor / Dolaylı**: Python backend harici bir sidecar proses olarak yönetilmeli; Node.js <-> Python arasında IPC/HTTP köprüsü kurulmalıdır. | **Karmaşık**: Rust backend, Python sidecar'ını `std::process` ile yönetmeli, Webview <-> Rust <-> Python üçlü katmanlı köprü gerektirir. |
| **Güvenlik ve IPC Tehdit Modeli** | **En Güvenli**: Web render açığı ve DOM XSS riski yoktur. Yerel IPC, Linux dosya izinleri (`0600`) ile korunan Unix Domain Socket (`/run/user/$UID/virtuoso.sock`) üzerinden akar. | **Yüksek Risk**: Chromium uzaktan kod yürütme (RCE) ve `nodeIntegration` / `contextIsolation` hataları ciddi güvenlik riskleri barındırır. | **İyi-Orta**: Rust yetki sistemi güvenlidir; ancak Webview-Rust-Python arası köprüde parametre sızıntısı riski bulunur. |
| **Paketleme ve Dağıtım (.deb / AppImage)** | **Kolay**: Standart `.deb`, AppImage veya PyInstaller / Briefcase ile tek paket dağıtım. Python bağımlılıkları wheel olarak gömülür. | **Büyük Boyut (> 150 MB)**: `electron-builder` ile paketlenir; devasa ikili dosya üretir. | **Karmaşık**: `cargo tauri build` küçük ikili üretse de Python sanal ortamını ve tüm bağımlılıkları yanına paketlemek zorundadır. |
| **Geliştirici ve Bakım Maliyeti** | **En Düşük**: Tek dil (Python). Virtuoso çekirdek geliştiricileri JavaScript/Rust öğrenmek veya iki ayrı ekosistem sürdürmek zorunda kalmaz. | **Yüksek**: Node.js/npm paket yönetimi, Electron sürüm yükseltmeleri, Chromium güvenlik yamaları ve Python backend senkronizasyonu. | **En Yüksek**: Rust, TypeScript ve Python olmak üzere üç farklı dil ve derleme zincirinin (toolchain) eş zamanlı bakımı gerekir. |

---

## 3. Karar ve Gerekçelendirme

### Seçilen Mimari: **PySide6 (Qt 6) Tabanlı Yerel Masaüstü İstemcisi + Unix Domain Socket (UDS) / In-Process FastAPI Süpervizörü**

### Temel Gerekçeler:
1. **Ubuntu ve Linux-First Uyumluluğu:** Virtuoso'nun öncelikli çalışma ortamı Ubuntu'dur. Qt 6, Linux masaüstünde en kararlı, Wayland ve X11 ile sorunsuz çalışan, sistem tepsisi (system tray), yerel bildirimler (`libnotify`) ve masaüstü kısayolları ile kusursuz entegre olan çerçevedir.
2. **Sıfır Ekosistem Çatışması (Tek Dil - Python):** Virtuoso'nun tüm orkestrasyon çekirdeği, iş akışı mantığı, agent adaptörleri ve testleri Python 3.10+ ile yazılmıştır. PySide6 kullanılarak, geliştiriciler aynı tip tanımlarını (`virtuoso.core.models`), hata sınıflarını ve servislerini UI katmanında da doğrudan kullanabilir.
3. **Üstün Kaynak Verimliliği:** Ajanlar (Codex, Claude) eş zamanlı çalışırken sistem kaynaklarını (CPU/RAM) tüketmektedir. Masaüstü kabuğunun boşta 400-800 MB RAM tüketen bir Electron süreci olmaması, 100 MB'ın altında hafif bir Qt sürecinde kalması çoklu ajan performansını doğrudan korur.
4. **Sıkı Güvenlik ve İzolasyon:** Harici bir web tarayıcı motoru (Chromium/WebKitGTK) zorunlu kılınmayarak DOM XSS veya renderer açıklarından kaçınılır. Yerel IPC, `/run/user/$UID/virtuoso.sock` adresindeki Unix Domain Socket üzerinden ve Linux dosya izinleriyle korunur. Hassas kimlik bilgileri bellekte tutulur, ağ soketine açılmaz.
5. **Gerektiğinde Web Katmanıyla Hibrit Birliktelik:** Gelişmiş diff inceleme ve grafik görselleştirme bileşenleri gerektiğinde Qt'nin `QWebEngineView` (veya hafif yerel render motoru) ile desteklenebilir, ancak uygulamanın ana iskeleti ve terminal emülasyonu native Qt widget'ları (`QPlainTextEdit`, `QProcess`, `QTreeView`) üzerinde çalışır.

---

## 4. Sistem ve Süreç Mimarisi

```text
┌────────────────────────────────────────────────────────────────────────┐
│                   Virtuoso Desktop (PySide6 / Qt 6)                   │
├────────────────────────────────────────────────────────────────────────┤
│  ┌──────────────────┐  ┌──────────────────┐  ┌──────────────────────┐  │
│  │ Proje Ağacı ve   │  │ Plan/DAG Grafiği │  │ İnteraktif Terminal /│  │
│  │ İş Akışı Listesi │  │ (QGraphicsScene) │  │ Canlı Log Konsolu    │  │
│  └────────┬─────────┘  └────────┬─────────┘  └──────────┬───────────┘  │
│           │                     │                       │              │
│  ┌────────▼─────────────────────▼───────────────────────▼───────────┐  │
│  │                 Desktop UI State & Action Controller             │  │
│  └──────────────────────────────┬───────────────────────────────────┘  │
└─────────────────────────────────┼──────────────────────────────────────┘
                                  │ Direct Python Calls /
                                  │ Local Unix Domain Socket (UDS)
┌─────────────────────────────────▼──────────────────────────────────────┐
│                    Virtuoso Core Daemon (Python)                       │
├────────────────────────────────────────────────────────────────────────┤
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │ CoordinationService & TaskSupervisor                             │  │
│  ├──────────────────────────────────────────────────────────────────┤  │
│  │ - GitWorktreeManager (İzole çalışma alanları)                   │  │
│  │ - Agent Adapters (Codex CLI, Claude Code CLI, Antigravity Critic)│  │
│  │ - Authority Boundary: Plan Approval, Review Decisions, Publish   │  │
│  │ - Outbox Reconciler & Audit Logging                              │  │
│  └──────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────┘
```

### 4.1. Süreç Yaşam Döngüsü ve Süpervizyon
1. **İkili Mod:**
   - **Gömülü Mod (Tek Süreç):** Masaüstü uygulaması doğrudan `bootstrap.create_service()` fonksiyonunu çağırarak arayüzü ve orkestrasyonu tek bir Python sürecinde başlatabilir (geliştirme ve hızlı başlangıç için).
   - **İstemci-Daemon Modu (Önerilen Üretim Mimarisi):** Arka planda `virtuoso.service` (veya `systemd --user` servisi) bir Unix Domain Socket dinler. Masaüstü arayüzü çökerse veya kullanıcı arayüzü kapatırsa, ajanların görevleri ve worktree işlemleri kesintisiz devam eder (Herdr dayanıklılık modeli).
2. **Olay Akışı (Streaming):**
   - Ajan çıktıları ve loglar, yerel soket üzerinden SSE veya chunked streaming ile arayüze aktarılır.
   - PTY/Terminal çıkışları anlık olarak PySide6 konsoluna iletilir.

---

## 5. Değişmezler ve Güvenlik Sınırları (Invariants)

1. **Çekirdek Dokunulmazlığı:** Masaüstü arayüzü yalnızca bir istemci/ağ geçidi (gateway) katmanıdır. `virtuoso/core/` altındaki durum geçişleri, invariantlar, doğrulama kuralları masaüstü koduna taşınamaz.
2. **Antigravity Plan Eleştirmeni Sınırı:** Antigravity CLI yalnızca `plan` modunda salt-okunur eleştirmen (`critic`) olarak çalıştırılabilir. Masaüstü arayüzünden doğrudan kod değiştirme yetkisi verilemez.
3. **Ayrık Yayınlama Sınırı (Explicit Publish):** Ajanın kodu başarıyla yazması ve testlerin geçmesi otomatik yayınlama (`publish` veya `push`) anlamına gelmez. Masaüstü arayüzünde "Kabul Et" (Accept) ve "Yayınla" (Publish) her zaman iki ayrı onay adımı olarak kalacaktır.
4. **Hassas Bilgi İzolasyonu:** API anahtarları, yetkilendirme dosyaları (`authorization.json`) ve gizli veriler arayüzde açık metin olarak loglanamaz.
