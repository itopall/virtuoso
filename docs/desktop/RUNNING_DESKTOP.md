# Virtuoso Desktop [M1a / M1b / M2] Çalıştırma ve Kurulum Kılavuzu

Bu belge, Ubuntu / Linux ortamında `virtuoso-desktop` uygulamasının temiz kurulumunu, görsel operasyon katmanını (DAG), ajan oturumlarını, izole Git worktree yönetimini, PR inceleme panelini, arka plan daemon/gateway bağlantısını ve test adımlarını açıklar.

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

### 2a. Kullanıcı düzeyinde kurulum (V1, önerilen)

`scripts/install_desktop_user.py` root gerektirmez ve her şeyi kullanıcının ev dizinine kurar:

| Yol | İçerik |
|---|---|
| `~/.local/share/virtuoso/releases/<commit>/` | `git archive` ile alınmış uygulama + sürüme özel venv (bağımlılıklar `requirements-ci.txt` kısıtıyla, CI'ın test ettiği sabit sürümlerle kurulur) |
| `~/.local/share/virtuoso/current`, `previous` | Etkin ve bir önceki sürüm (atomik symlink) |
| `~/.local/share/virtuoso/backups/` | Her kurulum/yükseltme/geri almadan önce projeler arşivi + SHA-256 manifesti |
| `~/.config/virtuoso/virtuoso.env` | `0600`; ilk kurulumda bir kez yazılır, sonra asla üzerine yazılmaz |
| `~/.config/systemd/user/virtuoso.service` | Supervisor + Web (`run_pilot_service.py`), `UMask=0077` |
| `~/.local/share/applications/virtuoso-desktop.desktop` | Uygulama menüsü girdisi |

```bash
sudo apt-get install -y python3-venv git libxcb-cursor0 libegl1 bubblewrap
python3 scripts/install_desktop_user.py check
# İlk kurulum; mevcut veri kökü yerinde kullanılır (taşınmaz, kopyalanmaz).
# Varsayılan: Unix socket (yalnız kurulumu yapan kullanıcı operatördür):
python3 scripts/install_desktop_user.py install --projects-root /path/to/projects --enable --start
# Tarayıcıdan Web arayüzü gerekiyorsa (kimlik doğrulamasız loopback TCP, açıkça seçilir):
python3 scripts/install_desktop_user.py install --projects-root /path/to/projects --web --port 8000 --enable --start
# Mevcut bir TCP kurulumunu Unix socket'e geçirme:
python3 scripts/install_desktop_user.py migrate-to-unix
# Yükseltme (yeni commit'e geçtikten sonra), geri alma, kaldırma:
python3 scripts/install_desktop_user.py install --start
python3 scripts/install_desktop_user.py rollback --start
python3 scripts/install_desktop_user.py uninstall --yes
```

- Veri güvenliği: kurulum projeler kökünü arşivler ve hash'ler, sürüm değişiminden sonra yeniden hash'ler; herhangi bir fark varsa servis başlatılmadan durur ve `current` eski sürüme döner. `uninstall` yalnızca kurulu kodu, unit'i ve başlatıcıyı siler; projeler, yedekler ve env dosyası kalır.
- Ajan CLI'ları (`claude`, `codex`, `agy`) kurulum anındaki `PATH`'ten bulunur ve env dosyasına `PATH` / `VIRTUOSO_AGENT_PATH` olarak yazılır. CLI'ları sonradan başka yere kurarsanız env dosyasını elle güncelleyin.
- Ajan politikası tabanı: masaüstü kurulum birimi ve yeni oluşturulan `virtuoso.env` dosyası `VIRTUOSO_AGENT_POLICY_BASELINE=desktop` değerini ayarlar; böylece `VIRTUOSO_AGENT_CONFIG` ile verilen harici ajan yapılandırmaları sürümle gelen değişmez `config/agents.json` üst sınırına göre doğrulanır (ör. `fallback`/`fallback_on` daraltma geçer, yetki genişletme veya `executable` değiştirme fail-closed reddedilir). `systemd` biriminde `EnvironmentFile=` satırı `Environment=` ile tanımlanan değeri ezer; bu nedenle `~/.config/virtuoso/virtuoso.env` içine açıkça yazılan bir `VIRTUOSO_AGENT_POLICY_BASELINE` değeri birim varsayılanının önüne geçer. Kurulum `VIRTUOSO_DEPLOYMENT_PROFILE=desktop` değerini de ayarlar; pilot sözleşmesindeki `agent_policy_baseline` kontrolü bu profilde FAIL yerine WARN verir (ADR 0032). Eski bir env dosyasında bu iki anahtar yoksa kurulum yalnızca eksik olanları dosyanın sonuna ekler, var olan değerleri değiştirmez; böylece `pilot_preflight` servisin kullandığı değeri ölçer.
- Eski quarantine kaydı: olayı teslim edilmiş, kaynağı ortadan kalkmış artifact dışı bir runtime issue, `scripts/resolve_runtime_issue.py <issue_id> --reason "…"` veya `POST /issues/{issue_id}/resolve` ile çözüldü olarak işaretlenir. Kayıt silinmez, `runtime.issue_resolved` audit olayı yazılır, sorun tekrarlarsa kayıt yeniden açılır (ADR 0033).
- Kontrol API'si bağlantısı (ADR 0034):
  - **Varsayılan, Unix socket:** Servis `$XDG_RUNTIME_DIR/virtuoso/control.sock` üzerinde dinler (`RuntimeDirectory=virtuoso`, `0700`; soket `0660`). Çekirdek her bağlantının UID'sini `SO_PEERCRED` ile verir; yalnız `VIRTUOSO_WEB_ALLOWED_UIDS` içindeki kurulumu yapan kullanıcı operatördür. Masaüstü kısayolu `--socket` ile açılır. Servis, operatör ve etkileşimli ajanlar aynı UID'yi paylaştığı için `VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR=true` yazılır; bu yalnız tek operatörlü bir masaüstü makine için kabul edilir. Çok kullanıcılı makinede ayrı bir servis kullanıcısı gerekir.
  - **`--web` ile TCP:** Tarayıcı Unix socket kullanamadığı için Web arayüzü yalnız bu modda çalışır. Servis `127.0.0.1` üzerinde kimlik doğrulamasız TCP modunda çalışır; Host/Origin koruması diğer web sitelerini engeller, ancak aynı makinedeki herhangi bir yerel süreç API'yi çağırabilir. Servis aynı anda tek modda çalışır.
  - **Mevcut TCP kurulumları** env dosyası üzerine yazılmadığı için olduğu gibi çalışmaya devam eder; `install` ve `check` bir uyarı gösterir. `migrate-to-unix` önce yeni ayarların kurulu sürümde yüklendiğini doğrular, env dosyasının kopyasını `~/.config/virtuoso/virtuoso.env.tcp-<zaman>` olarak saklar (`0600`), yalnız bağlantı anahtarlarını değiştirir, unit'i ve kısayolu yeniler, servisi yeniden başlatıp soket üzerinden sağlık kontrolü yapar. Bir adım başarısız olursa TCP env dosyası ve kısayol geri yüklenir ve servis yeniden başlatılır. Elle geri dönmek için: servisi durdurun, saklanan kopyayı `virtuoso.env` üzerine koyun ve `install --start` çalıştırın.
- Aynı veri köküne karşı geliştirici sunucusunu (`./start_system.sh`) ve kurulu servisi aynı anda çalıştırmayın.
- Sorun giderme: `systemctl --user status virtuoso`, `journalctl --user -u virtuoso`.

### 2b. Geliştirici kurulumu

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

## 4. Kullanım ve Temel Operatör Akışları

Virtuoso Desktop M2 ile arayüz operatörün tüm ihtiyaçlarını karşılayan tek merkezli bir operasyon ekranına dönüştürülmüştür:

1. **Projeler ve Görev Listesi (Sol Panel):**
   - Sol taraftaki ağaç görünümünde projeler ve projeye ait görevler listelenir.
   - Durum ikonları:
     - `[✓]` Tamamlanmış (Completed / Accepted)
     - `[!]` İnceleme Bekleyen (Review Pending / Succeeded)
     - `[>]` Çalışmakta olan (Running)
     - `[-]` Sırada / Engellenmiş (Queued / Blocked)
2. **Sekmeli Çoklu Operatör Görünümü (Orta Panel):**
   - **Sekme 1 — Görsel DAG (M1b):** PySide6 / Qt Graphics View üzerinde görev bağımlılıkları yönlü eğriler ve düğümlerle deterministik katmanlarda çizilir. Düğüme tıklandığında görev ağacı, görev detayı ve log paneli anında o göreve odaklanır.
   - **Sekme 2 — Ajan Oturumları (SessionsPanel, M2):** Codex, Claude, Antigravity vb. ajanların canlı ve sonlanmış oturumlarını listeler. Ajan adı, durum (`● AKTİF`, `✓ Başarılı`, `✕ Hata`), deneme (attempt), Run ID, zamanlar, bağlı workspace ve ConservativeContextRedactor ile sansürlenmiş son log/hata özetini gösterir. `➔ Göreve Git` butonu veya çift tıklama ile doğrudan göreve geçilir.
   - **Sekme 3 — Worktree Yönetimi (WorktreePanel, M2):** İzole Git worktree çalışma alanlarını listeler. Repository, branch, base revision, generation, clean/dirty durumu ve dizin yolu gösterilir. Salt okunur güvenlik sınırı korunur (shell komutu oluşturulmaz/çalıştırılmaz, worktree'ler otomatik silinmez).
   - **Sekme 4 — PR İnceleme Paneli (PRReviewPanel, M2):** GitHub Pull Request kayıtları ve kanonik operatör/advisory review geçmişini listeler. GitHub entegrasyonu yoksa açıkça *"Bağlanılamadı / Çevrimdışı"* durumu sunulur; sahte PR verisi üretilmez. İnceleme kararları (`Kabul`, `Rework`, `Red`), gerekçeler ve doğrulama özetleri şeffafça izlenir. UI'dan otomatik merge/publish yapılmaz.
3. **Görev Detayı, Canlı Ajan Oturumu ve Geçiş Kısayolları (Sağ Panel):**
   - Görev seçildiğinde durum, canlı ajan (`codex`, `claude`, vb.), attempt, aktif Run ID, başlangıç/bitiş zamanları, çalışma alanı (worktree) ve hata özeti gösterilir.
   - **Geçiş Kısayolları:** `[📊 DAG]`, `[🤖 Oturum]`, `[📁 Worktree]`, `[🔀 PR & Review]` butonları ile seçili görevin ilgili sekmedeki kaydına anında odaklanılır.
   - **İnceleme ve Karar Verme:**
     - Görev `REVIEW_PENDING` durumundayken `Accept Task`, `Request Rework` (zorunlu gerekçe formu) ve `Reject Task` aksiyonları aktiftir.
     - **Publish Modal (Korumalı Yayınlama):** Ayrı ve korumalı modal pencere açar. Preflight kontrolü yapılmadan ve operatör onay kutusu işaretlenmeden yayınlama yapılamaz.
4. **Görev ve Ajan Logları (Alt Panel):**
   - Seçili görevin attempt logları formatlanmış ve `ConservativeContextRedactor` ile hassas verilerden arındırılmış (redacted) olarak gösterilir.
   - **Tail Seçici:** 100, 500, 1000, 2000 veya 5000 satır sınırı seçilebilir.
   - **Akış Filtresi:** Tümü / Yalnızca STDOUT / Yalnızca STDERR ayrımı yapılabilir.
   - **Canlı Filtreleme & Auto-scroll:** Metin arama kutusu ve otomatik aşağı kaydırma seçeneği mevcuttur.
   - **Bağlantı Dayanıklılığı:** Daemon bağlantısı kesildiğinde log tamponu korunur; yeniden bağlanıldığında log akışı sürer.

> [!IMPORTANT]
> **Kapsam Dışı Beyanı ve Güvenlik Bariyerleri:**
> 1. Gerçek PTY (pseudo-terminal) ve terminal komut çalıştırma yetkisi ilk aşamada **kapsam dışıdır**. Arayüzde *"● Salt Okunur İzleme (Gerçek PTY kapsam dışıdır)"* uyarısı açıkça gösterilir.
> 2. Masaüstü istemcisinden asla doğrudan Git `merge`, `publish` veya `deploy` tetiklenmez. Token'lar loglara ve arayüze sızdırılmaz.

---

## 5. Test ve Doğrulama

Masaüstü istemcisi, gateway uçları ve UI smoke testlerini çalıştırmak için:

```bash
# Tüm masaüstü testleri (M1b ve M2 operatör panelleri, filtreler, navigasyon, backend yetkilendirme):
python3 -m unittest discover -s tests -p "test_desktop*.py"

# Fixture verisi ile UI smoke ve ilk çizim ölçümü:
python3 scripts/benchmark_desktop.py

# Gerçek Ubuntu masaüstü (X11 / Wayland veya offscreen) canlı E2E doğrulama betiği:
python3 scripts/test_live_desktop_ubuntu.py [--offscreen]

# Tam depo test paketini çalıştırmak için:
python3 -m unittest discover -s tests -p "test_*.py"
```
