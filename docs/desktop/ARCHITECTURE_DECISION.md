# ADR-001: Virtuoso Masaüstü Mimarisi ve Teknoloji Seçimi

- **Tarih:** 2026-11-04
- **Durum:** Önerildi (İnceleme Bekliyor — Rework Revizyonu)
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

> [!NOTE]
> Aşağıdaki bellek ve başlangıç süreleri henüz Virtuoso özelinde ampirik benchmark ile ölçülmemiş, benzer karmaşıklıktaki Linux masaüstü uygulamaları için **tipik tahmini endüstriyel aralıklardır**. Donanım (CPU/RAM), masaüstü ortamı (GNOME/Wayland vs. X11) ve arayüz bileşenleri (salt native widget vs. WebEngine) tüketimi doğrudan etkiler. M1 aşamasında standart benchmark prosedürü ile kesin ölçüm raporu üretilecektir.

| Kriter | PySide6 / Qt 6 | Electron | Tauri v2 |
| :--- | :--- | :--- | :--- |
| **Ubuntu / Linux Uyumluluğu** | **Yüksek Uyumluluk**: Ubuntu 22.04/24.04 üzerinde yerel Wayland ve X11 desteği, sistem temasıyla tam uyum, harici tarayıcı motoru bağımlılığı olmadan çalışma, libnotify/D-Bus entegrasyonu. | **Orta Uyumluluk**: Ubuntu'da yaygın çalışır; ancak Chromium sandbox mekanizması Ubuntu 24.04'ün kısıtlı unprivileged user namespace (`AppArmor`) politikalarıyla ek yapılandırma gerektirebilmektedir. | **Orta-Kritik Bağımlılık**: Linux üzerinde `libwebkit2gtk-4.1-dev` sistem kütüphanesine sıkı bağımlıdır. Farklı Ubuntu/Debian sürümleri arasında WebKitGTK ABI ve render uyumsuzlukları riski taşır. |
| **Boşta Bellek Tüketimi (Idle RAM) — Tipik Tahmini Aralık\*** | **Düşük (~60 - 110 MB tahmini)\***: Native Qt C++ widget motoru. *(Önemli Not: İleride `QWebEngineView` kullanılırsa Chromium motoru nedeniyle bellek ~250-400+ MB seviyesine yükselebilir; bu nedenle M1 MVP'de salt yerel widget'lar hedeflenir).* | **Yüksek (~350 - 800 MB tahmini)\***: Chromium tarayıcı ana süreci + GPU süreci + render süreci + Node.js çalışma zamanı. | **Orta (~90 - 170 MB tahmini)\***: WebKitGTK render süreci ve Rust arka planı. Yoğun DOM ve log akışlarında WebKitGTK bellek ayak izi büyüyebilmektedir. |
| **Soğuk Başlangıç Süresi (Cold Start) — Tipik Tahmini Aralık\*** | **Hızlı (< 0.5 - 1.0 sn tahmini)\***: Python modülleri ve dinamik Qt paylaşımlı kütüphanelerinin yüklenmesi. | **Yavaş (1.8 - 3.5 sn tahmini)\***: Chromium çalışma zamanı ve V8 motorunun tam ilklendirilmesi. | **Hızlı (0.6 - 1.2 sn tahmini)\***: Derlenmiş Rust ikili dosyasının başlaması ve sistem webview'ının ilklendirilmesi. |
| **Virtuoso Çekirdek Entegrasyonu** | **Doğrudan ve Düşük Katman**: Python tabanlı çalışma ortamı. Aynı dil ekosistemi sayesinde tip modelleri (`virtuoso.core.models`), hata hiyerarşisi ve API istemcisi doğrudan paylaşılır. | **Dolaylı / Köprülü**: Node.js ve Python arasında ayrı süreç (sidecar) yönetimi, IPC serileştirme ve iki ayrı çalışma zamanının yaşam döngüsü senkronizasyonu gerekir. | **Çok Katmanlı**: Rust backend, Python sidecar sürecini yönetmeli; Webview (JS) <-> Rust <-> Python üçlü katmanında IPC köprüsü sürdürülmelidir. |
| **Tehdit Modeli ve Güvenlik Sınırları** | **Dar Saldırı Yüzeyi**: Web tarayıcı motoru (Chromium/WebKit) barındırmaz; DOM tabanlı XSS ve Webview IPC kaçış açıkları bulunmaz. Yerel IPC, çekirdek düzeyinde `SO_PEERCRED` ile doğrulanan Unix Domain Socket üzerinden çalışır. | **Geniş Saldırı Yüzeyi**: Chromium render açıkları, XSS zafiyetlerinin `nodeIntegration` / `contextIsolation` konfigürasyon hatalarıyla yerel kabuk erişimine dönüşme riski. | **Dengeli**: Rust bellek güvenliği güçlüdür; ancak Webview ile Rust arasındaki RPC köprüsünde argüman doğrulama ve veri sızıntısı riskleri kontrol edilmelidir. |
| **Paketleme ve Dağıtım (.deb / AppImage)** | **Standart Linux Dağıtımı**: `.deb`, AppImage veya PyInstaller/Briefcase ile paketleme. Sistem Python kütüphaneleriyle temiz entegrasyon. | **Büyük Paket Boyutu (> 150 MB)**: Chromium motorunun her pakete gömülmesi zorunluluğu. | **Küçük İkili, Karmaşık Paketleme**: Rust ikili dosyası küçük olsa da Python çalışma zamanı ve tüm pip bağımlılıklarının dağıtım paketine dahil edilmesi gerekir. |
| **Geliştirici ve Bakım Maliyeti** | **Tek Dil / Düşük Bakım**: Tek çalışma zamanı (Python 3.10+). Ek dil ve derleme araç zinciri (Node.js/npm veya Rust/cargo) bakım yükü getirmez. | **Yüksek Bakım**: Node.js/npm bağımlılık zinciri, Electron sürüm yükseltmeleri, Chromium güvenlik yamaları ve Python backend eş zamanlı bakımı. | **Yüksek Bakım**: Rust, TypeScript ve Python olmak üzere üç farklı teknoloji yığınının ve derleme zincirinin eş zamanlı bakımı. |

---

## 3. Karar ve Gerekçelendirme

### Seçilen Mimari: **PySide6 (Qt 6) Masaüstü İstemcisi + Ayrı Virtuoso Daemon (`virtuoso-daemon`) + Yetkili Yerel IPC (Unix Domain Socket)**

### Temel Gerekçeler:
1. **Ubuntu ve Linux-First Uyumluluğu:** Virtuoso'nun öncelikli çalışma ortamı Ubuntu'dur. Qt 6, Linux masaüstünde en kararlı, Wayland ve X11 ile sorunsuz çalışan, sistem tepsisi (system tray), yerel bildirimler (`libnotify`/D-Bus) ve masaüstü kısayolları ile yerel entegre olan çerçevedir.
2. **Sıfır Ekosistem Çatışması (Tek Dil - Python):** Virtuoso'nun tüm orkestrasyon çekirdeği, iş akışı mantığı, agent adaptörleri ve testleri Python 3.10+ ile yazılmıştır. PySide6 kullanılarak, geliştiriciler aynı tip tanımlarını (`virtuoso.core.models`), hata sınıflarını ve servis modellerini UI katmanında da doğrudan kullanabilir.
3. **Kaynak Verimliliği ve Ajan Önceliği:** Ajanlar (Codex, Claude) eş zamanlı çalışırken derleme, test ve analiz için sistem kaynaklarını (CPU/RAM/IO) yoğun şekilde tüketmektedir. Masaüstü kabuğunun yerel widget'larla hafif kalması, sistem kaynaklarının ajan çalıştırmalarına ayrılmasını sağlar.
4. **Daraltılmış Tehdit Yüzeyi:** Harici bir web tarayıcı motoru (Chromium/WebKitGTK) zorunlu kılınmayarak DOM XSS ve Webview render açıklarından kaçınılır.
5. **M1 Aşamasında Salt Yerel Widget'lar:** İlk aşamada Chromium/WebEngine bağımlılığından bilinçli olarak kaçınılacak; terminal, log ve diff gösterimleri yerel Qt widget'ları (`QPlainTextEdit`, `QTreeView`, `QGraphicsView`) ile gerçekleştirilecektir.

---

## 4. Sistem ve Süreç Yaşam Döngüsü Mimarisi

### 4.1. Tek Üretim Mimarisi: Ayrı Daemon + Yetkili Yerel IPC

Virtuoso'nun temel hedeflerinden biri (Herdr dayanıklılık modeli), operatör masaüstü penceresini kapattığında veya arayüz beklenmedik şekilde çöktüğünde dahi arka planda çalışan uzun süreli ajan görevlerinin, Git worktree operasyonlarının ve doğrulama süreçlerinin **kesintisiz devam etmesidir**.

Bu nedenle **üretim için tek mimari: Ayrı Daemon + Yetkili Yerel IPC** olarak belirlenmiştir:
- **`virtuoso-daemon` (Arka Plan Servisi):** Çekirdek `CoordinationService`, `TaskSupervisor`, `GitWorktreeManager` ve ajan adaptörlerini barındırır. Linux üzerinde bağımsız bir süreç veya `systemd --user` servisi olarak çalışır.
- **`virtuoso-desktop` (Masaüstü Arayüzü):** PySide6 tabanlı salt-istemci katmanıdır. Doğrudan durum dosyalarına dokunmaz; daemon ile Unix Domain Socket üzerinden iletişim kurar.
- **Embedded Mod (Yalnızca Test ve Geliştirme):** Masaüstü uygulamasının `bootstrap.create_service()` ile in-process çalışması **yalnızca otomatik testler, CI ve hızlı yerel geliştirme ortamları için bir geliştirme alternatifi** olarak sınırlandırılmıştır. Üretimde ve gerçek ajan çalıştırmalarında kesinlikle ayrı daemon mimarisi kullanılacaktır.

```text
┌────────────────────────────────────────────────────────────────────────┐
│               Virtuoso Desktop Client (PySide6 / Qt 6)                 │
├────────────────────────────────────────────────────────────────────────┤
│  ┌──────────────────┐  ┌──────────────────┐  ┌──────────────────────┐  │
│  │ Proje / Görev    │  │ M1a: Durum Kartı │  │ M1a: Log Görüntüleme │  │
│  │ Listesi (Tree)   │  │ M1b: DAG Grafiği │  │ M1b: Canlı PTY Akışı │  │
│  └────────┬─────────┘  └────────┬─────────┘  └──────────┬───────────┘  │
│           │                     │                       │              │
│  ┌────────▼─────────────────────▼───────────────────────▼───────────┐  │
│  │   Desktop API Client (Yetkili IPC İstemcisi & Olay Dinleyici)    │  │
│  └──────────────────────────────┬───────────────────────────────────┘  │
└─────────────────────────────────┼──────────────────────────────────────┘
                                  │ Unix Domain Socket (UDS)
                                  │ SO_PEERCRED Doğrulaması + Yerel Auth Token
┌─────────────────────────────────▼──────────────────────────────────────┐
│                    Virtuoso Core Daemon (Python)                       │
│              (systemd --user veya bağımsız arka plan süreci)            │
├────────────────────────────────────────────────────────────────────────┤
│  ┌──────────────────────────────────────────────────────────────────┐  │
│  │ IPC Gateway & Event Dispatcher (UDS / FastAPI / SSE)             │  │
│  ├──────────────────────────────────────────────────────────────────┤  │
│  │ CoordinationService & TaskSupervisor                             │  │
│  │ - GitWorktreeManager (İzole çalışma alanları)                   │  │
│  │ - Agent Adapters (Codex CLI, Claude Code CLI, Antigravity Critic)│  │
│  │ - Authority Boundary: Plan Approval, Review Decisions, Publish   │  │
│  │ - Outbox Reconciler & Audit Logging                              │  │
│  └──────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────┘
```

### 4.2. Yerel IPC Güvenliği, Yetkilendirme ve Soket Yaşam Döngüsü

Unix Domain Socket (UDS) dosya izinleri (`0600`) tek başına yeterli bir yetkilendirme garantisi sağlamaz. Aşağıdaki çok katmanlı güvenlik mekanizması uygulanacaktır:

1. **Çekirdek Düzeyinde Kimlik Doğrulama (`SO_PEERCRED`):**
   - Daemon, her yeni UDS bağlantısında Linux soket seçeneği `getsockopt(SOL_SOCKET, SO_PEERCRED)` çağrısı yaparak bağlanan istemcinin efektif `UID`, `GID` ve `PID` değerlerini çekirdekten okur.
   - İstemci `UID`'si daemon'u çalıştıran kullanıcı `UID`'si ile birebir eşleşmek zorundadır. Farklı bir kullanıcıdan veya konteynerden gelen bağlantılar anında sonlandırılır.
2. **Soket Yolu ve Dizin İzinleri (Path & Directory Ownership):**
   - **Öncelikli Yol:** `$XDG_RUNTIME_DIR/virtuoso/virtuoso.sock` (Ubuntu varsayılanında `/run/user/$UID/virtuoso/virtuoso.sock`). Dizin izinleri katı `0700` (`rwx------`), soket izinleri `0600` (`rw-------`) olarak ayarlanır. Sembolik link (symlink) tuzaklarına karşı dizin kontrolü ve `O_NOFOLLOW` bayrağı kullanılır.
   - **Fallback Yolu:** `$XDG_RUNTIME_DIR` veya `/run/user/$UID` mevcut değilse (örneğin headless ortamlar, systemd bulunmayan konteynerler veya kısıtlı SSH oturumları): `~/.local/state/virtuoso/virtuoso.sock` yolu kullanılır. Ana dizin `~/.local/state/virtuoso` yoksa oluşturulur ve `0700` izinleriyle kilitlenir.
3. **Yetkilendirme ve Yerel Oturum El Sıkışması (Authz Handshake):**
   - Soket bağlantısı açıldığında istemci, daemon başlatılırken üretilen ve yalnızca ilgili kullanıcının okuyabildiği yerel oturum tokenini (`~/.local/state/virtuoso/session.token` veya runtime secret) ilk el sıkışma (handshake) paketinde sunar.
   - Tüm istekler Virtuoso çekirdeğinin `virtuoso.core.authorization` yetki kontrolünden (`Capability` bazlı) geçer; yetkisiz eylemler reddedilir ve denetim günlüğüne (`audit`) kaydedilir.
4. **Süreç Kilidi ve Çoklu İstemci Politikası:**
   - **Tekil Daemon Kilidi:** Daemon başlangıçta `$XDG_RUNTIME_DIR/virtuoso/daemon.pid` dosyası üzerinde `fcntl.flock(LOCK_EX | LOCK_NB)` ile kilit alır. Kilit alınamazsa ikinci bir daemon başlatılamaz.
   - **Çoklu İstemci Politikası:** Tek bir daemon'a birden fazla yerel istemci (örneğin masaüstü penceresi ve eş zamanlı CLI komutu) bağlanabilir. Durum güncellemeleri ve log akışları bağlı tüm istemcilere eş zamanlı (broadcast / pub-sub) iletilir. Ancak insan onayı, plan kararı ve yayınlama gibi durum değiştiren (state-mutating) eylemler tekil işlem sırasına ve kilit denetimine tabidir.
5. **Systemd Servis Fallback'i:**
   - Standart sistemlerde `systemd --user enable --now virtuoso.service` önerilen yöntemdir.
   - Systemd user yöneticisinin bulunmadığı ortamlarda daemon, standart POSIX daemonize mekanizması (çift çatallanma - double fork, PID yönetimi, `SIGTERM`/`SIGHUP` işleyicileri) ile arka planda güvenle çalıştırılır.

---

## 5. Değişmezler ve Güvenlik Sınırları (Invariants)

1. **Çekirdek Dokunulmazlığı:** Masaüstü arayüzü yalnızca bir istemci katmanıdır. `virtuoso/core/` altındaki durum geçişleri, invariantlar ve doğrulama kuralları masaüstü koduna kopyalanamaz veya taşınamaz. Arayüz doğrudan veritabanı veya state dosyalarına yazamaz.
2. **Antigravity Plan Eleştirmeni Sınırı:** Antigravity CLI yalnızca `plan` modunda salt-okunur eleştirmen (`critic`) olarak çalıştırılabilir. Masaüstü arayüzünden doğrudan kod değiştirme yetkisi verilemez.
3. **Ayrık Yayınlama Sınırı (Explicit Publish):** Ajanın kodu başarıyla yazması ve testlerin geçmesi otomatik yayınlama (`publish` veya `push`) anlamına gelmez. Masaüstü arayüzünde "Kabul Et" (Accept) ve "Yayınla" (Publish) her zaman iki ayrı onay adımı olarak kalacaktır.
4. **Hassas Bilgi İzolasyonu:** API anahtarları, yetkilendirme dosyaları (`authorization.json`) ve gizli veriler arayüzde açık metin olarak loglanamaz ve ekranda maskelenerek gösterilir.
