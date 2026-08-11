# SUPERVISOR IMPLEMENTATION REPORT

Bu rapor, Virtuoso'nun ikinci kontrollü geliştirme turunda eklenen persisted
Task Supervisor, crash/orphan recovery, retry, cancel, resume ve operator
visibility değişikliklerini belgeler. Baseline commit `8b22a21`, bu turun son
implementation commit'i `12c5515`'tir.

## 1. Summary

Virtuoso task execution lifecycle'ı gateway-local background callback modelinden
filesystem-persisted, restart-safe ve tek-owner supervisor modeline taşındı.
Mevcut agent registry, orchestrator fallback, event/plugin/VCS sınırları, root
entrypoint'ler ve `.ai` v0/v1 contract'ı korundu.

Yeni sistem:

- queued task'ları gateway request'inden bağımsız çalıştırır,
- her gerçek agent attempt'i için durable run kaydı tutar,
- PID ve atomic heartbeat ile process ownership'i izler,
- dead PID + stale heartbeat + live project owner yokluğu şartıyla orphan bulur,
- belirsiz recovery'de default olarak task'ı `blocked` yapar,
- temporary failure taxonomy'si ve retry budget ile automatic retry yapabilir,
- operator'a durable Cancel, Retry ve Resume operasyonları sunar,
- Web ve Telegram'da task state/run görünürlüğü sağlar,
- aynı projects root'ta duplicate supervisor ve aynı task'ta duplicate claim'i
  engeller.

Automatic retry default'u `0`, orphan policy default'u `blocked` bırakıldı.
Böylece belirsiz bir crash sonrası agent'ın kaynak kod değişiklikleri ikinci kez
uygulanmaz.

## 2. Files added

- `virtuoso/core/supervisor.py`: `TaskSupervisor`, `DurableRunTracker`, process
  ownership ve recovery algoritması.
- `tests/test_supervisor.py`: claim, heartbeat, orphan, retry, cancel, resume,
  lock ve restart testleri.
- `docs/decisions/0006-persisted-supervisor-and-recovery.md`: mimari karar kaydı.
- `SUPERVISOR_IMPLEMENTATION_REPORT.md`: bu devir raporu.

## 3. Files modified

- `ARCHITECTURE.md`: supervisor ve lifecycle contract'ları.
- `virtuoso/core/models.py`: yeni task/run status ve backward-compatible alanlar.
- `virtuoso/storage/task_store.py`: run persistence, transition, retry, cancel,
  resume ve orphan operations.
- `virtuoso/process.py`: `Popen`, PID callback, heartbeat, timeout ve terminate /
  kill cancellation.
- `virtuoso/agents/base.py`: opsiyonel vendor-independent `ProcessControl`.
- `virtuoso/core/orchestrator.py`: durable run tracker ve cancel-aware
  finalization; fallback davranışı korunur.
- `virtuoso/core/task_service.py`: operator API, task visibility, automatic
  retry/recovery ve duplicate claim guard.
- `virtuoso/core/events.py`: lifecycle audit event sabitleri.
- `virtuoso/storage/locking.py`: public PID liveness ve stale lock reacquire fix.
- `virtuoso/configuration.py`: supervisor config/default validation.
- `virtuoso/bootstrap.py`: service/supervisor composition.
- `virtuoso/gateways/web.py`: non-blocking submit, lifespan supervisor, dashboard
  ve operator endpoints.
- `virtuoso/gateways/telegram.py`: queued submit ve operator commands.
- `tests/fakes.py`: controlled fake/script adapters.
- `tests/test_configuration.py`, `test_gateways.py`, `test_process.py`,
  `test_smoke.py`, `test_task_store.py`: yeni reliability coverage.

Root `orchestrator.py`, `server.py`, `telegram_bot.py`, `start_system.sh` ve
mevcut project `.ai` verileri değiştirilmedi.

## 4. Final task state machine

```text
                         ┌──────────────────────────────┐
                         │                              │
                         ▼                              │
queued ─────────────► running ───────────────► succeeded
  ▲                      │
  │                      ├───────────────────► failed ───────┐
  │                      │                                   │ Manual Retry
  │                      ├───────────────────► blocked ──────┤ / Resume
  │                      │                                   │
  │                      ├──► cancel_requested ─► cancelled ─┘
  │                      │
  │                      └───────────────────► retry_wait
  │                                                   │
  └───────────────────────────────────────────────────┘
                         retry due
```

Geçerli operator dönüşleri:

- `failed -> queued`: Manual Retry
- `blocked -> queued`: Manual Retry veya Resume
- `cancelled -> queued`: Resume
- `retry_wait -> queued`: retry zamanı geldiğinde supervisor

`succeeded` task default olarak tekrar çalıştırılamaz. Tüm unsupported
transition'lar `InvalidTaskTransition` üretir.

## 5. Supervisor architecture

```text
Web / Telegram / CLI submit
             │
             ▼
      CoordinationService
             │ persist queued
             ▼
 projects/<project>/.ai/tasks/
             ▲
             │ poll / recover / claim
             │
      ┌──────┴────────┐
      │ TaskSupervisor│
      └──────┬────────┘
             │ project lock + task claim
             ▼
        Orchestrator
       ┌─────┴──────────┐
       │ fallback policy│
       ▼                ▼
 AgentRegistry     DurableRunTracker
       │                │
       ▼                ├── PID / heartbeat
 AgentAdapter           └── run finalization
       │
       ▼
 ProcessRunner ──► vendor process
```

Supervisor vendor agent isimlerini veya CLI argv'lerini bilmez. Orchestrator
fallback tek execution içindeki adapter seçimidir; supervisor retry yeni bir
execution scheduling kararıdır.

Web FastAPI lifespan ve Telegram main supervisor ownership almaya çalışır.
Projects-root lock yalnız bir process'in worker olmasına izin verir.

## 6. Durable run record

Her agent attempt'i şu path'te ayrı kayıt taşır:

```text
.ai/tasks/<task-id>/runs/<run-id>.json
```

Gerçek schema örneği:

```json
{
  "agent": "codex",
  "attempt": 2,
  "error_type": null,
  "exit_code": null,
  "finished_at": null,
  "heartbeat_at": "2026-08-12T10:15:30.000000+00:00",
  "owner_pid": 42000,
  "pid": 42017,
  "run_id": "run_0123456789abcdef0123456789abcdef",
  "started_at": "2026-08-12T10:15:00.000000+00:00",
  "status": "running",
  "task_id": "task_fedcba9876543210fedcba9876543210"
}
```

Run status değerleri: `starting`, `running`, `succeeded`, `failed`,
`cancel_requested`, `cancelled`, `orphaned`.

`attempts/attempt_NNN.json` formatı korunur. Retry/fallback yeni run ve attempt
kaydı oluşturur; eski kayıt overwrite edilmez.

## 7. Heartbeat model

- `DurableRunTracker`, gerçek vendor command başladığında child PID'yi yazar.
- `ProcessRunner`, process beklerken configured interval'da heartbeat callback
  çalıştırır.
- Default heartbeat interval'ı 30 saniyedir.
- Her `heartbeat_at` güncellemesi atomic JSON write kullanır.
- Version probe PID'si run kaydı sayılmaz; actual agent command PID'si kaydedilir.
- Heartbeat her saniye yazılmaz; disk churn configurable interval ile sınırlıdır.
- Process finalization son heartbeat ve finished timestamp'i yazar.

Persisted heartbeat update gerçek local subprocess ile test edilmiştir.

## 8. Orphan detection algorithm

1. Supervisor tüm project'lerdeki durable v1 task state'lerini tarar.
2. Yalnız `status == running` task'ı değerlendirir.
3. `active_run_id` ile run record'u okur; missing yeni alanlarda safe fallback
   kullanır.
4. Run child PID canlıysa task yeniden çalıştırılmaz; heartbeat age tek başına
   orphan kanıtı değildir.
5. Child PID dead/missing ise project lock metadata'sı incelenir.
6. Project lock owner PID canlıysa workflow sonucu yazılıyor olabilir; recovery
   yapılmaz.
7. Run heartbeat'i, yoksa task timestamp/file mtime'ı kontrol edilir.
8. Timestamp `orphan_after_seconds` threshold'undan yeni ise beklenir.
9. Ancak dead/missing child + no live project owner + stale heartbeat birlikteyse
   `task.orphaned` emit edilir.
10. Eski run `orphaned` olarak kapatılır; recovery policy uygulanır ve
    `task.recovered` emit edilir.

Canlı PID bulunan task için duplicate execution testi vardır.

## 9. Orphan recovery policy

Desteklenen policy'ler:

- `blocked` (default): Task operator görünürlüğü için `blocked` olur. Otomatik
  execution başlamaz.
- `retry` (explicit opt-in): Yalnız `retry_count < max_retries` ise
  `retry_wait` schedule edilir. Bütçe yoksa task `blocked` olur.

Orphan retry fixed delay'e uyar. Attempt/run/audit geçmişi korunur. Recovery
kararında process'in ne yaptığı bilinmediğinden güvenli default BLOCK'tur.

## 10. Retry semantics

### Automatic retry

- Supervisor tarafından final failed outcome sonrasında değerlendirilir.
- Retryable taxonomy: `timeout`, `temporary_failure`, `rate_limit`, `quota`.
- Default non-retryable: `invalid_task_path`, `invalid_agent`, `unavailable`,
  configuration/tracking errors, arbitrary `nonzero_exit`.
- `max_retries`, `retry_count`, `next_retry_at`, `last_failure_type` durable
  state'te tutulur.
- Fixed `retry_delay_seconds` kullanılır.
- Default `max_retries=0`; automatic retry kapalıdır.

### Manual retry

- Operator'ın explicit kararıdır.
- `failed` veya `blocked` task'ı hemen `queued` yapar.
- Retry count artar; eski attempts/runs silinmez.
- `succeeded`, `running`, `cancelled` gibi unsupported state'ler reddedilir.
- Automatic budget kararıyla orchestrator fallback birbirine karıştırılmaz.

Fallback + supervisor retry interaction üç ayrı run/attempt ile test edilmiştir.

## 11. Cancel semantics

Durable iki aşama:

```text
running -> cancel_requested -> cancelled
```

1. Operator service çağrısı task lock altında `cancel_requested` yazar ve active
   run kaydını günceller.
2. Duplicate cancel request idempotent'tir.
3. `ProcessRunner` durable state'i poll eder.
4. Önce `terminate()`, sonra `cancel_grace_seconds` beklenir.
5. Process bitmezse `kill()` uygulanır.
6. Run/task birlikte `cancelled` olarak finalize edilir ve event yazılır.

Race policy:

- Success task lock altında önce persist edilmişse geç cancel reddedilir.
- Cancel request önce persist edilmişse agent success dönse bile final state
  `cancelled` olur.
- Failed/succeeded task cancel edilemez.
- Restart sonrasında dead PID'li `cancel_requested` task cancelled olarak
  tamamlanır.
- POSIX'te surviving orphan PID SIGTERM -> grace -> SIGKILL ile ele alınır.
- Windows'ta arbitrary non-child PID termination desteklenmiş gibi gösterilmez;
  request pending kalır ve explicit error loglanır.

## 12. Resume semantics

Resume, OS process checkpoint resume değildir.

Resume şu anlama gelir:

```text
blocked / cancelled -> queued -> yeni attempt + yeni run
```

Eski OS process devam ettirilmez. Attempt count, run JSON dosyaları, retry count,
last failure metadata ve audit log korunur. `failed` task için Resume yerine
Manual Retry kullanılır. `succeeded` veya `running` Resume reddedilir.

## 13. Lock hierarchy

```text
projects-root supervisor lock
              │
              ▼
project .ai/locks/project.lock
              │
              ▼
task .ai/locks/task-<id>.lock
              │
              ▼
audit .ai/locks/audit.lock
```

- Supervisor lock: aynı projects root için tek polling owner.
- Project lock: mevcut contract korunarak agent execution boyunca tutulur.
- Task lock: claim, transition, run update, cancel/retry/resume serialize eder.
- Audit lock: single-write/fsync JSONL append'i korur.

Cancel task lock kullandığı için agent'ın tuttuğu project lock arkasında tamamen
erişilemez kalmaz. Execution başlamadan queued state project serialization
altında tekrar okunur; concurrent ikinci worker `task_not_runnable` alır ve
adapter'ı başlatmaz.

## 14. New events

- `task.cancel_requested`
- `task.cancelled`
- `task.retry_scheduled`
- `task.retried`
- `task.resumed`
- `task.orphaned`
- `task.recovered`

Mevcut `project.created`, `task.created`, `task.started`, `task.failed`,
`task.completed`, `handoff.created` event'leri korunur. Yeni event'ler existing
EventDispatcher, AuditLogger ve plugin subscriber yüzeyinden geçer. Payload'lara
secret veya full stdout/stderr yazılmaz.

## 15. Configuration

| Setting / environment | Default | Purpose |
|---|---:|---|
| `supervisor_enabled` / `VIRTUOSO_SUPERVISOR_ENABLED` | `true` | Gateway supervisor lifecycle |
| `supervisor_poll_interval_seconds` / `VIRTUOSO_SUPERVISOR_POLL_SECONDS` | `1` | Durable task poll interval |
| `heartbeat_seconds` / `VIRTUOSO_HEARTBEAT_SECONDS` | `30` | Active run heartbeat interval |
| `orphan_after_seconds` / `VIRTUOSO_ORPHAN_AFTER_SECONDS` | `120` | Stale heartbeat threshold |
| `orphan_policy` / `VIRTUOSO_ORPHAN_POLICY` | `blocked` | `blocked` or explicit `retry` |
| `max_retries` / `VIRTUOSO_MAX_RETRIES` | `0` | Automatic retry budget |
| `retry_delay_seconds` / `VIRTUOSO_RETRY_DELAY_SECONDS` | `30` | Fixed retry delay |
| `cancel_grace_seconds` / `VIRTUOSO_CANCEL_GRACE_SECONDS` | `5` | Terminate-to-kill grace |

Invalid policy, negative retry/delay/grace veya non-positive poll/heartbeat/orphan
values startup config error üretir. Existing environment/config sources aynı
önceliği korur.

## 16. Web changes

- `POST /upload` artık task'ı persist edip `status=queued` döndürür; agent
  completion beklemez ve FastAPI `BackgroundTasks` kullanmaz.
- FastAPI lifespan supervisor'ı başlatır ve shutdown'da durdurur.
- Duplicate owner startup'ı fatal değildir; görünür warning üretir.
- Dashboard task ID, project, status, selected/current agent, attempt/retry,
  active PID, heartbeat, update time ve last error gösterir.
- `GET /tasks`: task listesi.
- `GET /tasks/{project}/{task_id}`: state + run history detayı.
- `POST .../cancel`, `.../retry`, `.../resume`: service tabanlı operator actions.
- Button'lar yalnız uygun state'lerde görünür.
- Operator/error alanları HTML-escape edilir; arbitrary stdout/stderr raw HTML
  render edilmez.
- Existing loopback bind ve upload safety contract'ı korunur.

## 17. Telegram changes

- `/tasks`: son 10 task'ın kısa state/project/ID görünümü.
- `/status <task_id>`: task, agent, attempts/retries, PID, heartbeat ve last error.
- `/status` argümansız eski active-project `CONTEXT.md` davranışını korur.
- `/cancel <task_id>`
- `/retry <task_id>`
- `/resume <task_id>`
- Task mesajı artık yalnız durable queued task oluşturur; gateway-local asyncio
  execution başlatmaz.
- `ALLOWED_USER_ID` authorization tüm yeni command'larda korunur.
- Telegram main, supervisor ownership almaya çalışır ve shutdown'da kendi
  ownership'ini bırakır.
- Testlerde Telegram network çağrısı yapılmaz.

## 18. Tests added

### New file

`tests/test_supervisor.py` şu alanları test eder:

- queued execution ve succeeded task'ın tekrar çalışmaması,
- single supervisor lock ve stale owner recovery,
- atomic/future-safe concurrent claim,
- durable run record ve attempt history,
- persisted heartbeat,
- dead PID + stale heartbeat orphan detection,
- live PID duplicate prevention,
- blocked/retry orphan policies,
- retryable/non-retryable taxonomy,
- retry count, max limit ve delay,
- manual retry,
- fallback + supervisor retry ayrımı,
- running process cancellation,
- forced termination,
- duplicate cancel,
- cancel/success race,
- failed/succeeded cancel rejection,
- restart-time `cancel_requested` recovery,
- blocked/cancelled Resume ve unsupported transitions,
- audit events.

### Extended files

- `tests/test_process.py`: PID callback, heartbeat, cooperative cancel ve
  SIGTERM-ignore eden process için forced kill.
- `tests/test_task_store.py`: run schema, linking ve eski v1 missing-field read.
- `tests/test_configuration.py`: safe defaults/overrides/validation.
- `tests/test_gateways.py`: Web list/detail/actions/non-blocking submit/lifespan,
  invalid transitions, HTML escaping; Telegram auth ve operator commands.
- `tests/test_smoke.py`: success + cancel + orphan restart/recovery flow.
- `tests/fakes.py`: API/network kullanmayan fake ve local script adapter'ları.

Gerçek Claude/Codex/Antigravity model çağrısı yapılmadı.

## 19. Full test results

Komut:

```bash
python3 -m unittest discover -s tests -v
```

Sonuç:

```text
Ran 86 tests in 3.357s
OK (skipped=1)
```

Skip yalnız managed sandbox'ın loopback socket yasağıdır.

Gerçek loopback doğrulaması:

```bash
VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 \
python3 -m unittest discover -s tests -p 'test_smoke.py' -v
```

Sonuç:

```text
Ran 6 tests in 0.608s
OK
```

Ek kontroller: `compileall` başarılı, `git diff --check` başarılı. Tüm tests
temporary directories, fake adapters ve local subprocess kullanır.

## 20. Crash/restart smoke result

`test_supervisor_crash_restart_recovery_flow` şu akışı doğruladı:

1. Fake queued task oluşturuldu.
2. Supervisor task'ı çalıştırdı.
3. Task durable `succeeded` oldu.
4. İkinci task için run oluşturuldu.
5. Durable cancel request yazıldı.
6. Restarted supervisor dead PID'yi `cancelled` kapattı.
7. Üçüncü task running + dead PID + stale heartbeat olarak hazırlandı.
8. Yeni supervisor instance restart/recovery çalıştırdı.
9. Default orphan policy task'ı `blocked` yaptı.
10. Eski run/attempt geçmişi korunarak duplicate agent execution oluşmadı.

Sonuç: PASS.

## 21. Git commits

- `cac14ff` → `feat: add durable supervisor execution state`
- `037ea0a` → `feat: add orphan recovery and retry lifecycle`
- `4e35ee8` → `feat: add durable cancel and resume controls`
- `07a0ebc` → `feat: expose supervisor controls in gateways`
- `12c5515` → `test: verify supervisor crash recovery`

Her commit öncesi ilgili/full tests ve staged diff kontrol edildi. Destructive Git
komutu kullanılmadı. Bu rapor ayrı bir documentation commit'i olarak eklenir.

## 22. Backward compatibility

- Root `python orchestrator.py`, `python server.py`, `python telegram_bot.py`
  entrypoint'leri korunur.
- `.ai/meta.json` schema version değiştirilmedi.
- Legacy v0 `CONTEXT.md`, `conventions.md`, `handoff.md`, `log.jsonl`, flat
  `tasks/task_*.md`, `assets/`, `decisions/` okunmaya devam eder.
- Eski v1 `task.md`, `state.json`, `attempts/` korunur.
- New `runs/` yalnız yeni execution sırasında eklenir.
- Eski state dosyalarında missing `updated_at`, `requested_agent`,
  `active_run_id`, retry/error alanları safe default alır.
- Existing Markdown/JSONL/task history migrate veya overwrite edilmez.
- Agent registry, fallback, script plugin, event, audit ve VCS adapter
  architecture korunur.
- Existing sync `CoordinationService.execute_task()` API'si çalışmaya devam eder;
  gateway submit modeli bilinçli olarak queued/supervisor olmuştur.

## 23. Remaining risks

- Supervisor in-process single thread'dir; active vendor task varken gateway
  shutdown, configured stop timeout içinde tamamlanmayabilir. Thread process
  içinde çalışmayı sürdürür; persisted multi-process supervisor değildir.
- Web supervisor owner ölürken Telegram process daha önce ownership alamadıysa
  otomatik standby takeover yapmaz; çalışan process'in supervisor start/restart
  edilmesi gerekir.
- POSIX dışı restart-time arbitrary PID termination standard library ile
  desteklenmez; task görünür `cancel_requested` kalır.
- PID reuse teorik olarak false-live tespiti oluşturabilir; run'da process start
  identity/token doğrulaması yoktur.
- Project execution halen serialize edilir; uzun task aynı project'teki diğer
  queued task'ları bekletir.
- Event handler/plugin idempotence ledger yoktur; crash event side effect'inden
  hemen sonra gerçekleşirse handler'ın çalışıp çalışmadığı kesin bilinmeyebilir.
- Çok dar cancel/completion event race'inde durable state doğru kalırken her iki
  audit event'in görülmesi mümkündür; state authoritative'dir.
- Web hâlâ multi-user auth içermez; safe loopback default'u korunur.
- Malformed task state `iter_tasks` sırasında görünmez olabilir; operator-facing
  quarantine/error index henüz yoktur.

## 24. Deliberately not implemented

- Git worktree parallelism
- Aynı project'te parallel agents
- Capability routing/scoring
- Automatic planner
- Multi-agent DAG/task graph
- Distributed queue/workers
- Redis, Celery, Kafka veya database
- Microservices/Kubernetes/remote execution
- Plugin marketplace
- Complex workflow DSL
- Human approval gates
- WebSocket live logs
- Vendor process checkpoint resume
- Automatic source-code commit
- Full Windows process supervisor

Bu tur yalnız crash-safe task lifecycle reliability alanında tutuldu.

## 25. Recommended next fixes

### NEXT_FIXES

- Active execution sırasında supervisor shutdown semantics'ini netleştir: bounded
  drain, visible shutdown state ve orphan-safe exit.
- Standby gateway'in owner ölünce supervisor lock'u tekrar deneyebilmesini ekle.
- POSIX PID reuse riskini process start-time identity ile azalt.
- Malformed state/run dosyalarını operator'a görünür quarantine listesine al.
- Cancel/completion event ordering için tek atomic finalization event kararı ekle.
- Windows CI ekle ve restart-time cancel limitation'ını platform testleriyle
  sabitle.

## 26. Recommended next architecture

### NEXT_ARCHITECTURE

- Local persisted supervisor process'i gateway lifecycle'ından ayırmayı, mevcut
  filesystem contract'ını bozmadan değerlendir.
- Supervisor ownership lease/heartbeat ekleyerek standby takeover'ı öngörülebilir
  yap.
- Plugin/event handler idempotence ledger'ı run/event ID üzerine kur.
- Task/run schema'larına explicit record schema version ekle; mevcut parser
  defaults'ını koru.
- Operator-facing recovery reason/policy result için typed application model
  oluştur.

Worktree veya distributed queue, gerçek parallelism/scale ihtiyacı oluşmadan bu
aşamada gerekli değildir.

## 27. Recommended next features

### NEXT_FEATURES

- Dashboard'da filter/pagination ve run timeline.
- Explicit operator “mark blocked / acknowledge recovery” kontrolü.
- Retry delay countdown ve recovery reason görünümü.
- Task cancel/retry/resume için confirmation UX.
- Notification plugin'leriyle orphan/cancel/retry alerts.
- Opt-in bounded attempt stdout/stderr download; default HTML render olmadan.

Planner, task graph, capability routing ve remote workers reliability fixes'ten
ayrı, sonraki ürün feature'ları olarak değerlendirilmelidir.
