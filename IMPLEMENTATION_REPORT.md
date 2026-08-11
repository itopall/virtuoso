# IMPLEMENTATION REPORT

> Bu belge ilk extensibility refactor turunu kaydeder. Persisted supervisor,
> crash recovery, retry, cancel, resume ve operator visibility için güncel ikinci
> tur raporu: `SUPERVISOR_IMPLEMENTATION_REPORT.md`. Güncel contract her zaman
> `ARCHITECTURE.md` içindedir.

Bu belge, Virtuoso repository'sinde `40451aa` ile başlayan güvenli baseline'dan
`1d19bdc` commit'ine kadar uygulanan kontrollü mimari refactor'un devir
raporudur. Refactor öncesi repository analizi için `rapor.md`, güncel mimari
contract'ları için `ARCHITECTURE.md` esas alınmalıdır.

## 1. What changed

Virtuoso, çalışan kök entrypoint'leri ve mevcut proje verileri korunarak küçük,
local-first ve genişletilebilir bir multi-agent coordination package'ına
dönüştürüldü.

Başlıca değişiklikler:

- Eski `orchestrator.py`, `server.py` ve `telegram_bot.py` dosyaları thin
  compatibility wrapper olarak korundu; gerçek implementasyon `virtuoso/`
  package'ına taşındı.
- Core; vendor CLI komutlarından, FastAPI/Telegram SDK ayrıntılarından, Git
  komutlarından ve belirli automation script isimlerinden ayrıştırıldı.
- Typed task, execution ve event domain modelleri eklendi.
- Eski `.ai` v0 dosyalarını bozmayan opsiyonel `.ai/meta.json` v1 contract'ı
  eklendi.
- UUID tabanlı durable task dizinleri, doğrulanan state transition'ları ve her
  agent denemesi için ayrı attempt kaydı eklendi.
- Agent adapter/registry, ortak `ProcessRunner` ve orchestrator-level fallback
  policy oluşturuldu.
- Local `EventDispatcher`, JSON manifest ile script discovery ve timeout
  uygulayan `ScriptRunner` eklendi.
- Project/task filesystem katmanı, atomic write yardımcıları, append-only audit
  logger ve project/task lock'ları eklendi.
- VCS interface'i ve unrelated staged değişiklikleri coordination commit'ine
  almayan güvenli `GitAdapter` eklendi.
- Web ve Telegram gateway'leri ortak `CoordinationService` üzerinden task
  oluşturacak şekilde birleştirildi.
- Web bind default'u `127.0.0.1` yapıldı; dış bind açık opt-in gerektiriyor.
- Runtime/test dependency manifestleri, karar kayıtları, örnek plugin,
  architecture dokümantasyonu ve kapsamlı standard-library testleri eklendi.

## 2. Final directory tree

```text
/
├── ARCHITECTURE.md
├── IMPLEMENTATION_REPORT.md
├── rapor.md
├── requirements.txt
├── requirements-dev.txt
├── start_system.sh
├── orchestrator.py                 # compatibility CLI wrapper
├── server.py                       # compatibility Web wrapper
├── telegram_bot.py                 # compatibility Telegram wrapper
├── config/
│   └── agents.json
├── docs/
│   └── decisions/
│       ├── 0001-incremental-package-and-ai-v1.md
│       ├── 0002-filesystem-events-and-script-plugins.md
│       ├── 0003-agent-process-registry-and-fallback.md
│       ├── 0004-locking-vcs-gateways-and-audit.md
│       └── 0005-standard-library-tests-and-example-plugin.md
├── scripts/
│   └── plugins/
│       └── example_plugin/
│           ├── manifest.json
│           └── run.py
├── projects/
│   └── <project>/.ai/              # project-local durable coordination state
├── virtuoso/
│   ├── bootstrap.py
│   ├── configuration.py
│   ├── process.py
│   ├── core/
│   │   ├── models.py
│   │   ├── events.py
│   │   ├── orchestrator.py
│   │   └── task_service.py
│   ├── agents/
│   │   ├── base.py
│   │   ├── registry.py
│   │   ├── claude.py
│   │   ├── codex.py
│   │   └── antigravity.py
│   ├── storage/
│   │   ├── filesystem.py
│   │   ├── metadata.py
│   │   ├── project_store.py
│   │   ├── task_store.py
│   │   ├── locking.py
│   │   └── audit.py
│   ├── scripts/
│   │   ├── registry.py
│   │   └── runner.py
│   ├── vcs/
│   │   ├── base.py
│   │   └── git.py
│   └── gateways/
│       ├── web.py
│       └── telegram.py
└── tests/
    ├── fakes.py
    ├── test_agents.py
    ├── test_audit.py
    ├── test_configuration.py
    ├── test_events.py
    ├── test_gateways.py
    ├── test_git_adapter.py
    ├── test_locking.py
    ├── test_metadata.py
    ├── test_models.py
    ├── test_orchestrator.py
    ├── test_process.py
    ├── test_project_store.py
    ├── test_scripts.py
    ├── test_smoke.py
    ├── test_task_service.py
    └── test_task_store.py
```

## 3. Architecture

Dependency yönü aşağıdaki hale getirildi:

```text
Web / Telegram / legacy CLI
              │
              ▼
     CoordinationService
              │
   ┌──────────┼───────────┐
   ▼          ▼           ▼
TaskStore  AgentRegistry  EventDispatcher
   │          │           │
   ▼          ▼           ├── AuditLogger
filesystem  AgentAdapter  ├── ScriptRegistry / ScriptRunner
              │           └── VCSAdapter
              ▼                      │
         ProcessRunner               ▼
                               GitAdapter
```

Ana sınırlar:

- `virtuoso/core/`: domain modelleri, task orchestration, fallback ve event
  dispatch. Core, FastAPI, Telegram SDK, Git command details veya vendor CLI argv
  bilmez.
- `virtuoso/agents/`: vendor adapter'ları ve config-driven registry.
- `virtuoso/storage/`: `.ai` contract'ı, paths, task persistence, atomic writes,
  locks ve audit log.
- `virtuoso/scripts/`: manifest discovery ve subprocess execution.
- `virtuoso/vcs/`: version-control interface'i ve Git implementation'ı.
- `virtuoso/gateways/`: HTTP/Telegram input'unu ortak service'e çeviren ince
  gateway'ler.
- `virtuoso/bootstrap.py`: infrastructure wiring; core dependency'lerini burada
  bir araya getirir.

Bu yapı rewrite değildir. Root komutları korunmuş, davranış package içindeki
modüllere kademeli olarak yönlendirilmiştir.

## 4. `.ai` v0/v1 compatibility

Proje state'i aynı yerde kalır:

```text
projects/<project>/.ai/
```

Okunmaya devam eden v0 contract:

```text
.ai/
├── CONTEXT.md
├── conventions.md
├── handoff.md
├── log.jsonl
├── tasks/task_<timestamp>.md
├── assets/
└── decisions/
```

V1, mevcut dosyaları rewrite etmeden şunları ekler:

```text
.ai/
├── meta.json
└── tasks/<unique-task-id>/
    ├── task.md
    ├── state.json
    └── attempts/attempt_001.json
```

`meta.json` alanları:

```json
{
  "schema_version": 1,
  "project_id": "stable-project-id",
  "created_at": "UTC timestamp",
  "coordination_version": "1"
}
```

- `meta.json` yokluğu v0 kabul edilir.
- V0 proje açıldığında metadata güvenli şekilde eklenebilir.
- Eski Markdown, task ve JSONL geçmişi migrate edilirken overwrite edilmez.
- `projects/esp32-ile-rfid-takip/.ai/meta.json` ve
  `projects/hikaye-anlatici-bir-mobil/.ai/meta.json` eklendi; mevcut legacy
  içerik korundu.
- `.ai/assets/` ve runtime `.ai/locks/` VCS coordination snapshot'ına dahil
  edilmez.

## 5. Task lifecycle

`TaskStatus` değerleri:

- `queued`
- `running`
- `succeeded`
- `failed`
- `blocked`

Geçerli temel geçişler:

```text
queued ──► running ──► succeeded
   │           ├────► failed
   │           └────► blocked
   └────────────────► blocked
```

Akış:

1. Gateway/CLI, `CoordinationService` üzerinden task oluşturur.
2. `ProjectStore`, project path'ini allowed root altında doğrular ve `.ai`
   contract'ını hazırlar.
3. `TaskStore`, UUID tabanlı ID ile `task.md` ve `state.json` oluşturur.
4. `task.created` emit edilir ve audit log'a yazılır.
5. Project lock alınır; task `running` durumuna geçirilir.
6. `task.started` emit edilir.
7. Orchestrator registry'den seçilen adapter'ı çalıştırır; her attempt ayrı JSON
   olarak persist edilir.
8. Başarılı agent task'ı `succeeded` yapar; gerçek tamamlayan adapter adı
   state'e yazılır.
9. Normalized failure fallback policy'ye uygunsa sıradaki agent yeni attempt
   olarak çalıştırılır.
10. Sonuç `task.completed` veya `task.failed` event'i, audit log, handoff ve
    opsiyonel script hook'ları üzerinden kaydedilir.

Yanlış transition `InvalidTaskTransition` üretir; failed task kaybolmaz. Legacy
flat Markdown task'ları discover edilmeye ve compatibility CLI ile çalıştırılmaya
devam eder.

## 6. Agent architecture

`BaseAgentAdapter` şu sorumluluklara sahiptir:

- executable detection
- version probing
- task/project boundary validation
- prompt construction
- vendor-specific command construction
- execution
- `ExecutionResult` normalization

`ProcessRunner` şu ortak contract'ı sağlar:

- argv tabanlı subprocess (`shell=True` kullanılmaz)
- cwd
- kontrollü environment overlay
- timeout
- stdout/stderr capture
- exit code ve süre ölçümü
- ileride cancellation eklenebilecek tek execution sınırı

`AgentRegistry`, `config/agents.json` içindeki trusted dynamic import path'lerini
okur. Web agent seçenekleri, CLI validation, fallback chain ve Telegram default
agent aynı registry/config kaynağını kullanır.

Fallback adapter içinde recursive değildir. Orchestrator her denemeyi normalize
eder, policy'yi değerlendirir ve sonraki agent'ı ayrı attempt olarak çalıştırır.
Claude başarısız olup Codex başarılı olursa completing agent `codex` olur.

## 7. Agent CLI commands actually detected

Bu sürümler ve non-interactive contract'lar implementasyon sırasında yerel
`--help`/version çıktılarıyla doğrulandı. Model API/network çağrısı yapılmadı.

### Claude Code

- Agent: Claude Code
- Version: `2.1.228 (Claude Code)`
- Executable: `/home/vest/.local/bin/claude`
- Verified command: `claude --print --output-format text <prompt>`
- Supported: Evet
- Notes: Çalışma dizini subprocess `cwd` ile project path'e ayarlanır.

### Antigravity

- Agent: Antigravity
- Version: `1.1.12`
- Executable: `/home/vest/.local/bin/agy`
- Verified command: `agy --output-format text --print <prompt>`
- Supported: Evet
- Notes: Çalışma dizini subprocess `cwd` ile project path'e ayarlanır.

### Codex

- Agent: Codex
- Version: `codex-cli 0.147.0`
- Executable: `/home/vest/.nvm/versions/node/v22.23.2/bin/codex`
- Verified command: `codex exec --cd <project> --color never <prompt>`
- Supported: Evet
- Notes: Project path açık `--cd` argümanı ile verilir.

Executable yoksa registry/core crash olmaz; adapter
`error_type="unavailable"` içeren controlled failure döndürür.

## 8. Script/plugin architecture

Plugin'ler `scripts/plugins/*/manifest.json` üzerinden discover edilir. Core'da
script adı listesi yoktur.

Zorunlu manifest alanları:

- `name`
- `version`
- `entrypoint` (argv listesi)
- `events`
- `timeout_seconds`
- `failure_policy`: `continue` veya `fail`
- `working_directory`: `plugin`, `project` veya `repository`
- `idempotent`

Opsiyonel alanlar:

- `inputs`
- `outputs`
- `permissions`

`ScriptRegistry` dizin discovery, parse, schema kontrolü ve duplicate-name
kontrolü yapar. Invalid manifest açık hata üretir. `ScriptRunner` `shell=True`
kullanmaz; argv, timeout, stdout/stderr capture ve normalized execution sonucu
sağlar.

Event plugin'e `VIRTUOSO_EVENT_JSON`, proje yolu
`VIRTUOSO_PROJECT_PATH` environment değişkeniyle verilir. V1'de `permissions`
ve `idempotent` alanları descriptive'dir; enforcement ve execution ledger henüz
yoktur.

Örnek destructive olmayan plugin:

- `scripts/plugins/example_plugin/manifest.json`
- `scripts/plugins/example_plugin/run.py`

Bu plugin `task.completed` event'inde yalnız human-readable bir completion
mesajı üretir.

## 9. Event list

Mevcut event yüzeyi:

- `project.created`
- `task.created`
- `task.started`
- `task.failed`
- `task.completed`
- `handoff.created`

`EventDispatcher.subscribe(event_name, handler, critical=..., name=...)` ile
handler kaydedilir. Non-critical handler failure izole edilir ve core workflow'u
çökertmez. Critical failure workflow'u durdurur ve sessiz success yerine
`event_handler_failed` olarak normalize edilir.

Audit logging, script execution ve ileride eklenecek logging/notification
backend'leri bu event yüzeyine subscriber olarak bağlanabilir.

## 10. Locking model

`FileLock` atomic filesystem create kullanır ve lock metadata'sında şunları
tutar:

- owner
- PID
- UTC timestamp
- random ownership token

Release sırasında token doğrulanır. Stale recovery yalnız lock age threshold
aşılmışsa ve PID artık yaşamıyorsa yapılır. Malformed eski lock'ta file age ve
unchanged-content kontrolü kullanılır.

`CoordinationService`, agent execution dahil task workflow'u boyunca project
lock tutar. Böylece aynı projede iki writer eşzamanlı task state/handoff/log
değiştiremez. Task-scoped lock altyapısı daha ince paralellik için mevcuttur,
ancak bu aşamada full worktree parallelism uygulanmamıştır.

Runtime lock'lar `.ai/locks/` altındadır, Git'e alınmaz ve durable project
history sayılmaz.

## 11. Git/VCS model

`VCSAdapter` interface'i aşağıdaki yüzeyi tanımlar:

- `status()`
- `snapshot(...)` / `commit(...)`
- gelecekte kullanılmak üzere task workspace lifecycle hook'ları

İlk backend `GitAdapter`'dır. Güvenli minimum policy:

- Yalnız açıkça seçilen durable `.ai` coordination dosyaları commit edilir.
- `.ai/assets/` ve `.ai/locks/` snapshot dışında tutulur.
- Agent'ın ürettiği source-code değişiklikleri otomatik commit edilmez.
- `git commit --only -- <paths>` kullanılarak daha önce stage edilmiş unrelated
  kullanıcı dosyalarının coordination commit'ine girmesi önlenir.
- Unrelated staged değişikliklerin index state'i korunur; bu davranış testlidir.
- Branch/worktree isolation bu refactor'da bilinçli olarak ertelenmiştir.

Repository başlangıçta commitsiz olduğu için secret/cache/generated artifact
kontrolünden sonra güvenli initial baseline commit'i oluşturulmuştur. Destructive
Git komutu kullanılmamıştır.

## 12. Gateway changes

### Web

- Root `server.py` compatibility entrypoint olarak kalır.
- Gerçek uygulama `virtuoso/gateways/web.py` içindedir.
- HTTP input ortak `CoordinationService` çağrısına dönüştürülür.
- Gateway doğrudan task dosyası yazmaz ve raw orchestrator subprocess başlatmaz.
- Agent listesi `AgentRegistry` üzerinden gelir.
- Default host `127.0.0.1`'dir.
- Non-loopback bind için `VIRTUOSO_ALLOW_EXTERNAL_WEB=true` gerekir.
- Upload size default'u 10 MiB'dir ve `VIRTUOSO_MAX_UPLOAD_BYTES` ile
  değiştirilebilir.
- Upload filename/path project boundary kontrollerinden geçirilir.

### Telegram

- Root `telegram_bot.py` compatibility entrypoint olarak kalır.
- Gerçek gateway `virtuoso/gateways/telegram.py` içindedir.
- Task creation ortak service'e gider.
- Default agent merkezi config'ten gelir.
- `TELEGRAM_BOT_TOKEN` ve `ALLOWED_USER_ID` yalnız Telegram startup sırasında
  zorunludur.

## 13. Security improvements

- Process ve plugin execution argv tabanlıdır; `shell=True` kullanılmaz.
- Project/task path traversal allowed-root resolution ile reddedilir.
- Atomic temp-write, `fsync` ve `os.replace` ile partial metadata/state write
  riski azaltılmıştır.
- JSONL append bir audit lock, tek `os.write` ve `fsync` kullanır.
- Web dış dünyaya default açık değildir.
- Upload boyutu configurable limit ile sınırlandırılmıştır.
- Upload path ve filename project boundary içinde tutulur.
- Secrets yalnız process environment'tan okunur; config/log'a yazılmaz.
- CLI yokluğu crash yerine controlled `unavailable` sonucu üretir.
- Script ve agent timeout'ları enforce edilir.
- Git coordination commit'i unrelated staged değişiklikleri kapsamaz.
- `.gitignore`; `.env`, sanal ortam, cache, bytecode, Node/build/coverage ve
  generic log artifact'larını dışlar; project state'i olan `.ai/log.jsonl`
  özellikle ignore edilmez.

Bu refactor bir sandbox veya plugin permission enforcement sistemi eklemez.
External Web erişimi açılırsa hâlâ ayrı auth katmanı gerekir.

## 14. Tests added

- `tests/test_models.py`: typed model construction ve status değerleri.
- `tests/test_metadata.py`: v1 metadata create/read ve v0 compatibility.
- `tests/test_project_store.py`: project initialization, paths, traversal ve
  legacy dosya koruması.
- `tests/test_task_store.py`: durable task creation, UUID uniqueness, state
  transition'ları, failed state ve task path güvenliği.
- `tests/test_events.py`: subscribe/emit, critical ve non-critical handler
  failure davranışı.
- `tests/test_scripts.py`: plugin discovery, duplicate/invalid manifest ve
  ScriptRunner timeout/result davranışı.
- `tests/test_process.py`: subprocess output, exit, cwd ve timeout normalization.
- `tests/test_agents.py`: registry, adapter availability/capability ve controlled
  unavailable CLI.
- `tests/test_orchestrator.py`: attempts, fallback policy, failed persistence ve
  gerçek completing agent doğruluğu.
- `tests/test_locking.py`: acquisition, collision, ownership ve stale recovery.
- `tests/test_git_adapter.py`: safe status/snapshot ve unrelated staged change
  protection.
- `tests/test_audit.py`: normalized JSONL writes, append behavior ve legacy
  record parsing.
- `tests/test_configuration.py`: config defaults, overrides ve external Web
  opt-in validation.
- `tests/test_gateways.py`: gateway input validation ve registry-driven agent
  yüzeyi.
- `tests/test_task_service.py`: ortak service workflow'u, locks, event/audit,
  success/failure ve handoff.
- `tests/test_smoke.py`: Web import/startup, Telegram config validation, project
  init, fake success/failure execution, script hook ve safe Git davranışı.
- `tests/fakes.py`: network/API çağrısı yapmadan orchestrator test eden fake
  adapter'lar.

Gerçek vendor model/API çağrıları testlere dahil edilmemiştir.

## 15. Test results

### Full automated suite

- Komut: `python3 -m unittest discover -s tests -v`
- Sonuç: `56 tests`, `OK`, restricted sandbox socket kısıtı nedeniyle `1 skipped`.

### Loopback Web smoke

- Komut:
  `VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest discover -s tests -p 'test_smoke.py' -v`
- Sonuç: Sandbox dışında gerçek loopback socket ile `5 tests`, `OK`.

### Static/config checks

- Python AST parse: başarılı.
- JSON config/manifest parse: başarılı.
- Bash syntax check: başarılı.
- Runtime dependency constraint kontrolü: başarılı.
- Final implementation commit'inde Git state: clean, branch `master`.

## 16. Git commits created

- `40451aa` → `chore: establish initial virtuoso baseline`
- `8458af2` → `refactor: introduce package models and ai metadata`
- `90ff9f7` → `refactor: add durable stores events and script plugins`
- `ff84a64` → `refactor: decouple agents processes and fallback policy`
- `84645ff` → `refactor: add locking vcs services and safe gateways`
- `1d19bdc` → `test: document and verify extensible architecture`

Bu commit'ler logical phase grupları halinde oluşturuldu; destructive Git
operation kullanılmadı. Bu raporun eklenmesi ayrı bir dokümantasyon değişikliğidir.

## 17. Files added

Ana eklenen dosya grupları:

- Mimari/doküman: `ARCHITECTURE.md`, `IMPLEMENTATION_REPORT.md`,
  `docs/decisions/0001-*.md` ... `0005-*.md`.
- Dependency/config: `requirements.txt`, `requirements-dev.txt`,
  `config/agents.json`.
- Package root: `virtuoso/__init__.py`, `virtuoso/bootstrap.py`,
  `virtuoso/configuration.py`, `virtuoso/process.py`.
- Core: `virtuoso/core/models.py`, `events.py`, `orchestrator.py`,
  `task_service.py` ve package init.
- Agent: `virtuoso/agents/base.py`, `registry.py`, `claude.py`, `codex.py`,
  `antigravity.py` ve package init.
- Storage: `virtuoso/storage/filesystem.py`, `metadata.py`, `project_store.py`,
  `task_store.py`, `locking.py`, `audit.py` ve package init.
- Script: `virtuoso/scripts/registry.py`, `runner.py` ve package init.
- VCS: `virtuoso/vcs/base.py`, `git.py` ve package init.
- Gateway: `virtuoso/gateways/web.py`, `telegram.py` ve package init.
- Plugin örneği: `scripts/plugins/example_plugin/manifest.json`, `run.py`.
- Tests: `tests/fakes.py` ile tüm `tests/test_*.py` dosyaları.
- Project metadata:
  `projects/esp32-ile-rfid-takip/.ai/meta.json` ve
  `projects/hikaye-anlatici-bir-mobil/.ai/meta.json`.

## 18. Files modified

Baseline'a göre değiştirilen mevcut dosyalar:

- `.gitignore`: secret/cache/build/runtime lock ignore kuralları.
- `orchestrator.py`: package orchestrator'a yönlenen compatibility CLI wrapper.
- `server.py`: package Web gateway'ine yönlenen compatibility wrapper.
- `telegram_bot.py`: package Telegram gateway'ine yönlenen compatibility wrapper.
- `start_system.sh`: dependency install failure'ını gizlemeyen reproducible
  manifest kullanımı.
- `rapor.md`: pre-refactor tarihsel analiz olduğuna dair banner/link.

Mevcut `.ai/CONTEXT.md`, `conventions.md`, `handoff.md`, `log.jsonl` ve legacy
task Markdown dosyaları değiştirilmedi.

## 19. Backward compatibility risks

- Root entrypoint isimleri korunmuştur fakat internal implementation import
  sınırları değişmiştir; eski kod root modüllerdeki private class/function'ları
  import ediyorsa uyumsuzluk yaşayabilir.
- Yeni task'lar directory-based v1 formatındadır. Yalnız flat
  `.ai/tasks/task_*.md` glob'u yapan external araçlar yeni task'ları göremez.
- Project lock, önceki eşzamanlı davranışı serialize eder; aynı proje üzerindeki
  ikinci writer timeout/collision görebilir.
- Web dış bind artık explicit opt-in ister; daha önce `0.0.0.0` default'una
  güvenen deployment config güncellemelidir.
- Agent config dynamic import path'leri trusted local config kabul eder; yanlış
  path startup/registry validation error üretir.
- Plugin registry gateway startup/bootstrap sırasında discovery yapar; yeni
  plugin için çalışan process'in restart edilmesi gerekir.
- Legacy JSONL okunur ancak v0 kayıtları memory'de normalize edilir; eksik eski
  alanlar gerçek v1 değerleri gibi varsayılmaz.

## 20. Known remaining problems

- Process/gateway crash sonrasında `running` kalan task'ları otomatik orphan
  recovery yapan persisted supervisor yoktur.
- Full worktree/branch isolation olmadığı için project lock güvenliği paralel
  agent throughput'unu sınırlar.
- Web'de multi-user authentication/authorization yoktur; yalnız safe local bind
  default'u vardır.
- Plugin `permissions` enforcement'ı ve idempotence execution ledger yoktur.
- Background gateway task failure'larının operator-facing görünürlüğü sınırlıdır.
- Critical hook failure audit semantiği daha ayrıntılı hale getirilebilir.
- Windows/platform CI doğrulaması yoktur.
- Launcher bir process supervisor değildir.
- Vendor CLI contract'ları help/version ile doğrulandı fakat live API smoke
  opt-in testi yoktur.
- `decisions/` filesystem contract'ı korunur; typed `DecisionStore` henüz yoktur.
- Repository root'undaki olası `.ai` coordination alanı active project store
  olarak kullanılmaz; contract `projects/<project>/.ai` üzerindedir.

## 21. Things deliberately NOT implemented

- Rewrite from scratch
- Kafka, Redis, Celery, database veya external broker
- Microservice/Kubernetes deployment
- Full worktree parallelism
- Agent source-code changes için otomatik commit
- Otomatik branch management veya remote push
- Plugin marketplace/package installer
- Plugin process sandbox/OS permission enforcement
- Multi-user Web auth sistemi
- Büyük migration framework
- Vendor agent'lara gerçek network/API test çağrısı
- Task cancel/resume supervisor

Bu seçimler sistemi local-first, boring, predictable ve mevcut ölçeğe uygun
tutmak için bilinçlidir.

## 22. How to add a new agent

Örnek: Gemini adapter eklemek.

1. `virtuoso/agents/gemini.py` oluştur ve `BaseAgentAdapter`'ı extend et.
2. Yalnız vendor'a özel `build_command(...)` ve gerekiyorsa version/capability
   davranışını adapter içinde tanımla.
3. Örnek command construction:

   ```python
   from pathlib import Path
   from virtuoso.agents.base import BaseAgentAdapter

   class GeminiAdapter(BaseAgentAdapter):
       def build_command(
           self, executable: str, prompt: str, project_path: Path
       ) -> list[str]:
           return [executable, "--non-interactive", prompt]
   ```

4. `config/agents.json` içindeki `agents` map'ine ekle:

   ```json
   "gemini": {
     "adapter": "virtuoso.agents.gemini:GeminiAdapter",
     "display_name": "Gemini",
     "enabled": true,
     "executable": "gemini",
     "timeout_seconds": 900,
     "fallback": [],
     "fallback_on": []
   }
   ```

5. Local executable için `--help` ve version contract'ını doğrula.
6. Adapter/registry/unavailable CLI testlerini ekle.
7. Gateway'i restart et; Web ve Telegram listesi registry'den güncellenir.

Core orchestrator, Web validation veya Telegram'da agent adı eklenmez.

## 23. How to add a new script

1. `scripts/plugins/<plugin-name>/` dizini oluştur.
2. `manifest.json` ekle:

   ```json
   {
     "name": "security_scan",
     "version": "1.0.0",
     "entrypoint": ["python3", "run.py"],
     "events": ["task.completed"],
     "timeout_seconds": 120,
     "failure_policy": "continue",
     "working_directory": "project",
     "idempotent": true,
     "inputs": {},
     "outputs": {},
     "permissions": []
   }
   ```

3. Entrypoint'i aynı plugin dizinine koy. Event'i
   `VIRTUOSO_EVENT_JSON`'dan, project path'i `VIRTUOSO_PROJECT_PATH`'ten oku.
4. `shell=True` veya manifest dışı implicit command construction kullanma.
5. Registry discovery, invalid manifest, timeout ve failure-policy testlerini
   ekle.
6. Çalışan gateway'i restart ederek plugin registry discovery'yi yenile.

`orchestrator.py`, core veya hard-coded script registry değiştirilmez.

Gerçek akış:

```text
task.completed
      │
      ▼
EventDispatcher
      │
      ▼
ScriptRegistry ──► matching manifest
      │
      ▼
ScriptRunner ──► argv subprocess / timeout / captured result
```

## 24. How to add a new hook/event

Yeni Python handler için:

```python
def notify(event):
    print(event.task_id)

dispatcher.subscribe(
    "task.completed",
    notify,
    critical=False,
    name="notify",
)
```

Yeni event type gerektiğinde:

1. Event adını producer'ın domain sınırında belirle.
2. `Event` modelini mevcut normalized alanlarla oluştur.
3. Core/application service içindeki gerçek state değişikliğinden sonra emit et.
4. Audit logger'ın normalized JSONL kaydını doğrula.
5. Critical/non-critical failure policy'yi açık seç.
6. Subscriber failure isolation testini ekle.
7. Script'lerin kullanacağı event ise yalnız plugin manifest `events` listesine
   yeni event adını ekle.

Yeni logging backend, notification veya automation core'u değiştirmeden event
subscriber olabilir. Yeni bir domain event'i üretmek ise event'in doğduğu
application/core workflow'unda küçük, açık bir değişiklik gerektirir.

## 25. Recommended next architectural improvements

### NEXT_FIXES

- Startup'ta orphan `running` task tespiti ve güvenli blocked/recovery policy.
- Background execution error'larının Web/Telegram/operator'a görünür hale
  getirilmesi.
- Critical event handler failure audit semantiğinin netleştirilmesi.
- Windows/platform CI ve filesystem atomicity/locking testleri.
- `start_system.sh` için küçük process supervision ve exit reporting.
- Opt-in, secret-safe vendor CLI smoke testleri.
- External Web bind açıldığında minimal authentication seçeneği.

### NEXT_ARCHITECTURE

- Aynı project'te güvenli paralellik gerekiyorsa Git worktree/task workspace
  isolation.
- Persisted task supervisor ve cancel/resume/retry lifecycle.
- Plugin idempotence ledger ve permissions policy enforcement.
- Agent/plugin config için explicit schema/version validation araçları.
- `.ai/decisions/` için typed `DecisionStore` ve versioned records.
- `VCSAdapter.create_task_workspace()` / `cleanup_task_workspace()` gerçek
  implementasyonları.
- Birden fazla logging backend için config-driven subscriber wiring.

### NEXT_FEATURES

- Task status, attempts, completing agent ve audit log dashboard'u.
- Retry, cancel ve resume operator kontrolleri.
- Agent availability/version/capability paneli.
- Yeni Gemini/Cursor/IDE agent adapter'ları.
- Notification plugin'leri.
- Decisions görüntüleme/yazma UI'ı.
- Project bazlı agent, timeout, fallback ve hook policy ayarları.
