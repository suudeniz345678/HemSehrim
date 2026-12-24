# Hemşehrim — Çiftçinin Tarım Danışmanı

**Hemşehrim**, çiftçilerin sürdürülebilir, güvenli ve veri odaklı tarım yapabilmesi için geliştirilmiş yapay zeka destekli bir tarımsal karar destek web platformudur. **Turkcell Yarının Teknoloji Liderleri** yarışması kapsamında geliştirilmiştir.

## Öne Çıkan Modüller ve Özellikler

* **Ana Sayfa ve Günlük Kontroller:** Bölge seçimi (Kütahya, Burdur, Bucak, Kastamonu, Manisa, Trabzon vb.) ile anlık don, ilaçlama, sulama ve ÇKS başvuru durumu uyarıları; adım adım interaktif başlangıç rehberi.
* **Hava Durumu:** Sıcaklık, nem, rüzgar hızı ve yönü verileriyle birlikte 7 günlük hava tahmini grafiği ve don riski bildirimleri.
* **Hastalık Tespiti (4 Adımlı Sihirbaz):**
  1. **Konum:** Bölge, ürün ve toplam arazi (dekar) seçimi.
  2. **Teşhis:** Yaprak fotoğrafı yükleme ve belirti işaretleme ile yapay zeka destekli biyotik/abiyotik hastalık analizi.
  3. **İlaç ve Dozaj:** İlaç kutusu etiketinden yapay zeka ile otomatik veri okuma (ilaç adı, 100 L suya doz, bekleme süresi), güvenlik onayı kontrolü ve **10×10 (100 kare) hastalıklı parsel ızgarası** üzerinde hedefli karışım hesabı.
  4. **Karne:** Uygulama özeti, bekleme süresi ve güvenli hasat tarihini içeren **QR kodlu Güvenli Üretim ve Kalıntı Karnesi**.
* **İlaçlama Zamanlaması:** Rüzgar hızı/yönü, nem ve sıcaklık eşiklerine göre önümüzdeki 36 saatlik uygun ilaçlama zaman çizelgesi.
* **Sulama Hesaplayıcı:** FAO yöntemiyle ürün bazlı (buğday, arpa, pancar, patates, Antep fıstığı, fındık, Bucak salebi, çay, meyve bahçesi) 7 günlük su ihtiyacı ve beklenen yağış karşılaştırması.
* **Toprak ve Ekim Takvimi:** Uydu/model tabanlı toprak verileri (pH, kil, tuzluluk) ile seçilen şehir ve tarihe göre ürün uygunluk analizi ve yıllık ekim-dikim takvimi.
* **Hasat Günü Hesaplayıcı:** Son ilaçlama tarihi ve bekleme süresine göre en erken güvenli hasat günü hesabı.
* **Takip Tablosu ve Raporlama:** Hastalık/kalıntı kayıtları, AB 2030 kalıntı uyum oranı, önlenen gereksiz pestisit, QR doğrulama ve arıcı ağı etkileşimi göstergeleri.
* **AI Asistan:** Sulama, don, ilaçlama ve bölgesel ürün seçimi sorularını yanıtlayan sohbet tabanlı yapay zeka asistanı.
* **Yardım ve Resmi Kaynaklar:** BKU, SUET, TARSİM, Tohum Çeşit Listesi, TÜİK, Open-Meteo, SoilGrids, FAO CROPWAT, Copernicus Uydu ve PlantVillage entegrasyon bağlantıları.
* **Erişilebilirlik:** Her yaştan çiftçinin rahat kullanabilmesi için **Sesli Oku** ve **Yazıyı Büyüt** özellikleri.

## Kullanılan Teknolojiler ve Veri Kaynakları
* **Frontend:** TypeScript, Next.js
* **Backend:** Python, FastAPI
* **Veri ve Referans Kaynakları:** Open-Meteo, SoilGrids, FAO CROPWAT, Copernicus Uydu, PlantVillage
