# Hemşehrim

Hemşehrim, küçük ve orta ölçekli üreticilerin sulama, ilaçlama ve hasat planlamasına yardımcı olmak üzere geliştirilen bir web prototipidir. Turkcell Yarının Teknoloji Liderleri yarışması kapsamında geliştirilmiştir.

## Yerel kurulum

Python 3 ve Git kurulu bir bilgisayarda PowerShell ile aşağıdaki komutları çalıştırın. ZIP indirdiyseniz arşivi çıkarın, proje klasöründe PowerShell açın ve üçüncü komuttan başlayın.

```powershell
git clone https://github.com/suudeniz345678/HemSehrim.git
cd HemSehrim
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe "TarlaVizyon_AI_TEK_KOD (2).py"
```

macOS ve Linux üzerinde sanal ortamı `python3 -m venv .venv` ile oluşturun. Son iki komutta Python yolu olarak `.venv/bin/python` kullanın.

Tarayıcı otomatik açılmazsa terminalde yazan adresi ziyaret edin. Sunucu 127.0.0.1 üzerinde 8000–8019 aralığındaki ilk uygun portu kullanır. Durdurmak için Ctrl+C tuşlarına basın. Ana sayfa için API anahtarı veya üçüncü taraf Python paketi gerekmez. Canlı veriler için internet bağlantısı gerekir.

## İlk kullanım

Konum ve ürün seçerek günlük kontrolleri inceleyin. Tarla ve sensör takibi için yerel hesap oluşturup tarla ekleyin. Donanım olmadan sensör simülasyonunu deneyebilirsiniz. Simülasyon verileri gerçek saha ölçümü değildir.

## Mimari ve veri akışı

```mermaid
flowchart LR
    A["HTML, CSS ve JavaScript"] <-->|HTTP ve JSON| B["Python HTTP sunucusu"]
    B <--> C[(SQLite)]
    B <--> D["Hava, toprak ve uydu servisleri"]
    B <--> E["Görsel analiz servisleri"]
    F["Simülasyon veya MQTT"] --> B
```

Sunucu Python standart kütüphanesindeki ThreadingHTTPServer ve BaseHTTPRequestHandler sınıflarını kullanır. Arayüz ve sunucu kodu aynı Python dosyasındadır.

| İşlev | Yöntem ve kapsam |
| --- | --- |
| Sulama ve hava riskleri | Open-Meteo, NASA POWER, ürün katsayıları ve yağış verileri |
| Toprak ve bitki gelişimi | SoilGrids, Sentinel-2 ve NDVI sorguları. Canlı uydu bağlantısı ayrıca doğrulanmalıdır. |
| Rekolte | Su dengesi ve varsa NDVI ile yaklaşık tahmin. Saha doğrulaması gerektirir. |
| Yaprak ve etiket analizi | Gemini veya Groq ile ön değerlendirme. Görseller yapılandırılan dış servise gönderilebilir. |
| Alan hesabı | Kullanıcı 100 karelik temsili şemada alan seçer. Otomatik hastalık haritalaması yapılmaz. |
| Hasat ve kayıt | Etiketteki bekleme süresine göre tarih hesabı ve QR ile kayıt takibi. Kalıntı analizi veya uygunluk belgesi sağlamaz. |
| Erişilebilirlik | Kademeli yazı büyütme ve desteklenen tarayıcılarda sesli okuma |

## İsteğe bağlı yapılandırma

PowerShell'de ilk kurulumda `Copy-Item .env.example .env` komutunu çalıştırın. Mevcut bir .env dosyanız varsa doğrudan onu düzenleyin. Değişiklikten sonra sunucuyu yeniden başlatın.

- Görsel analiz için GEMINI_API_KEY veya GROQ_API_KEY ayarlayın. AI_SIRA sağlayıcıların deneme sırasını belirler.
- Copernicus için CDSE_CLIENT_ID ve CDSE_CLIENT_SECRET alanlarını doldurun.
- MQTT_HOST yalnızca gerçek bir MQTT sunucusu kullanılacaksa ayarlanmalıdır.

Aşağıdaki paketlerden yalnızca kullanacağınız özellik için gerekenleri sanal ortamda `python -m pip install paket_adı` ile kurun. Bu komutta sanal ortamın Python yolunu kullanın.

| Özellik | Paketler |
| --- | --- |
| MQTT bağlantısı | paho-mqtt |
| Excel veri aktarımı | openpyxl |
| Google Earth Engine | earthengine-api |
| Yerel OCR | paddleocr, paddlepaddle, Pillow |
| Yerel model eğitimi | torch, torchvision, Pillow |

## Yerel model ve testler

`train.py`, sınıf klasörlerine ayrılmış görüntülerle MobileNetV2 eğitimi için ayrı bir betiktir. Veri seti ve eğitilmiş model depoya dahil değildir. Betik çalıştırıldığında plant_disease_model.pt ve plant_disease_classes.json dosyalarını üretir. Web arayüzündeki servis tabanlı ön değerlendirme için bu eğitim gerekli değildir.

`hesapakisi.py` sabit geliştirme ortamı yolları içeren bir hesap testi betiğidir. Uygulamanın giriş noktası değildir.

## Yerel veriler

Uygulama ilk çalıştırmada tarla.db dosyasını oluşturur. Alternatif konum için TARLA_DB değişkeni kullanılabilir. Kişisel verileri, servis anahtarlarını ve veritabanını depoya eklemeyin. ÇKS hazırlık föyü geçici olarak tarayıcı sekmesinde tutulur. Paylaşılan cihazlarda işlem sonrası föyü temizleyin ve çıkış yapın.

## Hesaplar ve deneme verileri

Genel özellikleri misafir olarak inceleyebilirsiniz. Takip tablosu ve CSV raporları oturum açan hesaba özeldir. Yeni hesaplar için 15–128 karakterlik bir parola seçin. Yerel sürümde yalnızca örnek veriler kullanın. Kayıt ekranındaki üç bilgilendirme metni taslaktır.

Oturumlar 30 dakika hareketsizlikte veya en geç 12 saat sonunda sona erer. Bu sürüme ilk geçişte eski oturumlar kapatılır. Sahibi bilinmeyen eski ortak kayıtlar korunur ancak kişisel tablolarda gösterilmez. Güncellemeden önce uygulamayı durdurup yerel veritabanınızı yedekleyin.
