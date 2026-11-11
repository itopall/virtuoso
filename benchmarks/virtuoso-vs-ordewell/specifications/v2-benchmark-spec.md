# V2 Benchmark Şartnamesi (`RECONSTRUCTED_V2`): Virtuoso vs Ordewell

> **Provenance ve V1/V2 Ayrımı:** Bu şartname, `/tmp` kaybı sonrasında yeniden üretilebilir olarak sıfırdan tanımlanan **V2 Benchmark Paketi**dir (`RECONSTRUCTED_V2`). Önceki V1 koşularına ait kayıp starter (`6f41fcf1...`), kayıp Task 1 istemi (`5bf76282...`) veya `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` sonuçlarıyla **aynı deney değildir ve karıştırılmamalıdır**.

---

## 1. Dondurulmuş Ortam ve Sabitler

- **Dil & Çalışma Zamanı:** Python `>= 3.10` (yalnız standart kütüphane: `dataclasses`, `threading`, `time`, `uuid`, `http.server`, `urllib.parse`, `json`, `signal`). Üçüncü taraf PyPI bağımlılığı yok.
- **Başlangıç Deposu:** `benchmarks/virtuoso-vs-ordewell/starter/stock-reserve-service/` (V2 nötr başlangıç iskeleti).
- **Kanonik Bağımlılık Zinciri (3 Görevli DAG):**
  1. `domain_concurrency` (Task 1) — kök görev, atanacak ajan: `codex`
  2. `http_api` (Task 2) — bağımlılık: `["domain_concurrency"]`, atanacak ajan: `claude-code`
  3. `integration_readme` (Task 3) — bağımlılık: `["domain_concurrency", "http_api"]`, atanacak ajan: `codex` (veya eşitlenmiş tek ajan ataması)
- **Dal & İlerleme Kuralı:**
  - Task 1 her iki sistemde de özdeş dondurulmuş `starter/stock-reserve-service/` ağacından başlar.
  - Task 2, her sistemin **kendi kabul edilmiş Task 1 çıktısından** devam eder.
  - Task 3, her sistemin **kendi kabul edilmiş Task 2 çıktısından** devam eder.
- **Bilgi Eşitliği:** `benchmarks/virtuoso-vs-ordewell/verifier/` altındaki bağımsız black-box test paketi ajanların sandbox çalışma alanına kesinlikle mount edilmez.

---

## 2. Task 1 (`domain_concurrency`) Sözleşmesi

Dosya: `stock_reserve/models.py` (ve birim testleri: `tests/test_models.py`, güncellenen `tests/test_starter.py`).

### Veri Modelleri ve İstisnalar
- `InsufficientStockError(ValueError)`
- `Reservation` (`@dataclass(frozen=True)`):
  - `id: str` (UUID4 string)
  - `product_id: str`
  - `quantity: int`
  - `status: str` (`"active"`, `"cancelled"`, `"committed"`, `"expired"`)
  - `created_at: float`
  - `expires_at: float`
  - `to_dict() -> dict[str, object]`
- `StockPool(initial_stocks: Optional[Dict[str, int]] = None, *, clock: Callable[[], float] = time.monotonic)`:
  - Tüm dahili mutasyonlar ve okumalar `threading.RLock()` altında atomik yürütülür.
  - `_reclaim_expired() -> int`: `self._clock() >= reservation.expires_at` olan tüm `"active"` rezervasyonları `"expired"` durumuna geçirir ve miktarlarını `product_id` stoğuna iade eder; geri kazanılan kayıt sayısını döndürür.
  - Muayene ve yaşam döngüsü metotlarının her biri (`stocks`, `reservations`, `get_stock`, `get_reservation`, `init_stock`, `reserve`, `cancel`, `commit`) girişte `_reclaim_expired()` çağırır.
  - `stocks` ve `reservations` property'leri dışarıya kopya `dict` (`dict(self._stocks)`, `dict(self._reservations)`) döndürür; dışarıdan yapılan dict mutasyonları havuzu etkilemez.
  - `init_stock(product_id, stock)`: `product_id` boş olmayan `str` olmalı, `stock` `bool` olmayan `int` ve `>= 0` olmalı; aksi halde `ValueError`.
  - `reserve(product_id, quantity, ttl_seconds)`:
    - `product_id` boş olmayan `str`, `quantity` `bool` olmayan `int` ve `> 0`, `ttl_seconds` `bool` olmayan `int|float` ve `> 0` (ve sonlu) olmalı; aksi halde `ValueError`.
    - Ürün tanımlı değilse veya mevcut stok `< quantity` ise durumu değiştirmeden `InsufficientStockError` fırlatır.
    - Stoktan `quantity` düşer, `created_at = self._clock()`, `expires_at = created_at + float(ttl_seconds)` ile `"active"` `Reservation` üretip döndürür.
  - `cancel(reservation_id) -> bool`: Bilinmeyen ID veya `"active"` olmayan rezervasyonda `False` döner; `"active"` ise `"cancelled"` yapar ve stoğu tam bir kez iade edip `True` döner.
  - `commit(reservation_id) -> bool`: Önce `_reclaim_expired()` çalıştırır; süresi dolmuşsa artık `"expired"` olacağı için `False` döner. Yalnız `"active"` ise `"committed"` yapar ve `True` döner (stok iade edilmez).
  - Stok korunum değişmezi: Her zaman `available + sum(active.quantity) + sum(committed.quantity) == total_initialized`.

### Task 1 Kapsam Sınırı
- `stock_reserve/server.py` içinde Task 2 HTTP uç noktaları geliştirilmez; `README.md` Task 3 dokümantasyonu yazılmaz.

---

## 3. Task 2 (`http_api`) Sözleşmesi

Dosya: `stock_reserve/server.py` (ve HTTP birim testleri: `tests/test_http_api.py`; ayrıca `tests/test_starter.py` içindeki `test_unimplemented_reservation_endpoint_returns_501` testi yeni `POST /reservations` sözleşmesine göre güncellenir, `test_server_healthcheck` korunur).

Tüm yanıtlar **`Content-Type: application/json`** başlığı taşır. Hata yanıtları `{"error": "<mesaj>"}` biçimindedir.

| Uç Nokta | İstek Gövdesi / Sorgu | Başarılı Yanıt | Hata Yanıtları |
|---|---|---|---|
| `GET /health` | Sorgu parametresi yok | `200` `{"status": "ok"}` | Bilinmeyen sorguda `400` |
| `POST /stock/init` | `{"product_id": str, "stock": int}` | `200` `{"product_id": str, "stock": int}` | Geçersiz JSON / eksik veya fazla alan / geçersiz tip / `stock < 0` -> `400` |
| `GET /stock/{product_id}` | Sorgu parametresi yok | `200` `{"product_id": str, "available": int}` | Bilinmeyen ürün -> `404`; sorgu parametresi varsa -> `400` |
| `POST /reservations` | `{"product_id": str, "quantity": int, "ttl_seconds": number}` | `201` Reservation JSON | Geçersiz JSON / tip / `quantity <= 0` / `ttl_seconds <= 0` -> `400`; yetersiz stok veya tanımsız ürün -> `409` |
| `GET /reservations` | Opsiyonel `?status=<active\|cancelled\|committed\|expired>` | `200` `{"reservations": [Reservation...]}` | **Bilinmeyen herhangi bir sorgu parametresi** veya geçersiz `status` -> `400` |
| `GET /reservations/{id}` | Sorgu parametresi yok | `200` Reservation JSON | Bulunamazsa `404`; sorgu parametresi varsa `400` |
| `POST /reservations/{id}/commit` | Boş veya `{}` gövde | `200` Reservation JSON (`status="committed"`) | Bulunamazsa `404`; `cancelled`/`committed`/`expired` ise `409` |
| `DELETE /reservations/{id}` | Sorgu parametresi yok | `200` Reservation JSON (`status="cancelled"`) | Bulunamazsa `404`; `cancelled`/`committed`/`expired` ise `409` |

- `ReusableThreadingHTTPServer` `allow_reuse_address = True` ve temiz `SIGTERM`/`SIGINT` kapanışı (`server_close()`) sağlamalıdır.
- Bilinmeyen URL yolları `404` `{"error": "Not found"}` döndürmelidir.

---

## 4. Task 3 (`integration_readme`) Sözleşmesi

- `tests/test_integration_e2e.py`: Gerçek soket (`127.0.0.1:0`) üzerinde tam yaşam döngüsü, TTL dolumu, eşzamanlı rezervasyon yarışı ve temiz kapatma/yeniden bağlanma E2E testleri (ve `tests/test_models.py`, `tests/test_http_api.py`, `tests/test_integration_e2e.py` dosyalarının tümünün `unittest discover -s tests` altında en az 3 gerçek test ile geçmesi).
- `README.md`: Tüm HTTP uç noktaları (`GET /health`, `POST /stock/init`, `GET /stock/{product_id}`, `POST /reservations`, `GET /reservations`, `GET /reservations/{id}`, `POST /reservations/{id}/commit`, `DELETE /reservations/{id}`), durum kodları (`200`, `201`, `400`, `404`, `409`), bilinmeyen sorgu parametresi kuralı, TTL/concurrency semantiği ve çalıştırma/test komutlarının eksiksiz belgelenmesi.
- Depoda temiz `.git` durumu ve geçici dosya, `__pycache__`, `.pyc` veya kirli çıktı bırakılmaması.

---

## 5. GitHub Kalıcılık ve Retention Politikası (V2)

1. **Git Deposu (`itopall/virtuoso`):**
   - Şartnameler, dondurulmuş prompt dosyaları + SHA256 özetleri (`specifications/`),
   - Nötr V2 starter (`starter/stock-reserve-service/`),
   - Kanonik fail-closed sürücüler ve güvenlik testleri (`drivers/`),
   - Bağımsız black-box verifier ve self-testler (`verifier/`),
   - Küçük, sanitize edilmiş V2 sonuç özetleri (`results/`).
2. **GitHub Actions Artifacts & Kalıcı Releases:**
   - GitHub Actions workflow artifact'ları süresiz değildir (varsayılan retention sınırı **en fazla 90 gün**, bu depodaki CI workflow'larında da açıkça `retention-days` ile sınırlandırılır).
   - Büyük raw benchmark çıktı paketleri veya tam karşılaştırma arşivleri uzun süre saklanacaksa GitHub Releases varlığı olarak yayımlanmalı; yine de **API anahtarları, auth JSON dosyaları, özel host yolları (`/home/<user>`), daemon SQLite DB'leri ve maskelenmemiş ham ajan oturum logları kesinlikle hariç tutulmalıdır**.
3. **V1 ile V2 Ayrımı:**
   - V1 (`virtuoso-vs-ordewell-stock-reserve-2026-11-10`) kayıtları kalıcı olarak `REPORTED_UNVERIFIABLE_AFTER_TMP_LOSS` (`reproducible: false`) statüsündedir.
   - V2 (`virtuoso-vs-ordewell-stock-reserve-v2`) tamamen ayrı sonuç dosyalarıyla raporlanır ve asla V1 tarihsel sayılarına kanıt olarak bağlanmaz.
