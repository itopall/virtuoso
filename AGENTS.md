# Proje Pusulası ile çalışma kuralı

Bu depo Proje Pusulası panelinde izlenir. Bu talimat, depoda çalışan yapay zekâ ajanları ve geliştiriciler içindir. Kullanıcının açık talimatları, güvenlik kuralları ve bu deponun daha özel talimatları önceliklidir.

## Çalışmaya başlarken
- README, mevcut proje belgeleri, açık issue ve PR'lar ile kökteki PROJECT_STATUS.md dosyasını incele. Mevcut işi ve kararları anlamadan yeni iş veya durum kaydı oluşturma.
- Kullanıcının istediği işi uygula; kapsamı yalnızca paneli doldurmak için genişletme.

## İş ilerlerken
- Yapılacak somut işleri GitHub issue ile takip et. Doğrulanmış hata, eksik, engel veya risk için `bug`, `hata`, `eksik`, `blocked`, `engel` ya da `risk` etiketi kullan. Planlanan hedef için `roadmap`, `hedef` veya `milestone` etiketi ya da açık milestone kullan. Uygun etiket yoksa maddeyi PROJECT_STATUS.md içinde doğru başlık altında belirt; yeni etiket oluşturmak, yeniden adlandırmak veya silmek kullanıcı onayı gerektirir.
- İnceleme veya birleştirme gerektiren değişiklikleri PR'da tut. Commit ve PR açıklamalarında ne değiştiğini, nedenini ve doğrulama sonucunu açıkça yaz.
- Branch adı `<type>/<issue>-<slug>` biçimindedir; slug değişikliğin ne yaptığını 3–6 sade, küçük harfli, tireyle bağlı kelimeyle ve 50 karakterin altında anlatır: `fix/6-xid-gate` yerine `fix/6-xid-check-reads-log-file`. Yerleşik adlar (`xid`, `yolo`) olduğu gibi kalır, diğer kelimeler açık yazılır.
- Yapılan işi test et veya uygun başka yolla doğrula. Doğrulanmayan bir sonucu tamamlandı diye sunma.

## Çalışma sonunda durum yayını
- Değişiklik, keşfedilen eksik veya plan değişikliği varsa PROJECT_STATUS.md dosyasını güncelle. Yalnızca gerçekten açık maddeleri `## Yapılacak`, `## Eksik`, `## Yol haritası` başlıkları altında `- [ ] Kısa, somut madde` biçiminde yaz. Biten maddeleri kaldır veya `[x]` yap.
- Aynı iş zaten açık issue veya milestone olarak kayıtlıysa durum dosyasında yineleme. Issue/PR durumunu ilerleme ve sonuçla güncelle; biten issue'yu kapat. Kararları ve gerekçeyi ilgili kayıtta kısa ve anlaşılır tut.
- Yayınlanan durum yalnızca GitHub'a gönderildiğinde panelde görünür. GitHub'a gönderme yetkisi yoksa yerel değişiklikleri hazırla ve kullanıcıya panelin henüz güncellenmediğini açıkça söyle.
- Hassas bilgi, token, kimlik bilgisi veya kişisel veri yayınlama. Bilinmeyen durumu tahmin ederek doldurma.

Proje Pusulası bu deponun README ve PROJECT_STATUS.md dosyalarını, açık issue/PR'ları, milestone'ları ve son commit'leri otomatik okur. Panelde elle kayıt girilmesi beklenmez.

## GitHub Actions (CI süresi)
Depo 2026-12-04'ten beri public; standart GitHub runner dakikaları ücretsiz. Yine de tek bir CI çalışması yaklaşık 25-30 dakika sürer, bu yüzden aşağıdaki disiplin geçerli.
- İşler birkaç saniyede ve hiçbir adımı başarısız olmadan düşerse sebep kod değil hesap engelidir (faturalama, harcama limiti): `gh run view <run-id>` notlarını oku, kullanıcıya bildir ve engel kalkana kadar yeniden çalıştırma.
- Push'tan önce ilgili testleri, `ruff` ve `pyright`'ı yerelde çalıştır. CI'ı hata ayıklama aracı olarak kullanma.
- Tam yerel paket (`python3 -B -m unittest discover -s tests`, ~2.000 test) 7-9 dakika sürer: arka planda çalıştır ve beklenen süreyi başlamadan kullanıcıya söyle. Komut ve ortam değişkenlerinin kaynağı `production-tests.yml`'dir.
- Küçük commit'leri tek push'ta topla. Aynı PR'a art arda push, her seferinde yeni bir CI çalışması demektir.
- PR'ı önce **taslak (draft)** aç. Taslak PR'da `production-tests.yml` atlanır. Yerel doğrulama bitince "ready for review" yap; CI o anda tam olarak çalışır.
- Ready'den önce değişen dosyaların `production-tests.yml` içindeki `paths` listesine girip girmediğine bak. Yalnızca listenin dışındaki dosyaları (ör. kökteki `.md` belgeleri) değiştiren bir PR CI tetiklemez; ready yapmak kota harcamaz ve merge için check beklenmez.
- Aynı dosyalara dokunan PR'ları sırayla ilerlet: birini ready yap ve merge et, sonra master'ı diğerine merge et (rebase değil) ve onu ready yap. Birlikte ready yapılırsa ikincisi merge'den sonra CI'ı bir kez daha koşturur.
- Master'a doğrudan push atma; master için tam matrix haftalık `schedule` ile koşar.
- Workflow değiştirirken tetikleyicileri (`on:`) ve matrix boyutunu genişletme. Gerekçesiz yeni tetikleyici veya yeni varyant ekleme.

## Ajan çalışma sınırları
Ayrıntı ve gerekçe: `docs/architecture/agent-integration.md` — sınırlardan birine dokunan bir değişiklik veya kararda önce onu oku.
- **İzole ajan:** Virtuoso görevinde ajan yalnızca görev worktree'sini ve kendi run home'unu görür; bağlam bu depodaki belgeler, issue/PR'lar ve görev istemidir. Global kurallar, Skill'ler, hook'lar ve MCP sunucuları bu çalıştırmalara bilerek taşınmaz (ADR 0029).
- **Hafıza:** Kapalı. Bağlamı depo belgelerinden ve issue/PR kayıtlarından al. Hafıza araçlarının açılması, kullanıcının o iş için verdiği ayrı onayla olur.
- **Cihaz erişimi:** Ajan kutusu LAN'a ve host loopback'ine erişemez. Kamera, Jetson veya başka bir cihaza bağlanan kodu kayıtlı fixture ve mock'larla geliştir ve test et; gerçek cihaz testini operatör kutu dışında yürütür.
- **Worktree:** Virtuoso görevinde sana verilen worktree'de çalış. Dal, worktree, commit ve publish Virtuoso'nun review/publish akışına aittir.
- **Skill yönlendirmesi:** Etkileşimli oturumlarda makinenin global Primary/Helper kuralları geçerlidir; bu depo onları kopyalamaz. Virtuoso görevlerine Skill yalnızca `VIRTUOSO_AGENT_SKILL_BUNDLE=required` iken, ADR 0030'daki doğrulanmış salt okunur paketten ve görev başına en fazla 1 Primary + 1 Helper olarak verilir; varsayılan `off`.
- **Durum belgeleri:** Güncel durum `PROJECT_STATUS.md` ve GitHub issue/PR'larıdır. `PROJECT_STATE.md` 2026-09-14 tarihli tarihsel anlık görüntüdür.
