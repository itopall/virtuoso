# Virtuoso Masaüstü ve Referans Projeler Özellik Matrisi

- **Tarih:** 2026-11-04
- **Durum:** M0 Değerlendirmesi Tamamlandı (Rework Revizyonu)
- **Bağlantılı Issue:** https://github.com/itopall/virtuoso/issues/1

Bu belge, Virtuoso'nun mevcut yeteneklerini ve hedeflenen masaüstü orkestrasyon sistemi doğrultusunda incelenen 8 açık kaynak referans projeyi (Vicoa, Paradev, Paperclip, Herdr, Happy, Codewhale, OpenHuman, AnythingLLM) kapsamlı şekilde karşılaştırmaktadır. Her projenin lisansı ve depo bağlantıları doğrudan kaynak dosyalarıyla kanıtlanmıştır.

---

## 1. Referans Projelerin Detaylı Analizi

### 1.1. Vicoa (`vicoa-ai/vicoa`)
- **Açıklama:** Masaüstü, mobil ve VPS üzerinden kodlama ajanları takımını yöneten yapay zekâ IDE'si.
- **Depo:** [vicoa-ai/vicoa](https://github.com/vicoa-ai/vicoa)
- **Lisans Kanıtı:** GNU Affero General Public License v3.0 ([`LICENSE`](https://github.com/vicoa-ai/vicoa/blob/main/LICENSE))
- **Diller:** Python, TypeScript, React

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Çoklu ajan yürütme motoru (Codex CLI, Claude Code CLI).
   - Salt okunur Antigravity plan eleştirmeni.
   - Sınırlandırılmış çalışma alanı izinleri (`read-only`, `workspace-write`).
   - Görev durum makinesi ve doğrulama parmak izi denetimleri.
2. **Virtuoso'da Eksik Olanlar:**
   - Linux yerel masaüstü penceresi ve sistem tepsisi (system tray) kabuğu.
   - Oturum yeniden bağlanma (reconnect) ve kopan bağlantı toleransı.
   - Masaüstü / mobil bildirim entegrasyonu (libnotify / D-Bus).
   - Anlık ajan çıktıları için birleşik SSE veri akışı.
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - **KOD DÜZEYİNDE BİRLEŞTİRME YAPILAMAZ.** AGPL-3.0 güçlü copyleft hükümlerine ve ağ üzerinden etkileşim şartına (Madde 13) sahiptir. Kodun Virtuoso'ya doğrudan kopyalanması, Virtuoso çekirdeğinin bağımsız lisanslama sınırlarını bağlayıcı hale getirecektir. Bu nedenle doğrudan kod aktarımı yapılmayacak; yalnızca genel UX tasarım desenleri ve durum bildirim akışları temiz oda (clean-room) yaklaşımıyla incelenecektir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - PySide6 masaüstü kabuğu ve pencere yöneticisi.
   - Unix Domain Socket üzerinden yerel olay ve log akış protokolü.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* AGPL-3.0 copyleft yükümlülükleri.
   - *Güvenlik:* Çoklu cihaz/mobil senkronizasyonunda uçtan uca şifreleme ve yetkilendirme açıkları riski.
   - *Performans:* Aşırı soket/olay trafiğinin yerel sistem kaynaklarını tüketmesi.

---

### 1.2. Paradev (`ParadevAI/Paradev` — eski adıyla Superset)
- **Açıklama:** 100+ kodlama ajanını paralel orkestre eden ajan IDE'si.
- **Depo:** [ParadevAI/Paradev](https://github.com/ParadevAI/Paradev)
- **Lisans Kanıtı:** Elastic License 2.0 — ELv2 ([`LICENSE.md`](https://github.com/ParadevAI/Paradev/blob/main/LICENSE.md)) *(Not: Kaynak kod erişilebilirdir ancak ticari yönetilen servis / barındırma kısıtlamaları içerir; OSI onaylı bir açık kaynak lisansı değildir)*.
- **Diller:** TypeScript, Electron

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Görev başına Git worktree izolasyonu (`virtuoso/vcs/worktree.py`).
   - Görev snapshot'ları ve SHA-256 doğrulama parmak izleri.
   - Paralel görev yürütme ve bağımlılık tabanlı DAG çizelgeleyici (`virtuoso/core/supervisor.py`).
2. **Virtuoso'da Eksik Olanlar:**
   - Görev başına yan yana (split-view) terminal pencereleri (PTY).
   - İnteraktif masaüstü git diff ve görsel dosya karşılaştırma arayüzü.
   - Canlı geliştirici önizleme (web dev preview) paneli.
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - **KOD DÜZEYİNDE BİRLEŞTİRME KESİNLİKLE YAPILAMAZ.** Elastic License 2.0 (ELv2) üçüncü taraflara yönetilen hizmet olarak sunulmayı ve lisans anahtarı mekanizmalarına müdahaleyi kısıtlar. Virtuoso'nun tamamen özgür ve bağımsız dağıtımına halel getirmemesi için hiçbir Paradev kaynak kodu depoya taşınamaz. Yalnızca paralel worktree UI düzeni ve split-view kavramsal fikirleri referans alınacaktır.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - PySide6 `QTreeView` ve `QPlainTextEdit` tabanlı görsel diff bileşeni.
   - Bağımsız yerel PTY süreç yöneticisi.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* ELv2 tescil ve ticari kullanım kısıtlamaları.
   - *Güvenlik:* Çoklu terminal oturumlarının kontrolsüz yerel kabuk yetkisi oluşturması.
   - *Performans:* 100+ worktree eş zamanlı açıldığında disk I/O ve dosya tanıtıcı (file descriptor) tükenmesi.

---

### 1.3. Paperclip (`paperclipai/paperclip`)
- **Açıklama:** İş yerinde çoklu ajanları yönetmek için açık kaynak kurumsal orkestrasyon aracı.
- **Depo:** [paperclipai/paperclip](https://github.com/paperclipai/paperclip)
- **Lisans Kanıtı:** MIT License ([`LICENSE`](https://github.com/paperclipai/paperclip/blob/main/LICENSE))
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
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - MIT lisansı geniş izinler sağlar; ancak kod doğrudan kopyalandığında orijinal telif hakkı ve lisans bildirimlerinin korunması şarttır. Proje dilleri farklı olduğu için (TypeScript -> Python) kod kopyalamak yerine, Paperclip'in bütçeleme ve kota veri şemaları incelenerek Virtuoso tiplerine uyumlu temiz bir Python implementasyonu yazılacaktır.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - `virtuoso/core/project_policy.py` içerisine entegre edilecek yerel kota ve harcama doğrulayıcısı.
   - Ajan CLI çıktılarından token kullanımının ayıklanması; eksik veya şüpheli verilerde "Bilinmiyor" durumunun açıkça işaretlenmesi.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Telif hakkı ve bildirim gereksinimleri geçerlidir).
   - *Güvenlik:* Sağlayıcıların token metriklerinin manipüle edilmesi sonucu bütçe delinmesi riski.

---

### 1.4. Herdr (`herdrdev/herdr`)
- **Açıklama:** Kodlama ajanlarının çalıştığı dayanıklı çalışma zamanı (durable runtime).
- **Depo:** [herdrdev/herdr](https://github.com/herdrdev/herdr)
- **Lisans Kanıtı:** Apache License 2.0 ([`LICENSE`](https://github.com/herdrdev/herdr/blob/main/LICENSE) ve `Cargo.toml` `license = "Apache-2.0"`)
- **Diller:** Rust

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Temel süreç süpervizörü (`TaskSupervisor`), kiralama (lease) ve tekil sahiplik garantisi.
   - Süreç çökme tespiti ve PID takibi (`ProcessRunner`).
2. **Virtuoso'da Eksik Olanlar:**
   - Dayanıklı PTY oturum yönetimi (Masaüstü arayüzü kapansa dahi arka planda devam eden PTY oturumları).
   - Ajan oturumlarına soket üzerinden kopmadan bağlanabilme ve oturumu geri alabilme (reattach).
   - Çoklu ana makine süreç görünürlüğü.
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - Apache-2.0 lisansı serbest dağıtım ve kod entegrasyonuna izin verir; kod kullanımını kategorik olarak yasaklamaz. Kod entegrasyonu veya doğrudan uyarlaması durumunda telif hakkı atfı, `NOTICE` dosyası gereksinimleri, lisans metninin korunması ve Madde 3 patent hükümleri geçerlidir. Bununla birlikte dil farklılığı nedeniyle (Rust -> Python) Rust kod tabanı doğrudan kopyalanmak yerine; Herdr'in oturum yaşam döngüsü, reattach durum makineleri ve PTY protokolü prensipleri Virtuoso'nun yerel Python mimarisine uyarlanacaktır.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - Linux `pty` kütüphanelerini kullanan Python tabanlı dayanıklı PTY yöneticisi.
   - Masaüstü arayüzü kapandığında bağımsız çalışmaya devam eden `virtuoso-daemon` mimarisi.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* Apache-2.0 (Uyumlu; telif, NOTICE ve lisans bildirim şartları geçerlidir).
   - *Güvenlik:* PTY soketlerinin yerel kullanıcı izolasyonu ihlali riski (`SO_PEERCRED` ile engellenecektir).
   - *Performans:* Açık kalan zombi PTY süreçlerinin işletim sistemi dosya tanıtıcılarını tüketmesi.

---

### 1.5. Happy (`slopus/happy`)
- **Açıklama:** Claude, Codex ve diğer abonelikleri tek uygulamada birleştiren mobil/masaüstü istemci.
- **Depo:** [slopus/happy](https://github.com/slopus/happy)
- **Lisans Kanıtı:** MIT License ([`LICENSE`](https://github.com/slopus/happy/blob/main/LICENSE))
- **Diller:** Swift, TypeScript

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Yerel kurulu abonelik ve CLI oturumlarını (`claude`, `codex`) kullanabilme.
   - API anahtarı zorunluluğu olmadan yerel kimlik bilgileriyle çalışma.
   - Telegram üzerinden uzaktan insan onayı ve bildirim kanalı (`virtuoso/gateways/telegram.py`).
2. **Virtuoso'da Eksik Olanlar:**
   - Hızlı oturum devri (session handoff) mimarisi.
   - Yerel masaüstü anlık bildirim kuyruğu (push notification dispatcher).
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - MIT lisanslıdır. Swift/TS kod tabanı Virtuoso Python ekosistemiyle uyuşmadığından doğrudan kod entegrasyonu yapılmayacak; bildirim modelleri referans alınarak yerel D-Bus modülü geliştirilecektir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - Linux D-Bus ve `notify-send` / `libnotify` tabanlı masaüstü bildirim entegrasyonu.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Bildirim ve telif şartları geçerlidir).
   - *Güvenlik:* Kimlik ve oturum tokenlarının harici ağa sızma riski; Virtuoso'da veriler kesinlikle yerelde kalacaktır.

---

### 1.6. Codewhale (`codewhale-hq/Codewhale`)
- **Açıklama:** Rust ile yazılmış, terminal tabanlı açık uçlu ajan çalışma zamanı.
- **Depo:** [codewhale-hq/Codewhale](https://github.com/codewhale-hq/Codewhale)
- **Lisans Kanıtı:** MIT License ([`LICENSE`](https://github.com/codewhale-hq/Codewhale/blob/main/LICENSE))
- **Diller:** Rust

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Değiştirilemez yürütme snapshot'ları ve SHA-256 doğrulama parmak izleri.
   - Tip korumalı modeller ve katı durum geçişleri (`virtuoso/core/models.py`).
   - Denetim outbox günlüğü.
2. **Virtuoso'da Eksik Olanlar:**
   - Her ajan çalıştırması için kriptografik yürütme makbuzu (execution receipt).
   - Ajan çalıştırma öncesi ayrıntılı sistem ve çevre ön kontrol (preflight diagnostic) motoru.
   - Katı işletim sistemi düzeyinde sandbox profilleri.
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - MIT lisanslıdır. Ön kontrol veri şeması ve kriptografik hashleme algoritmaları incelenerek Virtuoso Python yapısına uyarlanabilir; kopyalanan her bileşende orijinal lisans atfı korunmalıdır.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - `virtuoso/pilot_operations.py` ve `virtuoso/core/observability.py` içerisine HMAC/SHA-256 imzalı makbuz oluşturma yeteneği.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Uyumlu).
   - *Güvenlik:* İmzalı makbuz anahtarlarının dosya sisteminde güvenli saklanması.
   - *Performans:* Yoğun hashleme işlemlerinin dosya I/O süresini uzatmaması.

---

### 1.7. OpenHuman (`tinyhumansai/openhuman`)
- **Açıklama:** Düşük kaynaklı VPS üzerinde yüzlerce ajanı koşturabilen hafif ajan altyapısı.
- **Depo:** [tinyhumansai/openhuman](https://github.com/tinyhumansai/openhuman)
- **Lisans Kanıtı:** GNU General Public License v3.0 ([`LICENSE`](https://github.com/tinyhumansai/openhuman/blob/main/LICENSE))
- **Diller:** Rust

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Bounded worktree'ler ve deterministik durum makineleri.
   - Başarısızlıkta yeniden deneme ve yeniden çalışma (retry/rework) döngüleri.
2. **Virtuoso'da Eksik Olanlar:**
   - Token bütçeli bağlam budaması (context pruning / compression).
   - Ajan istemleri (prompt) için dinamik bellek optimizasyonu.
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - **KOD DÜZEYİNDE BİRLEŞTİRME KESİNLİKLE YAPILAMAZ.** GPL-3.0 katı copyleft içerir ve türev eserlerin tamamının GPL-3.0 altında yayımlanmasını zorunlu kılar. Virtuoso'ya doğrudan kaynak kod eklenemez. Yalnızca bağlam optimizasyonu kavramsal yaklaşımları incelenip temiz oda yöntemiyle bağımsız algoritmalar tasarlanacaktır. Upstream pazarlama iddiaları ("500 ajan $10 VPS") bağımsız ampirik test olmaksızın doğrulanmış kabul edilmez.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - `virtuoso/planners/` içinde bağımsız bağlam bütçeleme ve sadeleştirme algoritmaları.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* GPL-3.0 copyleft hükümleri.
   - *Güvenlik:* Aşırı bağlam budamanın güvenlik ve test talimatlarını istemden düşürmesi riski.

---

### 1.8. AnythingLLM (`Mintplex-Labs/anything-llm`)
- **Açıklama:** Yerel öncelikli, dokümanlarla sohbet ve RAG sağlayan hepsi bir arada yapay zekâ uygulaması.
- **Depo:** [Mintplex-Labs/anything-llm](https://github.com/Mintplex-Labs/anything-llm)
- **Lisans Kanıtı:** MIT License ([`LICENSE`](https://github.com/Mintplex-Labs/anything-llm/blob/master/LICENSE))
- **Diller:** JavaScript, Node.js, Electron

1. **Virtuoso'da Zaten Mevcut Olanlar:**
   - Yerel öncelikli (local-first) çalışma felsefesi.
   - Proje konfigürasyonları ve ayrık çalışma alanları.
2. **Virtuoso'da Eksik Olanlar:**
   - Aranabilir proje bilgi tabanı (searchable knowledge base).
   - Doküman indeksleme (PDF, Markdown, kod deposu) ve RAG altyapısı.
3. **Doğrudan Entegre Edilebilecekler ve Lisans Uyumluluğu:**
   - MIT lisanslıdır. AnythingLLM devasa bir Electron/Node.js projesidir; Virtuoso'ya doğrudan kod aktarmak mimari ve teknolojik uyumsuzluk yaratır. Yalnızca metin parçalama (chunking) mantığı referans alınacak, Virtuoso için hafif yerel çözümler geliştirilecektir.
4. **Kendi Mimarimizle Geliştirilecekler:**
   - Harici ağır servisler gerektirmeyen, Python standard kütüphanesi veya hafif `sqlite-vec` tabanlı yerel doküman indeksleme.
5. **Lisans, Güvenlik, Performans ve Bakım Riskleri:**
   - *Lisans:* MIT (Uyumlu).
   - *Güvenlik:* İndekslenen dosyalardan gizli API anahtarlarının veya hassas `.env` içeriklerinin ajan istemine sızması.
   - *Performans:* Büyük depolarda arka plan indekslemenin diski kilitlemesi.

---

## 2. Genel Özellik ve Lisans Karşılaştırma Matrisi

| Referans Proje | Repo / Lisans Kanıtı | Lisans Türü | Lisans Uyumluluk / Entegrasyon Politikası | Linux Masaüstü Kabuğu | Görev İzolasyonu | DAG Çizelgeleyici | Salt-Okunur Critic | Ayrık Onay / Yayınlama | Dayanıklı PTY | Token Bütçeleme |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Virtuoso (Mevcut)** | `itopall/virtuoso` | Özel / Temiz | — | ❌ | ✅ Worktree | ✅ | ✅ Antigravity | ✅ Kesin Ayrık | ⚠️ Basit | ❌ |
| **Vicoa** | [`vicoa-ai/vicoa`](https://github.com/vicoa-ai/vicoa) | AGPL-3.0 | **Kod Alınamaz**: AGPL-3.0 copyleft hükümleri nedeniyle sıfır kod kopyalama; yalnızca UX kalıpları referans alınır. | ✅ | ⚠️ | ❌ | ❌ | ❌ | ✅ | ❌ |
| **Paradev** | [`ParadevAI/Paradev`](https://github.com/ParadevAI/Paradev) | ELv2 (Elastic License 2.0) | **Kod Alınamaz**: Ticari barındırma kısıtlamalı, OSI-onaylı değil; yasal risk nedeniyle sıfır kod kopyalama. | ✅ | ✅ | ❌ | ❌ | ❌ | ✅ | ❌ |
| **Paperclip** | [`paperclipai/paperclip`](https://github.com/paperclipai/paperclip) | MIT | **Şema Uyarlanabilir**: Orijinal telif ve lisans bildirimleri korunarak bütçe modelleri Python'a uyarlanabilir. | ❌ | ❌ | ⚠️ | ❌ | ✅ | ❌ | ✅ |
| **Herdr** | [`herdrdev/herdr`](https://github.com/herdrdev/herdr) | Apache-2.0 | **Uyumlu / Şema Uyarlanabilir**: Apache-2.0 kod kullanımını yasaklamaz; telif atfı, NOTICE ve patent şartları korunarak mimari modeller Python'a uyarlanır. | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ |
| **Happy** | [`slopus/happy`](https://github.com/slopus/happy) | MIT | **Fikir Referansı**: MIT bildirimleri korunarak D-Bus bildirim mantığı geliştirilir. | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| **Codewhale** | [`codewhale-hq/Codewhale`](https://github.com/codewhale-hq/Codewhale) | MIT | **Algoritma Uyarlanabilir**: Makbuz formatı ve ön kontrol algoritmaları bildirim atfı ile Python'a aktarılabilir. | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| **OpenHuman** | [`tinyhumansai/openhuman`](https://github.com/tinyhumansai/openhuman) | GPL-3.0 | **Kod Alınamaz**: Katı GPL-3.0 copyleft nedeniyle sıfır kod kopyalama; bağlam algoritmaları sıfırdan yazılır. | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| **AnythingLLM** | [`Mintplex-Labs/anything-llm`](https://github.com/Mintplex-Labs/anything-llm) | MIT | **Fikir Referansı**: SQLite/RAG mantığı hafif yerel Python motoru olarak sıfırdan tasarlanır. | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| **Hedef (Virtuoso Masaüstü)** | `itopall/virtuoso` | Özel / Temiz | **Sıkı Lisans Hijyeni**: Copyleft ve kısıtlayıcı lisanslardan bağımsız, temiz oda geliştirme yaklaşımı. | **✅ PySide6** | **✅ Korunacak** | **✅ Korunacak** | **✅ Korunacak** | **✅ Korunacak** | **✅ M2-M4** | **✅ M3** |
