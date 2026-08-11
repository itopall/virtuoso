# Teknik Sistem Özeti

> Bu belge refactor öncesi repository durumunun tarihsel analizidir. Güncel
> mimari ve extension contract’ları için `ARCHITECTURE.md` dosyasına bakın.

İnceleme salt-okunur yapıldı; hiçbir dosya değiştirilmedi. Python dosyaları AST ile, `start_system.sh` ise `bash -n` ile sözdizimsel olarak doğrulandı.

En kritik sonuçlar:

- Sistem, Web ve Telegram üzerinden görev üretip bunları Claude Code, Antigravity veya Codex CLI’a yönlendiren erken aşama bir orkestratör prototipidir.
- Aktif koordinasyon belleği kökteki `.ai/` değil, `projects/<project>/.ai/` dizinleridir.
- `.ai/` şu haliyle gerçek bir single source of truth değildir. Çoğu dosya runtime tarafından okunmamakta; task durumu, kod durumu ve Git durumu arasında bağ bulunmamaktadır.
- Agent yürütme komutlarının üçü de bu makinedeki kurulu CLI sürümleriyle uyumsuz görünmektedir.
- Eşzamanlı agent güvenliği, locking, task ownership, branch/worktree izolasyonu veya crash recovery yoktur.
- Repository’de henüz hiçbir Git commit yoktur; tüm sistem untracked durumdadır.
- Test, dependency manifest, CI, aktif Git hook veya resmi config şeması bulunmamaktadır.

---

## 1. Repository haritası

```text
/home/vest/virtuoso
├── orchestrator.py
│   └── Bellek yöneticisi, agent adapter'ları, registry, fallback ve Git commit
├── server.py
│   └── FastAPI Web dashboard ve görev/dosya yükleme gateway'i
├── telegram_bot.py
│   └── Telegram komutları, görev üretimi ve orkestratör tetikleme
├── start_system.sh
│   └── Bağımlılık kurulumu, Web ve Telegram süreçlerini başlatma
├── .gitattributes
│   └── Python/Markdown/JSONL dosyaları için LF normalizasyonu
├── .ai/
│   ├── assets/                 → Boş
│   └── tasks/                  → Boş
│   # Kök .ai eksik; CONTEXT, log, handoff, decisions yok
├── .agents/                    → Boş
├── .codex/                     → Boş
└── projects/
    ├── esp32-ile-rfid-takip/
    │   └── .ai/
    │       ├── CONTEXT.md
    │       ├── conventions.md
    │       ├── handoff.md
    │       ├── log.jsonl
    │       ├── assets/         → Boş
    │       ├── decisions/      → Boş
    │       └── tasks/
    │           └── task_20260811_210715.md
    └── hikaye-anlatici-bir-mobil/
        └── .ai/
            ├── CONTEXT.md
            ├── conventions.md
            ├── handoff.md
            ├── log.jsonl
            ├── assets/         → Boş
            ├── decisions/      → Boş
            └── tasks/
                ├── task_20260811_211559.md
                └── task_20260811_211817.md
```

Hariç tutulanlar:

- `__pycache__/`: Üretilmiş Python bytecode’u.
- `.git/hooks/*.sample`: Git’in varsayılan, aktif olmayan hook örnekleri.
- `node_modules`, build, dist, coverage: Repository’de yok.

`AGENTS.md` veya eşdeğer repository-level agent talimatı bulunmuyor.

---

## 2. Sistemin amacı

### Ana amaç

Bir kullanıcı isteğini proje-başına bir task dosyasına dönüştürmek, seçilen coding agent CLI’ını çalıştırmak ve agent koordinasyon bilgisini `.ai/` altında saklamak.

### Çözdüğü problem

Amaçlanan problem, farklı agent’ların aynı proje üzerinde kalıcı bağlam, görev ve handoff verisi paylaşabilmesidir. Ancak mevcut implementasyon çakışmasız paralel çalışmayı henüz sağlamıyor; yalnız ortak bir filesystem yerleşimi sunuyor.

### Ana consumer’lar

- Web dashboard kullanan insan operatör.
- Telegram üzerinden görev gönderen tek yetkili kullanıcı.
- `orchestrator.py` CLI’ını doğrudan çağıran yerel kullanıcı/automation.
- Claude Code, Antigravity ve Codex CLI süreçleri.

### Agent’ların rolü

Task dosyası yolu adapter tarafından dış CLI’a geçirilir. Agent’ın proje kodunu üretmesi/değiştirmesi beklenir. Agent’ın `.ai/CONTEXT.md`, `conventions.md` veya `handoff.md` okuması kod tarafından zorunlu tutulmaz.

### Script’lerin rolü

- Web/Telegram: Task producer ve giriş katmanı.
- Orchestrator: Agent seçimi, çalıştırma, fallback, log/handoff ve Git.
- Shell launcher: Bağımlılık kurulumu ve süreç başlatma.

### Git’in rolü

Agent işi başarılı olduğunda veya Claude kotası dolduğunda proje `.ai/` dizinini stage edip commit etmeye çalışır. Kod değişikliklerini stage etmez.

### `.ai/` rolü

Proje-başına task, asset, bağlam, kurallar, handoff, karar dizini ve event log için filesystem sözleşmesidir.

---

## 3. Çalışma akışları

### 3.1 Web akışı

```text
HTTP GET /
  ↓
projects/ altındaki dizinleri listele
  ↓
Her proje için MemoryManager oluştur
  ↓
Eksik .ai yapısını yazma yan etkisiyle tamamla

HTTP POST /upload
  ↓
Var olan projeyi doğrula veya description'dan slug üret
  ↓
projects/<slug>/.ai yapısını oluştur
  ↓
Opsiyonel dosyayı .ai/assets/ altına yaz
  ↓
.ai/tasks/task_<timestamp>.md oluştur
  ↓
Agent adını doğrula
  ↓
orchestrator.py sürecini Popen ile başlat
  ↓
HTTP SUCCESS döndür
```

Kaynak: [server.py](/home/vest/virtuoso/server.py:202).

Önemli ayrıntılar:

- Agent doğrulaması task ve asset yazıldıktan sonra yapılır.
- HTTP başarı cevabı agent’ın başarılı olduğu anlamına gelmez; yalnız child process başlatıldığı anlamına gelir.
- Child process sonucu takip edilmez.

### 3.2 Telegram akışı

```text
Telegram mesajı
  ↓
ALLOWED_USER_ID kontrolü
  ↓
CURRENT_PROJECT varsa onu kullan; yoksa caption'dan slug üret
  ↓
MemoryManager ile proje .ai yapısını oluştur
  ↓
Fotoğraf/dokümanı .ai/assets/ altına indir
  ↓
Telegram'a özgü formatta task Markdown oluştur
  ↓
Agent olarak sabit biçimde claude-code seç
  ↓
orchestrator.py child process başlat
```

Kaynak: [telegram_bot.py](/home/vest/virtuoso/telegram_bot.py:138).

`CURRENT_PROJECT` yalnız process belleğindedir; restart sonrasında kaybolur.

### 3.3 Doğrudan CLI task akışı

```text
python3 orchestrator.py
  --project <path>
  --agent <key>
  --task <path>
  ↓
AgentOrchestrator
  ↓
MemoryManager(project)
  ↓
Hard-coded registry'den adapter seç
  ↓
Adapter dış CLI'ı senkron çalıştırır
  ↓
Exit/output ile quota veya başarı kararı
  ↓
Başarı: log.jsonl → handoff.md → git add/commit
Hata: stderr yazdır → işlem biter
Quota: handoff → git commit → fallback agent
```

Kaynak: [orchestrator.py](/home/vest/virtuoso/orchestrator.py:245).

Normal non-zero hata durumunda:

- `log.jsonl` güncellenmez.
- `handoff.md` güncellenmez.
- Task “failed” olarak işaretlenmez.
- Caller’a yalnız process exit’i üzerinden dolaylı sinyal gider.

### 3.4 Fallback akışı

Claude çıktısında `rate limit`/`quota` görülürse:

```text
Claude quota
  ↓
Claude adına handoff append
  ↓
.ai Git commit denemesi
  ↓
Antigravity run_task
  ↓
Antigravity başarılıysa kendi handoff/commit'i
  ↓
Dıştaki Claude run_task da success görür
  ↓
Claude adına yanlışlıkla "görev tamamlandı" handoff'u ve ikinci commit denemesi
```

Son iki adım mevcut akıştaki mantık hatasıdır.

### 3.5 Init akışı

```text
python3 orchestrator.py --init-project --project <path>
  ↓
AgentOrchestrator constructor zaten MemoryManager çalıştırır
  ↓
CLI branch içinde MemoryManager ikinci kez çağrılır
```

`--init-project` opsiyonel değerinin içeriği kullanılmaz. Örneğin değerin `new-project` olması o isimde proje yaratmaz; hedefi yalnız `--project` belirler.

---

## 4. `.ai/` ortak hafıza sistemi

Ana implementasyon: [MemoryManager](/home/vest/virtuoso/orchestrator.py:45).

| Bileşen | Amaç | Okuyan | Yazan | Güncelleme | Format / bağımlılık |
|---|---|---|---|---|---|
| `CONTEXT.md` | Proje amacı ve durumu | Yalnız Telegram `/status`; agent okuyabilir ama zorunlu değil | `MemoryManager`, sadece yoksa | Init/eksik yapı tamamlama | Markdown; project name ve yerel tarihe bağlı |
| `tasks/` | Agent görevleri | Adapter task yolunu CLI’a geçirir; orchestrator içeriği okumaz | Web ve Telegram | Her yeni istek | İki farklı Markdown şeması |
| `decisions/` | Amaçlanan karar deposu | Kimse | Yalnız dizin oluşturulur | Init | Format ve contract `BELİRSİZ` |
| `handoff.md` | Başarı/kota devir geçmişi | Repository kodunda kimse | `MemoryManager.update_handoff()` | Başarı veya quota | Append Markdown; agent, OS ve yerel saat |
| `conventions.md` | Kod/commit kuralları | Repository kodunda kimse | `MemoryManager`, sadece yoksa | Init | Markdown |
| `log.jsonl` | Başlangıç ve başarı event’leri | Repository kodunda kimse | Init ve `log_action()` | Proje init; başarılı agent | İki farklı kayıtsal şekil |
| `assets/` | Web/Telegram upload’ları | Task içindeki path üzerinden agent | Web/Telegram | Dosya upload | Serbest binary; tip/boyut şeması yok |

### Gerçek veri ile template uyuşmazlığı

Kodun güncel `CONTEXT.md` template’i “Proje Bağlamı”, amaç, tarih ve modüller bölümleri üretir. Mevcut iki proje dosyası ise daha kısa “Proje Durumu / İlk Görev” biçimindedir:

- [ESP32 CONTEXT.md](/home/vest/virtuoso/projects/esp32-ile-rfid-takip/.ai/CONTEXT.md:1)
- [Hikâye CONTEXT.md](/home/vest/virtuoso/projects/hikaye-anlatici-bir-mobil/.ai/CONTEXT.md:1)

Bu, schema/version drift bulunduğunu gösterir. Bu dosyaları eski bir implementasyonun mı yoksa insan/agent’ın mı oluşturduğu `BELİRSİZ`.

### Single source of truth değerlendirmesi

Hayır, mevcut haliyle kullanılamaz:

1. Kök `.ai/` eksik ve aktif proje `.ai/` dizinlerinden ayrı.
2. Agent’a yalnız task yolu veriliyor; context, conventions ve handoff okuması contract değil.
3. `CONTEXT.md` otomatik güncellenmiyor.
4. Task state/owner/status/attempt/result alanları yok.
5. Log yalnız başarılı işleri kaydediyor.
6. Kod değişiklikleri, Git commit’i ve task kaydı arasında ilişki yok.
7. `handoff.md` hiçbir runtime consumer tarafından okunmuyor.
8. `decisions/` tamamen pasif.
9. Mevcut kalıcı dosyaların schema/version bilgisi yok.

`.ai/`, şu anda “ortak klasör konvansiyonu”dur; authoritative coordination state değildir.

---

## 5. Script / automation katmanı

Repository’de dört aktif script/entrypoint bulunuyor. Aktif Git hook, CI script’i, npm script’i, Makefile, PowerShell veya ayrı test script’i yok.

| Script | Dil | Purpose | Inputs | Outputs / Writes | Reads | Called by | Calls | Side effects / failure |
|---|---|---|---|---|---|---|---|---|
| [orchestrator.py](/home/vest/virtuoso/orchestrator.py:1) | Python | Bellek, agent routing, fallback, Git | `--project`, `--agent`, `--task`, `--init-project`; platform | `.ai/*`, stdout, Git index/commit; agent kod değişiklikleri | Mevcut `.ai` varlık kontrolleri; agent çıktısı | Web, Telegram, insan/automation | `claude`, `agy`, `codex`, `git` | Timeout yok; CLI bulunamazsa exception; non-zero hata loglanmaz; Git hatası yutulur |
| [server.py](/home/vest/virtuoso/server.py:1) | Python + gömülü HTML/CSS | Web UI ve task producer | HTTP form, upload, selected project, agent | Proje/.ai/task/asset, child process | `projects/` dizinleri | `start_system.sh` veya doğrudan | `MemoryManager`, `orchestrator.py`, Uvicorn | GET bile filesystem yazabilir; auth yok; child sonucu izlenmez |
| [telegram_bot.py](/home/vest/virtuoso/telegram_bot.py:1) | Python | Telegram gateway | Telegram event’leri, env vars | Proje/.ai/task/asset, replies, child process | `CONTEXT.md`, project dirs | `start_system.sh` veya doğrudan | Telegram API, `MemoryManager`, `orchestrator.py` | Global proje state’i; child sonucu izlenmez; env eksikse startup fail |
| [start_system.sh](/home/vest/virtuoso/start_system.sh:1) | Bash | Bootstrap ve süreç başlatma | PATH, Python/pip, env | Paket kurulumu, chmod, iki background process | Sabit dosya yolları | İnsan/service shell | `pip`, `server.py`, `telegram_bot.py` | Unpinned install; pip hataları gizlenir; PID/shutdown/health yönetimi yok |

### Dependency graph

```text
start_system.sh
├── pip install fastapi uvicorn python-telegram-bot
├── server.py
│   ├── MemoryManager
│   └── Popen orchestrator.py
└── telegram_bot.py
    ├── Telegram API
    ├── MemoryManager
    └── Popen orchestrator.py

orchestrator.py
├── MemoryManager ──> project/.ai filesystem
├── AgentOrchestrator
│   ├── ClaudeCodeAdapter ──> claude
│   ├── AntigravityAdapter ──> agy
│   └── CodexAdapter ──> codex
└── commit_to_git ──> git add / git commit
```

---

## 6. Agent entegrasyonları

| Agent | Giriş | Config | `.ai/` iletişimi | Agent-specific kod | Mevcut ortam uyumu |
|---|---|---|---|---|---|
| Claude Code | CLI/Web/Telegram | Hard-coded binary ve argv | Task yolu geçiriliyor; diğer `.ai` dosyaları zorunlu değil | `ClaudeCodeAdapter`; fallback Antigravity | Kurulu Claude 2.1.227’de `--file` yerel task bağlamı değil, file-resource spec’i. Uyumlu çalışacağı doğrulanamadı |
| Antigravity | CLI/Web veya fallback | Hard-coded `agy run --task` | Task yolu | `AntigravityAdapter` | Kurulu `agy 1.1.12` yardımında `run` subcommand ve `--task` yok |
| Codex | CLI/Web | Hard-coded `codex generate --spec` | Task yolu | `CodexAdapter` | Kurulu `codex-cli 0.147.0` içinde `generate` subcommand yok |
| Gemini | Yok | Yok | Yok | Yok | Desteklenmiyor |
| Cursor/IDE extensions | Yok | Yok | Yok | Yok | `.ai` klasörünü manuel okuyabilir; resmi integration yok |
| Claude CLI/IDE mode | Ayrı model yok | Yok | Yok | Claude Code adapter’ına indirgenmiş | `BELİRSİZ` |
| Gelecek agent’lar | Otomatik discovery yok | Yok | Yok | Yeni adapter ve kayıt gerekir | Plug-and-play değil |

### Vendor lock-in

Core iş kuralları doğrudan vendor CLI argv yapılarına bağlıdır. Adapter sınıfları ayrılmış olsa da aynı dosyada, hard-coded registry ile kayıtlıdır.

### Yeni agent eklemek core değişikliği gerektiriyor mu?

Evet:

- [orchestrator.py](/home/vest/virtuoso/orchestrator.py:25): OS-specific executable mapping.
- [orchestrator.py](/home/vest/virtuoso/orchestrator.py:132): Yeni adapter class.
- [orchestrator.py](/home/vest/virtuoso/orchestrator.py:232): Registry kaydı ve fallback.
- [server.py](/home/vest/virtuoso/server.py:176): UI option.
- [server.py](/home/vest/virtuoso/server.py:241): Validation allowlist.
- Telegram’da seçilebilir olacaksa [telegram_bot.py](/home/vest/virtuoso/telegram_bot.py:207) da değişir.
- Bootstrap, yeni CLI’ı kurmaz; kurulum manuel ve `BELİRSİZ`.

---

## 7. Modül sınırları

Fiziksel Python package/modül ayrımı zayıftır; mantıksal sınırlar şöyledir:

| Modül | Responsibilities | Public interface | Dependencies | Consumers |
|---|---|---|---|---|
| Project Memory | `.ai` init, log, handoff | `MemoryManager`, `log_action`, `update_handoff` | Filesystem, datetime, JSON | Tüm gateway’ler, orchestrator |
| Agent Adapter | Vendor argv üretme ve çalıştırma | `BaseAgentAdapter.execute/run_cli` | subprocess, MemoryManager | AgentOrchestrator |
| Agent Registry/Router | Agent lookup, fallback, completion | `run_task(agent, task)` | Adapter’lar, MemoryManager, Git | CLI/Web/Telegram child process |
| Git Integration | `.ai` stage/commit | `commit_to_git()` | Git CLI, ortak index | Router ve quota fallback |
| Web Gateway | Project/task/upload/UI | `/`, `/upload` | FastAPI, filesystem, orchestrator subprocess | Web kullanıcı |
| Telegram Gateway | Auth, project mode, task/upload | `/start`, `/status`, `/project`, message handler | Telegram SDK, filesystem, orchestrator | Telegram kullanıcı |
| Bootstrap | Dependency install/process launch | `start_system.sh` | Bash, pip, Python | Operatör |

---

## 8. Dependency analizi

```text
                         ┌──────────────────┐
                         │ İnsan / Gateway  │
                         └────────┬─────────┘
                    ┌─────────────┴──────────────┐
                    ▼                            ▼
             ┌────────────┐              ┌──────────────┐
             │ FastAPI UI │              │ Telegram Bot │
             └─────┬──────┘              └──────┬───────┘
                   ├──────── MemoryManager ──────┤
                   │                             │
                   └──────── Popen ──────────────┘
                                 │
                                 ▼
                       ┌───────────────────┐
                       │ AgentOrchestrator │
                       └────┬─────────┬────┘
                            │         │
                     Adapter registry Git CLI
                      │     │     │
                   Claude  Agy  Codex
                            │
                            ▼
                     Shared project tree
                            │
                            ▼
                      project/.ai/*
```

### Bağımlılık özellikleri

- Python import cycle yok.
- Mantıksal cycle var: orchestrator adapter’ı çağırır; adapter fallback için yeniden orchestrator çağırır.
- Global state:
  - `telegram_bot.CURRENT_PROJECT`
  - platform ve base path module-level constants
  - Ortak Git worktree/index
  - Ortak `.ai` dosyaları
- Hard-coded path:
  - `BASE_DIR/projects`
  - `.ai`, `tasks`, `assets`, `decisions`
  - Dosya adlarının harf büyüklükleri.
- Hard-coded agent listeleri:
  - Binary mapping.
  - Registry.
  - Web `<select>`.
  - Web validation set.
  - Telegram default agent.
- Environment dependencies:
  - `TELEGRAM_BOT_TOKEN`
  - `ALLOWED_USER_ID`
  - `PATH`
  - Python/pip ve Git executable erişimi
  - Agent CLI’larının kendi auth/config’i: repository dışında, `BELİRSİZ`.

---

## 9. Extensibility analizi

Puan: `1 = çok kötü`, `5 = plug-and-play`.

| Senaryo | Bugün gereken değişiklik | Core? | Etkilenen modül | Risk | Puan |
|---|---|---:|---:|---|---:|
| A. Yeni agent | Mapping, adapter, registry, Web seçenek/allowlist; gerekirse Telegram | Evet | 2–4 | Hard-coded listelerden birinin unutulması | 2 |
| B. Yeni script | Dosyayı ekle, invocation noktasını elle seç, caller’ı değiştir | Event script ise evet | 1–3 | Standart lifecycle/failure/log yok | 1 |
| C. Yeni task type | İki producer formatı, task prompt’u ve olası consumer’lar değişmeli | Muhtemelen | 2–4 | Schema olmadığı için kırılma yüksek | 1 |
| D. Yeni `.ai` metadata | Her proje için manuel dosya veya `MemoryManager` template değişikliği | Otomatik init istenirse evet | 1+ | Eski projelerde migration yok | 3 |
| E. Yeni VCS/sync | `commit_to_git` ve completion/fallback çağrıları değişmeli | Evet | 2–3 | Git varsayımları core’da | 2 |
| F. Yeni logging backend | `MemoryManager.log_action` ve event call-site’ları değişmeli | Evet | 2 | Logger interface yok | 2 |
| G. Yeni UI | Web/Telegram modelini kopyalayıp orchestrator subprocess çağrılabilir | Hayır, ama duplication oluşur | 1–2 | Task formatı yine farklılaşabilir | 3 |
| H. Üst orchestrator | Registry, adapter lifecycle, process tracking ve state yeniden ele alınmalı | Evet | 3–5 | Mevcut callback/fallback sıkı bağlı | 2 |

---

## 10. Coupling / fragility analizi

| Severity | Location | Why it matters | Example failure |
|---|---|---|---|
| CRITICAL | Üç adapter CLI çağrısı | Kurulu CLI sözleşmeleriyle uyuşmuyor | Her task başlamadan argv parse hatası |
| CRITICAL | Shared worktree ve Git index | Agent izolasyonu yok | İki agent aynı dosyayı ve index’i değiştirir |
| CRITICAL | [server.py](/home/vest/virtuoso/server.py:202) | `0.0.0.0` üzerinde auth’suz agent tetikleme | Ağ erişimi olan kullanıcı arbitrary agent prompt başlatır |
| CRITICAL | [commit_to_git](/home/vest/virtuoso/orchestrator.py:260) | `git commit` index’teki tüm staged dosyaları commit eder | Kullanıcının önceden staged gizli/değişik dosyası agent commit’ine girer |
| HIGH | Git staging modeli | Yalnız `.ai/` stage edilir | Agent kod yazar ama commit yalnız task/log içerir |
| HIGH | `.ai` write yolları | Lock/atomic replace yok | Eşzamanlı handoff/log yazıları bozulur |
| HIGH | Saniye hassasiyetli task adları | Aynı saniyedeki görev overwrite edilir | İki HTTP isteği aynı `task_<timestamp>.md` yolunu açar |
| HIGH | Process lifecycle | Popen sonucu tutulmaz | Child crash olsa bile Web SUCCESS döndürür |
| HIGH | Agent execution | Timeout/cancellation yok | CLI bekler ve process süresiz asılı kalır |
| HIGH | Failure handling | Başarısız task loglanmaz | Task klasörde kalır fakat sonucu bilinmez |
| HIGH | Root vs project `.ai` | İki koordinasyon scope’u belirsiz | Agent kök `.ai` okuyup boş veri görür |
| HIGH | `.ai/assets` + Git | Boyut/tip/secret politikası yok | Upload edilen credential veya büyük binary commit edilir |
| HIGH | Task CLI paths | `--project` ve `--task` root-boundary doğrulaması yok | Local caller agent’a repository dışı dosya geçirir |
| MEDIUM | Fallback return propagation | Yanlış completion kaydı | Antigravity yaptı, handoff Claude yaptı der |
| MEDIUM | JSONL | Schema/version, lock, fsync yok | Crash sonrası yarım satır; reader tanımlı değil |
| MEDIUM | Context/conventions/handoff | Runtime tarafından okunmuyor | Agent ortak kuralları tamamen atlar |
| MEDIUM | Gateway duplication | Slug ve task üretimi iki dosyada kopya | Web ile Telegram farklı task schema üretir |
| MEDIUM | `start_system.sh` | Unpinned runtime install, hata gizleme | Yeni paket sürümü sistemi bozar, sebep görünmez |
| MEDIUM | Agent exceptions | `FileNotFoundError` gibi exception’lar yakalanmaz | Orchestrator stack trace ile kapanır |
| MEDIUM | Dashboard GET | Read isteği filesystem mutate eder | Salt-okunur deployment’ta dashboard açılmaz |
| MEDIUM | Git hata yakalama | Exception yalnız print edilir | Caller task’ı başarılı sanır, commit yoktur |
| MEDIUM | Repository başlangıç durumu | Hiç commit yok, her şey untracked | Git rollback veya güvenilir diff tabanı yok |
| LOW | `CURRENT_PROJECT` | Process-global, kalıcı değil | Restart sonrası proje seçimi kaybolur |
| LOW | `.agents/`, `.codex/` | Boş ve contract’sız | Consumer bunları aktif config sanabilir |
| LOW | Unused constants | `PYTHON_CMD`, `IS_LINUX` kullanılmıyor | Cross-platform niyet ile gerçek akış ayrışır |

Stale lock riski bugün yoktur çünkü uygulama seviyesinde lock hiç yoktur. Buna karşılık yarış koşulları doğrudan korunmasızdır.

---

## 11. Git modeli

Mevcut gerçek durum:

- Branch: `master`.
- Commit: Yok.
- Remote: Yok.
- Tüm sistem dosyaları untracked.
- `.gitignore`: Yok.
- Projeler ayrı Git repository değildir; üstteki `/home/vest/virtuoso/.git` repository’sini paylaşır.
- Aktif custom Git hook yok.
- `.ai` şu anda commit edilmiş değildir.

### Commit davranışı

Başarıdan sonra:

```text
cwd = projects/<project>
git add .ai/
git commit -m "ai(<agent>)[<OS>]: <task> işlendi"
```

Sonuç:

- İlgili projenin `.ai/` dizini stage edilir.
- Agent’ın proje kodu stage edilmez.
- Ortak index’te önceden staged başka değişiklikler varsa onlar da commit edilir.
- İki agent farklı projelerde çalışsa bile aynı repository index’ini kullanır.
- Git’in index lock’u aynı anda yazımı geçici olarak engelleyebilir; uygulama retry yapmaz ve hatayı yalnız yazdırır.

### Branch ve isolation

- Agent-başına branch yok.
- Worktree yok.
- Task branch’i yok.
- Merge/conflict politikası yok.
- Agent ownership kaydı yok.

### Rollback ve recovery

Otomatik rollback yoktur. Üstelik henüz ilk commit bulunmadığı için mevcut checkout Git ile bilinen bir başlangıç durumuna geri getirilemez.

Bir agent sistemi bozarsa bugün:

1. Child process manuel olarak bulunup durdurulmalıdır; PID registry yoktur.
2. Untracked/unstaged dosyalar elle incelenmelidir.
3. İlk commit olmadığı için Git tabanlı güvenilir restore noktası yoktur.
4. `.ai` task/log/handoff tutarlılığı manuel kontrol edilmelidir.
5. Dış backup yoksa bazı overwrite edilmiş veriler kurtarılamaz.

Agent’ın kendisinin ayrıca Git komutları çalıştırıp çalıştırmayacağı adapter tarafından kısıtlanmıyor; davranış `BELİRSİZ`.

---

## 12. Data formatları

### Markdown task: Web formatı

Gerçek örnek: [task_20260811_210715.md](/home/vest/virtuoso/projects/esp32-ile-rfid-takip/.ai/tasks/task_20260811_210715.md:1).

```markdown
# Task 20260811_210715
- **Project:** esp32-ile-rfid-takip
- **Asset:** Yok

## Detay
Esp32 ile rfid takip sistemi geliştirilecek
```

Telegram formatı farklıdır:

```markdown
# Task <timestamp> [<OS>]
- **Project:** <name>
- **Asset Path:** `<path>`
- **Source:** Telegram Remote Gateway

## Görev
<caption>
```

### JSONL

Gerçek kayıt:

```json
{"timestamp": "2026-08-11T18:14:21.816338+00:00", "event": "PROJECT_INIT"}
```

Başarı durumunda kodun yazdığı farklı şekil:

```json
{
  "timestamp": "<UTC ISO-8601>",
  "os": "<platform>",
  "agent": "<display name>",
  "action": "Processed <task path>",
  "status": "SUCCESS"
}
```

İkinci şeklin mevcut loglarda gerçek örneği yoktur; kaynak implementasyonundan çıkarılmıştır.

### Diğer formatlar

- Markdown: context, conventions, handoff, tasks.
- JSONL: event log.
- Python: runtime.
- Bash: launcher.
- HTML/CSS: `server.py` içine gömülü.
- Git config ve `.gitattributes`.
- Binary/serbest format: `.ai/assets/`.
- YAML, TOML, SQLite, `.env`, JSON config: Yok.

---

## 13. Configuration

| Kaynak | Değerler | Öncelik/davranış |
|---|---|---|
| Environment | `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID`, `PATH` | Telegram startup için zorunlu; `.env` loader yok |
| CLI args | `--project`, `--agent`, `--task`, `--init-project` | Doğrudan orchestrator çağrısında geçerli |
| Web form | `selected_project`, `description`, `agent`, `file` | Seçili proje varsa slug üretiminin önüne geçer |
| Telegram global | `CURRENT_PROJECT` | Set ise auto slug’ın önüne geçer |
| Platform detection | `platform.system()` | Agent binary adını ve log/handoff OS alanını belirler |
| Python constants | `BASE_DIR/projects`, port `8000`, host `0.0.0.0` | Override mekanizması yok |
| Hard-coded registry | Agent key, executable, fallback | Merkezi config dosyası yok |
| `.gitattributes` | LF normalization | Git çalışma ağacı davranışı |
| External CLI config | Claude/Codex/Agy kullanıcı config’leri | Repository dışında; içerikleri ve önceliği `BELİRSİZ` |

Dependency sürümleri repository’de pinlenmemiştir. Mevcut makinede FastAPI, Uvicorn, python-telegram-bot ve python-multipart kurulu olsa da yeniden üretilebilir environment contract’ı yoktur.

---

## 14. Security / safety

### Gerçekten bulunan riskler

- Web endpoint’inde authentication/authorization yoktur.
- Web server bütün interface’lerde `0.0.0.0:8000` dinler.
- Kullanıcı açıklaması agent prompt’una dönüşür; agent command execution yetkisine sahipse uzaktan semantik arbitrary-command execution oluşabilir.
- Upload boyut, tip veya kota kontrolü yoktur.
- Asset’ler `.ai/` ile Git’e stage edilebilir.
- Agent stdout/stderr hata halinde terminal/service loguna basılabilir.
- `start_system.sh` her başlangıçta internete bağlı, unpinned `pip install` çalıştırır.
- Pip hata çıktısı `/dev/null` ile gizlenir.
- CLI `--project` ve `--task` yolları izin verilen root içinde doğrulanmaz.
- Agent subprocess’leri için timeout, resource limit veya sandbox policy yoktur.

### Mevcut olumlu kontroller

- `subprocess` çağrıları argv listesi kullanır; `shell=True` görülmedi.
- Web ve Telegram upload adları `Path(...).name` ile basename’e indirgenir.
- Web’de seçili proje aktif dizin listesine karşı doğrulanır.
- Auto project slug yalnız sınırlı alfanümerik karakter üretir.
- Telegram her mesajda `ALLOWED_USER_ID` kontrolü yapar.
- `rm`, recursive delete, `git reset --hard` veya benzeri destructive komut yoktur.
- Web proje isimleri HTML’de escape edilir.

---

## 15. Test durumu

Hiçbir unit, integration, E2E, smoke veya shell test dosyası yoktur. CI ve coverage config’i de yoktur.

| Senaryo | Test |
|---|---|
| İki agent aynı anda | Yok |
| Lock conflict | Yok; lock implementasyonu da yok |
| Agent crash | Yok |
| Malformed JSONL | Yok |
| Failed script/CLI | Yok |
| Git conflict/index lock | Yok |
| Incomplete task | Yok |
| Handoff recovery | Yok |
| Fallback correctness | Yok |
| Upload/path safety | Yok |
| Adapter CLI contract | Yok |

Yalnız statik sözdizimi kontrolünde Python ve Bash dosyaları parse edilmiştir; bu davranışsal test değildir.

---

## 16. Mevcut mimarinin güçlü yanları

- Proje-başına `.ai/` kullanılması taşınabilir, insan tarafından okunabilir bir başlangıç contract’ı sağlar.
- `MemoryManager`, var olan Markdown dosyalarını overwrite etmez.
- Dizin oluşturma `exist_ok=True` ile tekrar çağrılabilir.
- Agent’lar için `BaseAgentAdapter` soyutlaması düşünülmüştür.
- Vendor command üretimi adapter sınıflarına ayrılmıştır.
- Registry, routing için tek bir sözlük kullanır.
- UTC ISO-8601 log timestamp’i kullanılır.
- UTF-8 ve `ensure_ascii=False` ile Türkçe veri korunur.
- Upload filename traversal’ına karşı basename uygulanır.
- Web ve Telegram gateway’leri aynı `MemoryManager` ve orchestrator CLI girişini tekrar kullanır.
- Handoff ve log append yaklaşımı, geçmişi overwrite etmeme yönünde doğru bir niyettir.
- `.gitattributes` koordinasyon metinlerinde cross-platform line-ending farkını azaltır.

---

## 17. Teknik borç

### CRITICAL

- Adapter komutlarının mevcut CLI’larla uyumsuzluğu: [orchestrator.py](/home/vest/virtuoso/orchestrator.py:187).
- Eşzamanlı agent/worktree/index izolasyonu yok: [orchestrator.py](/home/vest/virtuoso/orchestrator.py:245).
- Auth’suz Web’den agent tetikleme: [server.py](/home/vest/virtuoso/server.py:202).
- Git’in tüm staged değişiklikleri istemeden commit edebilmesi: [orchestrator.py](/home/vest/virtuoso/orchestrator.py:260).
- Repository’nin commitsiz ve tamamen untracked olması.
- Task/log/handoff için lock, atomic write ve recovery bulunmaması.

### IMPORTANT

- `.ai` gerçek source of truth değil.
- Başarısız task event/state kaydı yok.
- Task ID’leri saniye hassasiyetinde ve overwrite edilebilir.
- Process timeout/cancel/status yok.
- Task schema’ları Web ve Telegram arasında farklı.
- Context/conventions/handoff agent contract’ına eklenmemiş.
- Git yalnız `.ai` stage ediyor; agent kodunu versionlamıyor.
- Schema/version/migration yok.
- Hard-coded agent listeleri çoklu dosyalara dağılmış.
- Runtime dependency manifest’i yok.
- Unpinned ve hata gizleyen bootstrap.
- Fallback sonrası yanlış agent completion kaydı.
- `.ai/assets` için güvenlik/boyut/Git politikası yok.
- Test ve CI yok.
- Root `.ai` ile proje `.ai` kapsamları belirsiz.

### NICE TO HAVE

- `PYTHON_CMD` ve `IS_LINUX` gibi kullanılmayan sabitlerin temizlenmesi.
- Gömülü HTML/CSS’nin ayrılması.
- Slug üretimi ve task oluşturma duplication’ının giderilmesi.
- Health endpoint ve process lifecycle görünürlüğü.
- Configurable port/host/projects root.
- Windows için gerçek launcher.

---

## 18. Extensible mimariye geçiş için gerekli sınırlar

### Gerçekten gerekli

1. **Agent bağımsız coordination core**  
   Core’un vendor argv bilmemesi gerekir.

2. **Agent Adapter contract’ı**  
   Mevcut ABC korunabilir; capability, executable detection, command build, timeout ve normalized result eklenmelidir.

3. **Project/Filesystem Store**  
   `.ai` init, path validation, atomic writes ve migration tek katmanda olmalıdır.

4. **Task Store ve state machine**  
   En az `queued/running/succeeded/failed/blocked`, owner, attempt, timestamps ve result referansı gerekir.

5. **Schema/versioning**  
   Mevcut dosyalar “v0” kabul edilip geriye uyumlu okunmalıdır.

6. **Locking ve atomic write**  
   Proje/task lock’u, temp-file + atomic rename; append log için serialized writer gerekir.

7. **VCS adapter**  
   Git, core completion callback’i olmaktan çıkarılıp bir interface olmalıdır.

8. **Config-driven agent/script registry**  
   Yeni agent/script eklerken UI ve core hard-coded listeleri değişmemelidir.

9. **Küçük event/hook yüzeyi**  
   `task.created`, `task.started`, `task.failed`, `task.completed`, `handoff.created` yeterlidir.

10. **Idempotence**  
    Aynı task/attempt yeniden işlendiğinde duplicate completion/commit üretmemelidir.

11. **Agent izolasyonu**  
    Paralel kod değişikliği hedefi gerçekse task-başına branch/worktree veya eşdeğer sandbox gerekir.

### Şu aşamada overengineering olacaklar

- Dağıtık message broker/Kafka.
- Ayrı mikroservisler.
- Plugin marketplace.
- Remote plugin download/execution.
- Çoklu database backend.
- Kubernetes tabanlı orchestrator.
- Karmaşık workflow DSL.
- Event sourcing’in tam kapsamlı uygulanması.

Küçük bir local event dispatcher, declarative registry ve versioned filesystem contract yeterli ilk adımdır.

---

## 19. Önerilen hedef mimari

Minimum disruption yaklaşımı, mevcut gateway’leri ve `.ai` dosyalarını koruyup aralarına tanımlı bir core koymaktır:

```text
             Web UI         Telegram         CLI / IDE
                │               │                │
                └───────────────┼────────────────┘
                                ▼
                     Coordination Command API
                                │
                         ┌──────┴──────┐
                         ▼             ▼
                  Project/Task Store  Orchestrator
                  (.ai v0 + v1)        │
                    │  │  │           ▼
                    │  │  │     Agent Registry
                    │  │  │       │   │   │
                    │  │  │     Claude Agy Codex ...
                    │  │  │
                    │  │  └── Lock / Atomic IO
                    │  └───── Event Log / Handoff
                    └──────── Task State
                                │
                                ▼
                         Typed Event / Hook
                          │       │       │
                          ▼       ▼       ▼
                       Scripts   VCS    Observability
                                Adapter
                                  │
                             Git / future sync
```

Geçiş sırasında mevcut:

- `.ai/CONTEXT.md`
- `.ai/conventions.md`
- `.ai/handoff.md`
- `.ai/log.jsonl`
- `.ai/tasks/`
- `.ai/assets/`
- `.ai/decisions/`

yolları korunmalıdır. Yeni metadata versioned ve opsiyonel eklenmeli; eski dosyalar hemen yeniden yazılmamalıdır.

---

## 20. Yeni script ekleme contract’ı

### Bugün mevcut contract

Resmi script registry veya contract yoktur.

| Alan | Mevcut durum |
|---|---|
| `name` | Dosya adıyla implicit |
| `version` | Yok |
| `entrypoint` | Dosya/shebang veya caller içinde hard-coded |
| `inputs` | Env/argv, dokümansız |
| `outputs` | Dokümansız |
| `permissions` | Yok |
| `hooks` | Yok |
| `timeout` | Yok |
| `failure_policy` | Caller’a özel; standart değil |
| `working_directory` | Caller’da hard-coded |
| `idempotency` | Yok |
| `logging` | Manuel |
| `schema` | Yok |

### Bugün script ekleme adımları

1. Script için konum seçilir; repository’de tanımlı `scripts/` dizini yoktur.
2. Giriş/çıkışlar script içinde belirlenir.
3. Ne zaman çalışacağına göre `start_system.sh`, gateway veya `orchestrator.py` elle değiştirilir.
4. Working directory ve executable yolu caller’da hard-code edilir.
5. `.ai` yazacaksa `MemoryManager` kullanılmalı veya dosyalara doğrudan yazılmalıdır.
6. Log/handoff gerekiyorsa elle çağrılmalıdır.
7. Timeout, retry ve failure davranışı ayrıca yazılmalıdır.
8. Resmi test harness olmadığı için manuel doğrulanmalıdır.

İdeal minimum manifest alanları: `name`, `version`, `entrypoint`, `events`, `inputs`, `outputs`, `permissions`, `timeout_seconds`, `failure_policy`, `working_directory`, `idempotent`.

---

## 21. Change impact map: yeni automation script

### Mevcut gerçek akış

```text
New Script
    │
    ├── Başlangıç script'i ise
    │      └── start_system.sh değişir
    │
    ├── Task lifecycle script'i ise
    │      └── orchestrator.py run_task/execute değişir
    │
    ├── Gateway automation ise
    │      ├── server.py ve/veya
    │      └── telegram_bot.py değişir
    │
    ├── .ai yazıyorsa
    │      └── MemoryManager veya doğrudan filesystem
    │
    ├── Log istiyorsa
    │      └── log_action çağrısı elle eklenir
    │
    └── Git istiyorsa
           └── commit_to_git çağrısı elle eklenir
```

Registry, hook discovery veya otomatik loading yoktur. Bu nedenle aynı script farklı event’lere bağlanacaksa core call-site’ları büyür.

---

# SYSTEM HANDOFF

## 1. What this system is

Virtuoso, Web ve Telegram’dan proje-başına Markdown task üretip dış coding-agent CLI’larına yönlendiren Python tabanlı bir multi-project agent orchestrator prototipidir.

## 2. Current architecture

Üç monolitik Python dosyası ve bir Bash launcher vardır. `orchestrator.py` içinde filesystem memory, adapter, registry, fallback ve Git birlikte bulunur. Web ve Telegram task üretimini ayrı ayrı uygular.

## 3. Runtime flow

Gateway → proje seç/oluştur → `.ai` init → task/asset yaz → `orchestrator.py` child process → adapter CLI → başarı log/handoff → `.ai` Git commit.

## 4. Important files

- [orchestrator.py](/home/vest/virtuoso/orchestrator.py:1) → Core, adapter, routing, Git.
- [server.py](/home/vest/virtuoso/server.py:1) → FastAPI UI.
- [telegram_bot.py](/home/vest/virtuoso/telegram_bot.py:1) → Telegram gateway.
- [start_system.sh](/home/vest/virtuoso/start_system.sh:1) → Bootstrap.
- [ESP32 `.ai`](/home/vest/virtuoso/projects/esp32-ile-rfid-takip/.ai/CONTEXT.md:1) → Birinci gerçek proje hafızası.
- [Hikâye `.ai`](/home/vest/virtuoso/projects/hikaye-anlatici-bir-mobil/.ai/CONTEXT.md:1) → İkinci gerçek proje hafızası.
- [.gitattributes](/home/vest/virtuoso/.gitattributes:1) → LF normalizasyonu.

## 5. `.ai/` contract

Fiili contract proje-başına `.ai/{CONTEXT.md,conventions.md,handoff.md,log.jsonl,tasks/,assets/,decisions/}`. Ancak version, schema, task state, ownership, locking ve mandatory read protocol yoktur.

## 6. Agent integration model

Bir `BaseAgentAdapter` ve üç hard-coded subclass vardır. Registry config-driven değildir. Adapter’ların mevcut CLI komutları bu çalışma ortamındaki sürümlerle uyumsuzdur.

## 7. Script integration model

Script discovery/registry yoktur. Script, çağıran dosyaya elle bağlanır. Standard timeout, permission, logging veya failure contract yoktur.

## 8. Git model

Tek root repository ve tek shared index vardır. Agent completion yalnız proje `.ai` dizinini stage eder; commit index’teki tüm staged veriyi kapsar. Branch/worktree/recovery modeli yoktur. Repository henüz commitsizdir.

## 9. Current extension points

- `BaseAgentAdapter`
- `AgentOrchestrator.registry`
- `MemoryManager(project_path)`
- Orchestrator CLI args
- Proje-başına `.ai` filesystem yapısı
- Web/Telegram’ın subprocess üzerinden core’u çağırması

## 10. Dangerous coupling

- Agent listesi dört farklı yerde.
- Git completion core’da hard-coded.
- Gateway’ler task/slug mantığını kopyalıyor.
- Adapter fallback orchestrator’a geri çağrı yapıyor.
- Bütün projeler tek worktree/index paylaşıyor.
- `.ai` dosya adları ve Markdown yapıları implicit.

## 11. Missing abstractions

Task state store, agent capability registry, process runner, VCS adapter, event/hooks, script registry, config schema, atomic filesystem store, concurrency manager ve migration/versioning.

## 12. Adding a new script today

1. Script dosyasını ekle.
2. Caller ve lifecycle event’ini seç.
3. Caller dosyasını elle değiştir.
4. Inputs/outputs/workdir’i hard-code et.
5. Log/Git davranışını elle bağla.
6. Timeout/failure/retry’ı ayrıca yaz.
7. Manuel test et.

## 13. Adding a new agent today

1. OS executable mapping’e key ekle.
2. Yeni adapter subclass yaz.
3. `_register_agents()` içine ekle.
4. Fallback ilişkisini düzenle.
5. Web select’e ekle.
6. Web validation set’e ekle.
7. Gerekirse Telegram seçimini değiştir.
8. CLI sürümü/argv uyumunu manuel doğrula.

## 14. Recommended future architecture

Thin gateways → coordination API → versioned project/task store + orchestrator → config-driven agent registry → process runner → typed events → script/VCS/log adapters.

## 15. Files that should NOT be changed casually

- `orchestrator.py`: Birçok sorumluluk ve bütün runtime akışı burada.
- `projects/*/.ai/log.jsonl`: Append-only geçmiş niyeti taşır.
- `projects/*/.ai/handoff.md`: İnsan-readable devir geçmişi.
- `projects/*/.ai/tasks/*`: Agent input kayıtları.
- `projects/*/.ai/CONTEXT.md`: Mevcut projelerin tek açık bağlam kaydı.
- `.git/index`: Tüm projeler tarafından paylaşılır.
- `start_system.sh`: Paket ve iki process lifecycle’ını aynı anda etkiler.

## 16. Open questions / uncertainties

- Mevcut `CONTEXT.md` dosyalarını hangi eski kod/agent oluşturdu? `BELİRSİZ`.
- Agent’ların kendi global config ve izin politikaları nedir? `BELİRSİZ`.
- Agent’ların task sırasında Git commit yapması bekleniyor mu? `BELİRSİZ`.
- Kök `.ai/` global koordinasyon scope’u mu, yarım kalmış proje init’i mi? `BELİRSİZ`.
- `decisions/` için beklenen dosya formatı ve lifecycle nedir? `BELİRSİZ`.
- Web dashboard’un yalnız localhost arkasında mı çalışacağı varsayılıyor? Kod `0.0.0.0` kullandığı için `BELİRSİZ`.
- Agent kod değişikliklerinin neden orchestration commit’ine dahil edilmediği `BELİRSİZ`.
- Windows desteğinin launcher/dependency tarafında nasıl sağlanacağı `BELİRSİZ`.

---

## 23. Machine-readable özet

```json
{
  "system_name": "Virtuoso Multi-Project Engine / AI Orchestrator",
  "system_purpose": "Web, Telegram veya CLI üzerinden proje-bazlı görevler oluşturmak, görevleri harici coding-agent CLI süreçlerine yönlendirmek ve koordinasyon verisini proje .ai dizinlerinde tutmak.",
  "languages": [
    "Python",
    "Bash",
    "HTML",
    "CSS",
    "Markdown",
    "JSONL"
  ],
  "entrypoints": [
    "start_system.sh",
    "server.py",
    "telegram_bot.py",
    "orchestrator.py --init-project",
    "orchestrator.py --agent <agent> --project <path> --task <path>"
  ],
  "ai_directory": {
    "path": "projects/<project>/.ai",
    "files": [
      "CONTEXT.md",
      "conventions.md",
      "handoff.md",
      "log.jsonl",
      "tasks/",
      "assets/",
      "decisions/"
    ],
    "root_ai_state": "The repository-root .ai directory contains only empty assets/ and tasks/ directories and is not a complete initialized memory store.",
    "single_source_of_truth": false
  },
  "agents": [
    {
      "key": "claude-code",
      "adapter": "ClaudeCodeAdapter",
      "executable_linux": "claude",
      "executable_windows": "claude.cmd",
      "fallback": "antigravity",
      "current_environment_compatibility": "incompatible_or_unverified"
    },
    {
      "key": "antigravity",
      "adapter": "AntigravityAdapter",
      "executable_linux": "agy",
      "executable_windows": "agy.exe",
      "fallback": null,
      "current_environment_compatibility": "incompatible"
    },
    {
      "key": "codex",
      "adapter": "CodexAdapter",
      "executable_linux": "codex",
      "executable_windows": "codex.exe",
      "fallback": null,
      "current_environment_compatibility": "incompatible"
    }
  ],
  "scripts": [
    {
      "path": "orchestrator.py",
      "language": "Python",
      "purpose": "Memory management, agent routing, fallback and Git commit"
    },
    {
      "path": "server.py",
      "language": "Python",
      "purpose": "FastAPI dashboard, project/task creation and uploads"
    },
    {
      "path": "telegram_bot.py",
      "language": "Python",
      "purpose": "Authorized Telegram task gateway"
    },
    {
      "path": "start_system.sh",
      "language": "Bash",
      "purpose": "Install dependencies and launch Web and Telegram processes"
    }
  ],
  "modules": [
    "Project Memory Manager",
    "Agent Adapter Layer",
    "Agent Registry and Router",
    "Fallback Handling",
    "Git Integration",
    "Web Gateway",
    "Telegram Gateway",
    "Bootstrap Launcher"
  ],
  "config_sources": [
    "TELEGRAM_BOT_TOKEN environment variable",
    "ALLOWED_USER_ID environment variable",
    "PATH environment variable",
    "orchestrator CLI arguments",
    "FastAPI form values",
    "Telegram CURRENT_PROJECT process-global state",
    "platform.system()",
    "hard-coded Python constants",
    ".gitattributes",
    ".git/config"
  ],
  "git_integration": {
    "repository_root": "/home/vest/virtuoso",
    "branch": "master",
    "commits_exist": false,
    "remote_exists": false,
    "project_repositories_are_separate": false,
    "staged_scope_requested": "project-relative .ai/",
    "commit_scope_actual": "all changes already present in the shared Git index",
    "agent_code_changes_staged_by_orchestrator": false,
    "branch_per_agent": false,
    "worktree_per_agent": false,
    "rollback_automation": false,
    "active_hooks": []
  },
  "extension_points": [
    "BaseAgentAdapter",
    "AgentOrchestrator.registry",
    "MemoryManager(project_path)",
    "orchestrator CLI",
    "project-local .ai filesystem layout",
    "gateway-to-orchestrator subprocess boundary"
  ],
  "hard_couplings": [
    "Agent names duplicated in executable mapping, registry, Web UI and Web validation",
    "Telegram always selects claude-code",
    "Git commit is directly embedded in orchestration completion and fallback",
    "All projects share one Git worktree and index",
    "Filesystem paths and filenames are hard-coded",
    "Web and Telegram duplicate slug and task creation logic",
    "Fallback adapter calls back into the orchestrator",
    "Task formats are implicit Markdown without schema version"
  ],
  "concurrency_mechanisms": [
    "subprocess.Popen provides asynchronous launch only",
    "Git internal index lock may reject concurrent Git writes",
    "No application-level project lock",
    "No task ownership lock",
    "No atomic file replacement",
    "No branch or worktree isolation"
  ],
  "logging": {
    "backend": "project-local JSONL",
    "path": "projects/<project>/.ai/log.jsonl",
    "events_observed": [
      "PROJECT_INIT"
    ],
    "events_implemented": [
      "PROJECT_INIT",
      "successful agent action"
    ],
    "failure_events": false,
    "schema_versioned": false,
    "locked": false,
    "reader_implemented": false
  },
  "known_risks": [
    "Installed agent CLI contracts do not match adapter invocations",
    "Unauthenticated Web endpoint can launch agent tasks",
    "Concurrent agents can modify the same worktree and Git index",
    "git commit can include unrelated pre-staged files",
    "Agent code changes are not staged by the orchestrator",
    "Task filenames can collide within one second",
    "Log and handoff writes are not locked or atomic",
    "Failed and crashed tasks have no durable state",
    "Child processes are not tracked and have no timeout",
    "Uploads have no type or size policy",
    "Assets may be committed to Git",
    "Root and project .ai scopes are ambiguous",
    "Context and conventions are not mandatory agent inputs",
    "Fallback can record the wrong completing agent",
    "Dependencies are unpinned and no manifest exists",
    "Repository has no commits and no Git recovery baseline"
  ],
  "tests": [],
  "recommended_boundaries": [
    "Coordination Command API",
    "Versioned Project Store",
    "Task Store and State Machine",
    "Agent Adapter and Capability Registry",
    "Process Runner",
    "Concurrency and Lock Manager",
    "Event and Hook Dispatcher",
    "Script Registry",
    "VCS Adapter",
    "Logging Backend Interface",
    "Gateway Adapters"
  ],
  "recommended_next_steps": [
    "Create a recoverable initial Git baseline without mixing unrelated staged changes",
    "Define and version the existing .ai v0 filesystem contract",
    "Correct and test each agent CLI invocation",
    "Introduce durable task state and failure events",
    "Add project/task locking and atomic writes",
    "Isolate concurrent agents with branches or worktrees",
    "Extract a config-driven agent registry",
    "Separate Git behind a VCS interface",
    "Add authentication and resource controls to the Web gateway",
    "Pin dependencies and add automated coordination tests"
  ]
}
```
