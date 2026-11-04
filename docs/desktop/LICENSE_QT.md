# Qt / PySide6 Lisans ve Dağıtım Bildirimi (License & Compliance)

Virtuoso Desktop istemcisi, masaüstü arayüzü bileşenleri için resmi Python Qt bağlayıcısı olan **PySide6** (The Qt Company) kütüphanesini kullanır.

---

## 1. Lisanslama Modeli

- PySide6 ve Qt kütüphaneleri **GNU Lesser General Public License version 3 (LGPLv3)** ile lisanslanmıştır.
- Virtuoso çekirdek ve masaüstü kodları, PySide6 kütüphanesini dinamik olarak bağlanan (dynamically linked / imported) harici bir modül olarak tüketir.
- Virtuoso'nun kendi kaynak kodları PySide6'nın türev çalışması (derivative work) haline getirilmemiştir; PySide6 kütüphanesinde herhangi bir statik bağlama veya kaynak kodu modifikasyonu yapılmamıştır.

---

## 2. LGPLv3 Dağıtım Yükümlülükleri ve Uyumluluk

Virtuoso Desktop'ın dağıtımı ve kullanımı sırasında LGPLv3 şartlarına tam uyum sağlanır:

1. **Dinamik Bağlama (Dynamic Linking):**
   PySide6 standart Python wheel paketi olarak (`pip install PySide6`) dinamik olarak yüklenir. Kullanıcılar veya operatörler diledikleri zaman `site-packages` içerisindeki Qt kütüphanelerini uyumlu başka bir sürümle değiştirebilir.

2. **Kaynak Koduna Erişim:**
   Qt ve PySide6'nın resmi kaynak kodları The Qt Company ve Qt Project tarafından [https://code.qt.io/](https://code.qt.io/) ve [https://wiki.qt.io/Qt_for_Python](https://wiki.qt.io/Qt_for_Python) adreslerinde kamuya açık olarak sunulmaktadır.

3. **Üçüncü Taraf Kısıtlayıcı Lisansların Yasaklanması:**
   Virtuoso projesine hiçbir koşulda GPL, AGPL veya ELv2 lisanslı üçüncü taraf kodlar kopyalanamaz veya projeye doğrudan dahil edilemez. Virtuoso tescilli veya permissif mimari sınırlarını korur.

---

## 3. Kurulum ve Çalıştırma

Temiz bir Linux / Ubuntu ortamında PySide6 bağımlılıklarını kurmak için:

```bash
pip install -r requirements-desktop.txt
```
