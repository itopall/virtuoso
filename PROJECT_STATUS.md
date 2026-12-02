# Proje durumu

Bu dosyayı projede çalışan ajanlar günceller. Yalnızca gerçekten açık ve doğrulanmış maddeleri ekleyin. GitHub issue veya milestone olarak zaten takip edilen işleri burada tekrar etmeyin.

## Yapılacak

<!-- Açık, etiketlenmemiş işler gerekiyorsa: - [ ] Kısa görev -->
- [ ] Operatör: master dal korumasında `unittest` (iki matris ayağı), `typecheck` ve `invariants` zorunlu kontrol olsun
- [ ] Operatör: Dependabot haftalık güncelleme (`github-actions` ve `pip` / `requirements-ci.txt`)

## Eksik

<!-- Doğrulanmış hata, engel veya eksikler gerekiyorsa: - [ ] Kısa açıklama -->

## Yol haritası

<!-- Planlanan somut hedefler gerekiyorsa: - [ ] Kısa hedef -->
- [ ] ADR 0030: Skill Bundle **Accepted (conditional)** (Phase 24E, varsayılan `off`). Codex Skill modu kabul edildi; aktivasyon yalnızca operatör onayıyla `docs/pilot/SKILL_BUNDLE_ACTIVATION.md` üzerinden. Claude Skill modu kapalı (`enforcement_unverified`, sürüm izin listesi `2.1.332`); açmak için test edilmiş sürüm + canlı L2 + ADR incelemesi gerekli. O2 yalnızca tek operatörlü host için kabul; çok kullanıcılı ortamda ayrı servis kullanıcısı gerekli
- [x] Yeni Claude Code oturumunda `CLAUDE.md` → `AGENTS.md` yüklemesinin doğrulanması (2026-12-01, masaüstü Code oturumu: `@AGENTS.md` içeriği proje talimatı olarak yüklendi)
- [x] M4: Web görev ve review formları için opt-in Post/Redirect/Get (`response_mode=html`)
- [x] M4: Publish formlarına (proposal/preflight/authorize/publish/cancel) Post/Redirect/Get ve aşama gösterimi
- [x] M4: Canlı görev sayfası `/tasks/{p}/{id}/live` (run, olaylar, redakte log, validation/review/snapshot; aktifken otomatik yenileme)
- [ ] M4: Canlı sayfaya karar butonları (accept/rework/reject) — şu an panodaki satırdan
- [ ] M4: Pano için form kaybetmeyen yenileme (ör. yalnızca görev tablosunu yenileme)
- [x] M4: Tarayıcı modunda okunur HTML hata sayfası (HTML route veya `response_mode=html`; API JSON kalır)
- [x] V1: TCP Web API için Host + Origin koruması (CSRF / DNS rebinding; `virtuoso/gateways/browser_guard.py`)
- [x] V1: Redaksiyon boşlukları (çıplak Telegram token, `Authorization: Basic`, PEM blokları, boşluklu tırnaklı değerler)
- [x] V1: Kullanıcı düzeyinde Ubuntu kurulum/yükseltme betiği (venv + systemd --user + .desktop, veriyi yerinde korur)
- [x] V2: Modern Desktop Shell (PySide6 koyu tema, sol navigasyon, dashboard, görev oluşturma ve gerçek servis telemetrisi)
- [x] V2: UI/UX Rework (Koyu DAG arka planı, bağımsız geniş çalışma alanı, kaydırılabilir görev detayı, okunabilir ajan tabloları ve 1200x750 / 1440x900 / 1920x1080 desteği)
- [x] V2: Final Layout Fix (Responsive Projects yerleşimi, açılır/kapanır detay çekmecesi, tek kompakt KPI kartları, sıfır yatay kırpılma)
- [x] V2: Interactive Workflow Canvas (Gerçek görevlerden interaktif DAG kanvası, ajan/durum/attempt/validation rozetleri, tıklama ile detay drawer açılışı, zoom/pan/fit/otomatik yerleşim, boş grafikte onboarding görünümü)
- [x] V2: Review Studio (Yan yana ve birleşik Git diff inceleme, satır numaraları ve renklendirme, değişen dosyalar listesi, validation ve snapshot gösterimi, canonical ACCEPT/REWORK/REJECT kararları ve ayrık publish koruması)
- [x] V2: Modern Agent Control Center (Claude Code, Codex ve Antigravity filo kartları, güvenli CLI/oturum denetimi, token kullanımı, kayıtlı kota hataları ve fallback zinciri görselleştirmesi, doğrulanabilir kota şeffaflığı ve ajan bazlı oturum filtreleme)
- [x] V2: Live Execution Studio (3 kolonlu canlı yürütme stüdyosu, sol panelde görev ve ajan oturumları, merkezde ANSI/monospace canlı terminal ve STDOUT/STDERR/Olaylar/Validation geçişi, sağ panelde ajan/model/attempt/PID/heartbeat/uptime telemetrisi, kota aşımı ve fallback zaman çizelgesi, performans koruması, log arama ve Review Studio'ya doğrudan geçiş)
- [x] V2: Desktop UI Layout Critical Fix (Sağ görev detay drawer'ı varsayılan kapalı ve toggle edilebilir, sol proje/görev paneli ve alt log paneli açılır/kapanır, stüdyolar merkezi tam doldurur, Agent Control Center metin çakışmaları QFormLayout ile giderildi, 1366x768, 1440x900 ve 1920x1080 X11 oturumlarında sıfır taşma ve tam erişilebilirlik doğrulandı)
- [x] V2: Desktop okunabilirlik ve sadeleştirme (Görev detayında özet kart + ayrı kaydırılabilir hata özeti + varsayılan kapalı "Teknik Ayrıntılar"; iki satırlı görev listesi ve tooltip; ikincil eylemler "⋯ Diğer" menüsünde; kanıt: docs/v2_readability_evidence)
- [x] V2: Narrow-Screen Overlay Drawer Fix (Dar ekranlarda sağ görev detayı merkez alan üzerinde overlay drawer olarak açılır, kanvas boyutu ve zoom seviyesi korunur, dikey kaydırılabilir panel ve kırpılmayan kompakt araç çubuğu menüsü, 1366x768, 1440x900 ve 1920x1080 X11 ortamlarında doğrulandı)
- [x] Agent-box (#34): PR #35–#42 master'da. Masaüstü kurulumda `VIRTUOSO_AGENT_BOX=required` + `VIRTUOSO_AGENT_RUN_HOMES=on` ile doğrulandı (gerçek görev worktree'si, model çağrısız): ajan yalnız kendi worktree'sini görüyor; ev dizini, env dosyası, diğer projeler ve Virtuoso API'si erişilemez; internet açık. Varsayılan hâlâ `off`; açık riskler ADR 0029'da (`slirp --enable-sandbox` yok, config kontrolü/git yarışı, `bwrap` 0.6.1 `--disable-userns` yok). Sıradaki: #13 pilotu.
- [x] Agent-box canlı iki ajanlı doğrulama (#47, PR #48 & PR #53): `VIRTUOSO_AGENT_BOX=required` + `VIRTUOSO_AGENT_RUN_HOMES=on` ile T1 (`codex`) → T2 (`claude-code`) 2/4 canlı çağrı, canonical validation/snapshot/`ACCEPT`, yerel `PlanPublishService` publish (`0bdee93`) ve bağımsız klon `unittest` (8/8) doğrulandı; #50/#52 PR #53 ile, #54 PR #56 ile, #49 (`VIRTUOSO_AGENT_POLICY_BASELINE=desktop` + fail-closed pilot doğrulaması + masaüstü kurulum) PR #58 ile, #51 (attempt/run/validation/audit kayıtlarına path-free `box_evidence` kanıtı) `feat/issue51-box-evidence` PR'ı ile çözüldü; ADR 0029 riskleri ve varsayılan `off` sürüyor.
- [x] Masaüstü P0-2 redaksiyon ve API sınırı (#91, #76; PR #101): görev hata metinleri gösterimden önce redakte ediliyor; Ajan Kontrol Merkezi diskten okumuyor ve UI thread'inde `subprocess` çalıştırmıyor, telemetri ve CLI yoklaması `GET /agents/telemetry` ve `GET /agents/{agent}/probe` üzerinden daemon'da. Ajan kartları ve kota paneli artık yalnız kayıtlı kota geçmişini gösteriyor (#104, PR #106). Kurulum varsayılanı UDS + `SO_PEERCRED` (#103, PR #107; ADR 0034).
- [x] Cleanup: kabul edilmiş salt okuma no-change görev worktree'leri artık `cleanup_history_not_terminal` olarak takılmıyor (#89, PR #115). Preserve-first `accepted_read_only_task_workspace` retention kategorisi varsayılan `eligible: false`; eski `retention.json` dosyalarında eksikse silinmez olarak yüklenir. Kurulu masaüstü servisi 2026-12-01'de `9126c6a` sürümüne yükseltildi (#109, #114, #115 dahil; Unix socket, `/health` 200, 402 proje dosyası yedeklenip değişmediği doğrulandı).
- [x] Görev oluşturma ön kontrolü: worktree modunda var olan bir proje kendi Git deposunun kökü değilse (#44, PR #116) ya da deposunda henüz commit yoksa (#119, PR #120) görev oluşturma anında okunur mesajla reddediliyor (`ProjectNotGitRepository` / `ProjectHasNoCommits`; Web/API 400, masaüstü sunucu mesajını gösterir). Yeni projelerin otomatik `git init` + ilk commit akışı ve shared mod değişmedi. Kurulu masaüstü servisi 2026-12-01'de `d704f15` → `350a404` sürümüne yükseltildi (#119 dahil; Unix socket, `/health` 200, 402 proje dosyası yedeklenip değişmediği doğrulandı; `previous` = `d704f15`).
- [x] Kullanılmayan reviewer sınırı kaldırıldı (#124, PR #126): `virtuoso/core/reviews.py` (`Reviewer`, `ReviewContext`, `OperatorDecision`) hiçbir yerden kullanılmıyordu; otomatik review rolü `virtuoso/core/advisory_review.py` içindeki `AdvisoryReviewer` portunda. `ARCHITECTURE.md` bu porta atıf yapıyor; tarihsel uygulama raporları değiştirilmedi.
- [x] Masaüstü görev detayında salt okuma raporu (#111, PR #127; #88 P1-1): salt okuma görevlerde "SALT OKUMA RAPORU" bölümü daemon'un `read_only_report` çıktısını istemcide yeniden redakte edip 20.000 karakterle sınırlayarak gösteriyor; rapor yoksa/bozuksa loglara yönlendiriyor. Daemon, Web ve Telegram değişmedi; gerçek daemonla uçtan uca deneme yapılmadı.
- [x] Review Studio'da snapshot ve yeniden doğrulama (#112, PR #130; #88 P1-1): doğrulama kartında "Yeniden doğrula" ve "Snapshot al" düğmeleri daemon'un `POST /workspaces/{p}/{id}/revalidate` ve `/snapshot` uç noktalarını çağırıyor; düğmeler ön koşullar sağlanınca etkin, son kararı daemon veriyor, ret mesajı redakte gösteriliyor. Daemon, Web ve Telegram değişmedi; gerçek daemon ve workspace ile uçtan uca deneme yapılmadı.
- [x] Masaüstü Ayarlar'da yeniden bağlanma, politika tabanı ve kutu kanıtı (#113, PR #132; #88 P1-1): "Bu Adrese Bağlan" `/health` yoklaması başarılıysa paylaşılan istemciyi yeniden yapılandırıyor (socket yolu öncelikli, ADR 0034); salt okunur `GET /operations/policy` (`OBSERVABILITY_READ`) politika tabanını, dağıtım profilini ve `agent_box` modunu yalnız adlarla veriyor; görev ayrıntısındaki "Kutu" satırı denemenin `box_evidence` kanıtını gösteriyor. Çalışan masaüstü uygulamasında elle deneme yapılmadı.
- [x] Masaüstü plan onayı yüksek etki onayını artık sabit göndermiyor (#88, PR #134): `approve_plan` `high_impact_acknowledged` alanını yalnız açık onayda gönderiyor; plan onayı önce soruluyor, daemon `accepted_node_change_acknowledgement_required` ile reddederse kabul edilmiş düğümlerin değişeceği ayrıca uyarılıp ikinci onayla tek kez yeniden gönderiliyor. Daemon, Web ve Telegram değişmedi; gerçek daemon ve gerçek yeniden planlama ile deneme yapılmadı.
