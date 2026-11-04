# Virtuoso Masaüstü ve Referans Projeler Özellik Matrisi

- **Tarih:** 2026-11-04
- **Durum:** M0 Değerlendirmesi Tamamlandı
- **Bağlantılı Issue:** https://github.com/itopall/virtuoso/issues/1

Bu belge, Virtuoso'nun mevcut yeteneklerini ve hedeflenen masaüstü orkestrasyon sistemi doğrultusunda incelenen 8 açık kaynak referans projeyi (Vicoa, Paradev, Paperclip, Herdr, Happy, Codewhale, OpenHuman, AnythingLLM) kapsamlı şekilde karşılaştırmaktadır.

---

## 1. Referans Projelerin Detaylı Analizi

### 1.1. Vicoa (`vicoa-ai/vicoa`)
- **Açıklama:** Masaüstü, mobil ve VPS üzerinden kodlama ajanları takımını yöneten yapay zekâ IDE'si.
- **Lisans:** AGPL-3.0
- **Diller:** Python, TypeScript, React

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Çoklu ajan yürütme motoru (Codex CLI, Claude Code CLI).
   - Salt okunur Antigravity plan eleştirmeni.
   - Sınırlandırılmış çalışma alanı izinleri (`read-only`, `workspace-write`).
   - Görev durum makinesi ve doğrulama parmak izi denetimleri.
2. **Virtuoso'da Eksik Olanlar:**
   - Linux yerel masaüstü penceresi ve sistem tepsisi (system tray) kabuğu.
   - Oturum yeniden bağlanma (reconnect) ve kopan bağlantı toleransı.
   - Masaüstü / mobil bildirim entegrasyonu (libnotify).
   - Anlık ajan çıktıları için birleşik SSE/WebSocket veri akışı.
3. **Doğrudan Entegre Edilebilecekler:**
   - **SIFIR KOD KOPYALAMA.** AGPL-3.0 lisansı güçlü copyleft içerir; Virtuoso'nun çekirdek lisans sınırlarını lekeleme riski taşır. Yalnızca UX tasarım desenleri ve durum akış mantığı fikir olarak referans alınacaktır.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - PySide6 masaüstü kabuğu ve pencere yöneticisi.
   - Unix Domain Socket üzerinden yerel olay ve log akış protokolü.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* AGPL-3.0 bulaşma riski.
   - *Güvenlik:* Çoklu cihaz/mobil senkronizasyonunda uçtan uca şifreleme ve yetkilendirme açıkları riski.
   - *Performans:* Aşırı WebSocket trafiğinin yerel kaynakları tüketmesi.

---

### 1.2. Paradev (`ParadevAI/Paradev` - eski adıyla Superset)
- **Açıklama:** 100+ kodlama ajanını paralel orkestre eden ajan IDE'si.
- **Lisans:** Elastic License 2.0 (ELv2 - Ticari/Kaynak Kullanım Kısıtlamalı, OSI-onaylı değil)
- **Diller:** TypeScript, Electron

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Görev başına Git worktree izolasyonu (`virtuoso/vcs/worktree.py`).
   - Görev snapshot'ları ve SHA-256 doğrulama parmak izleri.
   - Paralel görev yürütme ve bağımlılık tabanlı DAG çizelgeleyici (`virtuoso/core/supervisor.py`).
2. **Virtuoso'da Eksik Olanlar:**
   - Görev başına yan yana (split-view) terminal pencereleri (PTY).
   - İnteraktif masaüstü git diff ve görsel dosya karşılaştırma arayüzü.
   - Canlı geliştirici önizleme (web dev preview) paneli.
3. **Doğrudan Entegre Edilebilecekler:**
   - **KOD KOPYALANAMAZ.** Elastic License 2.0 (ELv2) barındırma (managed service) ve lisans anahtarı kısıtlamaları içerir; Virtuoso'ya doğrudan kod aktarımı yasal risk oluşturur.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - PySide6 `QTreeView` ve `QPlainTextEdit` tabanlı görsel diff bileşeni.
   - Bağımsız PTY süreç yöneticisi.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* ELv2 tescil ve lisans ihlali riski.
   - *Güvenlik:* 100+ terminal oturumunun kontrolsüz kabuk erişimi oluşturması.
   - *Performans:* 100+ worktree açıldığında disk I/O ve RAM darboğazı.

---

### 1.3. Paperclip (`paperclipai/paperclip`)
- **Açıklama:** İş yerinde çoklu ajanları yönetmek için açık kaynak kurumsal uygulama.
- **Lisans:** MIT
- **Diller:** TypeScript, Node.js

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Hedef -> Plan -> Görev (Goal -> Plan -> Task) hiyerarşisi.
   - Rol tabanlı yetkilendirme modeli (`virtuoso/core/authorization.py`).
   - İnsan onay mekanizmaları (Plan onayı, gözden geçirme, kabul, yeniden çalışma).
   - Olay günlüğü ve denetim izi (`virtuoso/core/observability.py`).
2. **Virtuoso'da Eksik Olanlar:**
   - Ajan ve görev bazlı token bütçeleme ve harcama kotaları.
   - Operatör için bütçe aşım alarmları ve finansal maliyet göstergeleri.
   - Canlı kalp atışı (heartbeat) ve ajan sağlık izleme widget'ı.
3. **Doğrudan Entegre Edilebilecekler:**
   - MIT lisansı kod ve şema uyumludur. Bütçe ve kota veri modelleri Virtuoso Python tiplerine uyarlanabilir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - `virtuoso/core/project_policy.py` içerisine entegre edilecek yerel kota ve harcama doğrulayıcısı.
   - Ajan CLI çıktılarından güvenilir token kullanımının ayıklanması (güvenilmeyen veya eksik verilerde açıkça "Bilinmiyor" durumunun korunması).
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Düşük risk).
   - *Güvenlik:* Sağlayıcıların faturalandırma metriklerinin doğrulanmaması sonucu bütçe sızıntısı.

---

### 1.4. Herdr (`herdrdev/herdr`)
- **Açıklama:** Kodlama ajanlarının çalıştığı dayanıklı çalışma zamanı (durable runtime).
- **Lisans:** Apache-2.0
- **Diller:** Rust

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Temel süreç süpervizörü (`TaskSupervisor`), kiralama (lease) ve tekil sahiplik garantisi.
   - Süreç çökme tespiti ve PID takibi (`ProcessRunner`).
2. **Virtuoso'da Eksik Olanlar:**
   - Dayanıklı PTY oturum yönetimi (Masaüstü arayüzü kapansa dahi arka planda devam eden PTY oturumları).
   - Ajan oturumlarına soket üzerinden kopmadan bağlanabilme ve oturumu geri alabilme (reattach).
   - Çoklu ana makine (multi-host) süreç görünürlüğü.
3. **Doğrudan Entegre Edilebilecekler:**
   - Apache-2.0 lisansı uyumludur. Oturum durum makineleri ve PTY protokolü şemaları doğrudan kullanılabilir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - Linux `pty` / `termios` kütüphanelerini kullanan Python tabanlı dayanıklı oturum yöneticisi.
   - Masaüstü arayüzü çöktüğünde çalışmaya devam eden `virtuoso.service` arka plan mimarisi.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* Apache-2.0 (Uyumlu).
   - *Güvenlik:* PTY soketlerinin yerel kullanıcı izolasyonunun ihlali (yetkisiz kullanıcıların sokete bağlanabilmesi).
   - *Performans:* Açık kalan zombi PTY süreçlerinin işletim sistemi dosya tanıtıcılarını (file descriptors) tüketmesi.

---

### 1.5. Happy (`slopus/happy`)
- **Açıklama:** Claude, Codex ve Grok aboneliklerini tek uygulamada birleştiren mobil/masaüstü istemci.
- **Lisans:** MIT
- **Diller:** Swift, TypeScript

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Yerel kurulu abonelik ve CLI oturumlarını (`claude`, `codex`) yeniden kullanabilme.
   - API anahtarı zorunluluğu olmadan yerel kimlik bilgileriyle çalışma.
   - Telegram üzerinden uzaktan insan onayı ve bildirim kanalı (`virtuoso/gateways/telegram.py`).
2. **Virtuoso'da Eksik Olanlar:**
   - Hızlı oturum devri (session handoff) mimarisi.
   - Yerel masaüstü anlık bildirim kuyruğu (push notification dispatcher).
3. **Doğrudan Entegre Edilebilecekler:**
   - MIT lisanslıdır; bildirim ve oturum durum sözlüğü referans alınabilir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - Linux D-Bus ve `notify-send` / `libnotify` tabanlı masaüstü bildirim entegrasyonu.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Uyumlu).
   - *Güvenlik:* Kimlik ve oturum tokenlarının ağ üzerinden güvensiz aktarımı riski; Virtuoso'da yerel kalmalı.

---

### 1.6. Codewhale (`codewhale-hq/Codewhale`)
- **Açıklama:** Rust ile yazılmış, terminal tabanlı açık kaynaklı açık uçlu ajan çalışma zamanı.
- **Lisans:** MIT
- **Diller:** Rust

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Değiştirilemez yürütme snapshot'ları ve SHA-256 doğrulama parmak izleri.
   - Tip korumalı modeller ve katı durum geçişleri (`virtuoso/core/models.py`).
   - Denetim outbox günlüğü.
2. **Virtuoso'da Eksik Olanlar:**
   - Her ajan çalıştırması için kriptografik yürütme makbuzu (execution receipt).
   - Ajan çalıştırma öncesi ayrıntılı sistem ve çevre ön kontrol (preflight diagnostic) motoru.
   - Katı işletim sistemi düzeyinde sandbox profilleri (AppArmor / seccomp / bubblewrap).
3. **Doğrudan Entegre Edilebilecekler:**
   - MIT lisansı uyumludur. Ön kontrol algoritmaları ve tip tanımlı olay zarfı şemaları doğrudan Python'a uyarlanabilir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - `virtuoso/pilot_operations.py` ve `virtuoso/core/observability.py` içerisine kriptografik makbuz oluşturma yeteneği.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Uyumlu).
   - *Güvenlik:* Makbuz imzalama anahtarlarının korunması.
   - *Performans:* Aşırı hash/imzalama işlemlerinin dosya sistemi I/O gecikmesine neden olması.

---

### 1.7. OpenHuman (`tinyhumansai/openhuman`)
- **Açıklama:** Düşük kaynaklı VPS üzerinde 500+ ajan koşturabilen yüksek verimli ajan altyapısı.
- **Lisans:** GPL-3.0
- **Diller:** Rust

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Bounded worktree'ler ve deterministik durum makineleri.
   - Başarısızlıkta yeniden deneme ve yeniden çalışma (retry/rework) döngüleri.
2. **Virtuoso'da Eksik Olanlar:**
   - Token bütçeli bağlam sıkıştırma (context pruning / compression).
   - Ajan istemleri (prompt) için dinamik bellek ve bağlam optimizasyonu.
3. **Doğrudan Entegre Edilebilecekler:**
   - **KOD KOPYALANAMAZ.** GPL-3.0 virütik lisansı Virtuoso'nun mülkiyet ve dağıtım sınırlarını bozar.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - `virtuoso/planners/` içinde bağımsız bağlam bütçeleme ve sadeleştirme algoritmaları.
   - Upstream pazarlama iddiaları ("500 ajan $10 VPS") doğrulanmadan kabul edilmeyecek, bağımsız test edilecektir.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* GPL-3.0 bulaşma riski.
   - *Güvenlik:* Aşırı bağlam budamanın güvenlik ve iş mantığı kurallarını unutturması riski.

---

### 1.8. AnythingLLM (`Mintplex-Labs/anything-llm`)
- **Açıklama:** Yerel öncelikli, dokümanlarla sohbet ve RAG sağlayan hepsi bir arada yapay zekâ uygulaması.
- **Lisans:** MIT
- **Diller:** JavaScript, Node.js, Electron

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Yerel öncelikli (local-first) mimari felsefesi.
   - Proje konfigürasyonları ve ayrık çalışma alanları.
2. **Virtuoso'da Eksik Olanlar:**
   - Aranabilir proje bilgi tabanı (searchable knowledge base).
   - Doküman indeksleme (PDF, Markdown, kod deposu) ve RAG altyapısı.
   - Vektör ve anahtar kelime tabanlı yerel arama.
3. **Doğrudan Entegre Edilebilecekler:**
   - MIT lisanslıdır. Metin parçalama (chunking) mantığı ve arama şemaları incelenebilir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - Zorunlu harici servis (Ollama, harici vektör veritabanı vb.) gerektirmeyen, Python standard kütüphanesi veya hafif `sqlite-vec` tabanlı yerel doküman indeksleme.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Uyumlu).
   - *Güvenlik:* İndekslenen dosyalardan hassas bilgilerin veya `.env` içeriklerinin ajan istemine sızması.
   - *Performans:* Büyük depolarda arka plan indekslemenin diski kilitlemesi.

---

## 2. Genel Özellik ve Durum Karşılaştırma Matrisi

| Yetenek / Özellik Alanı | Virtuoso (Mevcut) | Vicoa | Paradev | Paperclip | Herdr | Happy | Codewhale | OpenHuman | AnythingLLM | Hedef (Virtuoso Masaüstü) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Linux Masaüstü Kabuğu** | ❌ (Yalnızca Web/CLI) | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | **✅ (PySide6 / Qt 6)** |
| **Görev Başına Worktree İzolasyonu** | ✅ | ⚠️ | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | **✅ (Mevcut Korunacak)** |
| **DAG Tabanlı Plan Çizelgeleyici** | ✅ | ❌ | ❌ | ⚠️ | ❌ | ❌ | ❌ | ❌ | ❌ | **✅ (Mevcut Korunacak)** |
| **Salt-Okunur Plan Eleştirmeni (Antigravity)** | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | **✅ (Mevcut Korunacak)** |
| **Ayrık İnsan Onayı ve Yayınlama Sınırı** | ✅ | ❌ | ❌ | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | **✅ (Mevcut Korunacak)** |
| **Dayanıklı PTY / Arka Plan Oturumu** | ⚠️ | ✅ | ✅ | ❌ | ✅ | ❌ | ❌ | ❌ | ❌ | **✅ (M2-M4 Hedefi)** |
| **Token Bütçeleme ve Kota Takibi** | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ | ❌ | ✅ | ❌ | **✅ (M3 Hedefi)** |
| **Kriptografik Çalıştırma Makbuzu** | ⚠️ (Parmak izi var) | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ | **✅ (M4 Hedefi)** |
| **Yerel Doküman ve Proje RAG/Bilgi Bankası** | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | **✅ (M5 Hedefi - İsteğe Bağlı)** |
| **Çoklu Cihaz / Mobil Bildirim** | ⚠️ (Telegram var) | ✅ | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ | ❌ | **✅ (Mevcut Telegram + D-Bus)** |
| **Lisans Tipi** | Özel / Temiz | AGPL-3.0 | ELv2 | MIT | Apache-2.0 | MIT | MIT | GPL-3.0 | MIT | **Temiz / Uyarıcı Lisans Kontrolü** |
