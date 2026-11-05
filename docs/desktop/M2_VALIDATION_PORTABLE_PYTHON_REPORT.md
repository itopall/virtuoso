# Virtuoso M2 Canonical Validation Portable Python ve Snapshot Ön Koşulu Raporu

**İlgili PR / Yorum:** [Virtuoso PR #11](https://github.com/itopall/virtuoso/pull/11) (ChatGPT Review `PRR_kwDOUcA6sc8AAAABWJoqeg`)  
**İlgili Issue:** [Virtuoso Issue #10](https://github.com/itopall/virtuoso/issues/10)  
**Tarih:** 2026-11-05  
**Düzeltme Dalı:** `fix/portable-validation-python`  
**Hedef Dal:** `master`

---

## 1. Yönetici Özeti

PR #11 kapsamında sunulan kanıt belgeleri ve analiz üzerine yapılan ChatGPT inceleme yorumunda tespit edilen eksiklik doğrultusunda dar kapsamlı, hedefe yönelik düzeltme uygulanmıştır:

1. **`config/validation.json` Taşınabilir Python Düzeltmesi:**
   - Öncesinde `["python", "-m", "unittest", "discover"]` olarak hardcoded yazılmış olan komut, Ubuntu 22.04 LTS ve modern Linux dağıtımlarında `/usr/bin/python` bulunmadığı için `[Errno 2] No such file or directory: 'python'` hatasına yol açmakta ve canonical validation'ı `status: error` (`allows_progression = False`) durumunda bırakmaktaydı.
   - Komut, Virtuoso platformunun resmi ve denetimli servis Python sözleşmesi olan `["@VIRTUOSO_SERVICE_PYTHON@", "-m", "unittest", "discover"]` formatına dönüştürüldü. Çalışma anında güvenli ve mutlak `sys.executable` ikilisine çözümlenmektedir.

2. **Kalıcı Regresyon Testi:**
   - `tests/test_validation.py` içerisine `test_default_repository_validation_config_uses_safe_service_python` testi eklendi. Depodaki varsayılan konfigürasyonun bare `python` komutu içermediği, placeholder'ın başarıyla çözümlendiği ve pipeline üzerinden izole test workspace'ini başarıyla geçirdiği otomatik test edildi.

3. **Gerçek Test Workspace Üzerinde Canonical Validation Teyidi:**
   - `e2e-desktop-test` projesindeki gerçek `workspace_e146d931978f471f8b7e9169d89cf9a7` (Claude Code Attempt 3) üzerinde canonical validation yeniden çalıştırıldı:
     - **Validation ID:** `validation_3b70149d0c414db4bed3fce0cc75ffe5`
     - **Durum:** `status: passed`
     - **Özet:** `1 checks; 1 passed; 0 optional warnings`
     - **`allows_progression`:** `True`
     - **Kontrol Çıktısı:** `Ran 4 tests in 0.000s OK`

4. **Snapshot Ön Koşulu İncelemesi ve İnsan Karar Sınırı:**
   - `allows_progression == True` sağlandığı halde, `workspace.snapshot_commit` ve `review.snapshot_commit` değerleri henüz `null` olduğundan, sistemin `ACCEPT` işlemi öncesinde snapshot commit şartını (`409 Conflict: Snapshot commit is required before acceptance`) zorunlu kıldığı doğrulandı.
   - İnsan review kararı (ACCEPT / REJECT / REWORK) operatör onayı olmadan kesinlikle verilmemiş, review durumu `pending` olarak korunmuş ve hiçbir merge işlemi yapılmamıştır.

---

## 2. Kök Neden ve Çözüm Analizi

### 2.1. Hata Mekanizması

Virtuoso'nun `ValidationPipeline` motoru, çalışma anında profil dosyasındaki komutları `ProcessRunner` üzerinden doğrudan subprocess olarak (`shell=False`) çalıştırır.

Önceki `config/validation.json` içeriği:
```json
{
  "profiles": {
    "default": {
      "allow_no_checks": false,
      "checks": [
        {
          "name": "python-unittest-discovery",
          "command": ["python", "-m", "unittest", "discover"],
          "timeout_seconds": 120,
          "required": true,
          "working_directory": "task_workspace",
          "env": {
            "PYTHONDONTWRITEBYTECODE": "1"
          }
        }
      ]
    }
  }
}
```

Linux/Ubuntu sistemlerde `/usr/bin/python3` bulunurken `/usr/bin/python` sembolik bağı varsayılan olarak yer almaz. Bu durum subprocess seviyesinde doğrudan `FileNotFoundError` üreterek geçerli test kodlarına sahip görevlerin bile canonical validation'da başarısız olmasına yol açıyordu.

### 2.2. Uygulanan Düzeltme

`virtuoso/core/validation.py` içinde tanımlı `SERVICE_PYTHON_PLACEHOLDER = "@VIRTUOSO_SERVICE_PYTHON@"` sözleşmesi kullanılarak komut şu şekilde güncellendi:

```json
        {
          "name": "python-unittest-discovery",
          "command": [
            "@VIRTUOSO_SERVICE_PYTHON@",
            "-m",
            "unittest",
            "discover"
          ],
          "timeout_seconds": 120,
          "required": true,
          "working_directory": "task_workspace",
          "env": {
            "PYTHONDONTWRITEBYTECODE": "1"
          }
        }
```

`ValidationProfile.from_file` profil yükleme aşamasında bu placeholder'ı tespit eder ve `sys.executable` ile sistemde koşan Python ikilisinin mutlak dosya yolunu (`/usr/bin/python3` veya aktif venv) atar.

---

## 3. Eklenen Regresyon Testi

`tests/test_validation.py` içine eklenen test:

```python
    def test_default_repository_validation_config_uses_safe_service_python(self):
        repo_root = Path(__file__).resolve().parents[1]
        config_path = repo_root / "config" / "validation.json"

        raw_payload = json.loads(config_path.read_text(encoding="utf-8"))
        default_profile = raw_payload["profiles"]["default"]
        discovery_check = next(
            check for check in default_profile["checks"]
            if check["name"] == "python-unittest-discovery"
        )
        self.assertEqual(
            discovery_check["command"][0],
            SERVICE_PYTHON_PLACEHOLDER,
            "Default validation profile must use portable @VIRTUOSO_SERVICE_PYTHON@ rather than hardcoded 'python'",
        )
        self.assertNotIn(
            "python",
            [c["command"][0] for c in default_profile["checks"]],
            "Default validation checks must not invoke bare 'python' executable",
        )

        profile = ValidationProfile.from_file(config_path)
        resolved_check = next(
            c for c in profile.checks if c.name == "python-unittest-discovery"
        )
        self.assertEqual(resolved_check.command[0], sys.executable)

        path = self.manager.workspace_path(self.workspace)
        (path / "test_portable.py").write_text(
            "import unittest\n\n"
            "class PortableValidationTests(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        self.workspace = self.manager.complete_workspace(
            self.project, self.workspace.task_id, self.workspace.workspace_id
        )
        result = ValidationPipeline(profile, self.manager).run(
            self.project, self.workspace
        )
        self.assertEqual(result.status, ValidationStatus.PASSED)
        self.assertTrue(result.allows_progression)
        self.assertEqual(result.checks[0].status, "passed")
        self.assertEqual(result.checks[0].exit_code, 0)
```

---

## 4. Gerçek Test Workspace Doğrulama Sonuçları

`projects/.virtuoso/projects/e2e-desktop-test` altındaki gerçek çalışma alanı test edildi:

| Parametre | Değer |
| :--- | :--- |
| **Proje** | `e2e-desktop-test` |
| **Görev ID** | `task_ad83acb453da45b1bd7ebf1b27c2bff9` |
| **Workspace ID** | `workspace_e146d931978f471f8b7e9169d89cf9a7` (Attempt 3) |
| **Yeni Validation ID** | `validation_3b70149d0c414db4bed3fce0cc75ffe5` |
| **Status** | `passed` |
| **Summary** | `1 checks; 1 passed; 0 optional warnings` |
| **Allows Progression** | `True` |
| **Exit Code** | `0` |
| **Süre** | `0.0419s` |
| **Unittest Çıktısı** | `Ran 4 tests in 0.000s OK` |

Bu sonuçla, Issue #10 kapsamında ajanın yazdığı `math_utils.py` ve `test_math_utils.py` kodlarının canonical validation pipeline tarafından da %100 başarıyla onaylandığı kanıtlanmıştır.

---

## 5. Snapshot Ön Koşulu ve Operatör İnceleme Akışı

Virtuoso çekirdeğinde (`virtuoso/core/task_service.py:3230-3635`) review kabul koşulları:

1. **Ön Koşul 1: `validation.allows_progression == True`**
   - Hatanın çözülmesiyle birlikte bu ön koşul artık **SAĞLANMAKTADIR** (`status: passed`).
2. **Ön Koşul 2: `workspace.snapshot_commit is not None`**
   - `workspace.snapshot_commit` şu anda `null` durumundadır.
   - Operatör veya yetkili servis tarafından snapshot oluşturulmadan doğrudan ACCEPT çağrılırsa çekirdek:
     ```python
     if not workspace.snapshot_commit or review.snapshot_commit != workspace.snapshot_commit:
         raise InvalidReviewTransition("Snapshot commit is required before acceptance")
     ```
     kuralı gereği işlemi `409 Conflict` ile engellemektedir.
3. **Ön Koşul 3: Snapshot Alınabilirlik**
   - `task_service.snapshot_workspace` çağrıldığında, `validation.allows_progression == True` ve workspace parmak izi doğrulandığı için snapshot alma işlemi artık başarıyla icra edilebilir durumdadır.
4. **İnsan Karar Sınırı:**
   - Talimat gereği hiçbir operatör kararı simüle edilmemiş veya otomatik uygulanmamıştır.
   - İnceleme kaydı (`review_88c0728d00eb40f8a2908d62103fc9f3`) `status: pending` olarak bırakılmıştır.
   - PR merge edilmemiştir.
