# PlantVillage ile yaprak hastalığı modeli eğitir ve TarlaVizyon'un okuduğu dosyaları üretir.
# Kullanım:
#   1) pip install torch torchvision pillow
#   2) https://www.kaggle.com/datasets/emmarex/plantdisease adresinden indirip açın
#      (içinde sınıf adıyla klasörler olmalı, örn. Tomato___Late_blight/)
#   3) python train_plantvillage.py  <veri_klasoru>  [epoch=3]
# Çıktı: plant_disease_model.pt (TorchScript) + plant_disease_classes.json  -> app dosyasının yanına koyun.
import sys, json, torch, torch.nn as nn
from torchvision import datasets, transforms, models
from torch.utils.data import DataLoader, random_split

root = sys.argv[1]; epochs = int(sys.argv[2]) if len(sys.argv) > 2 else 3
tf = transforms.Compose([transforms.Resize((224, 224)), transforms.ToTensor(),
                         transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
ds = datasets.ImageFolder(root, transform=tf)
n_val = max(1, int(len(ds) * 0.1)); tr, va = random_split(ds, [len(ds) - n_val, n_val], generator=torch.Generator().manual_seed(0))
dl = DataLoader(tr, batch_size=32, shuffle=True, num_workers=2); dv = DataLoader(va, batch_size=64)
dev = "cuda" if torch.cuda.is_available() else "cpu"
m = models.mobilenet_v2(weights=models.MobileNet_V2_Weights.DEFAULT)
for p in m.features.parameters(): p.requires_grad = False
m.classifier[1] = nn.Linear(m.last_channel, len(ds.classes)); m = m.to(dev)
opt = torch.optim.Adam(m.classifier.parameters(), lr=1e-3); lossf = nn.CrossEntropyLoss()
for e in range(epochs):
    m.train()
    for x, y in dl:
        x, y = x.to(dev), y.to(dev); opt.zero_grad(); lossf(m(x), y).backward(); opt.step()
    m.eval(); ok = 0
    with torch.no_grad():
        for x, y in dv: ok += (m(x.to(dev)).argmax(1).cpu() == y).sum().item()
    print(f"epoch {e+1}/{epochs}  doğrulama doğruluğu: {ok/len(va):.3f}")
m = m.cpu().eval()
torch.jit.trace(m, torch.randn(1, 3, 224, 224)).save("plant_disease_model.pt")
json.dump(ds.classes, open("plant_disease_classes.json", "w", encoding="utf-8"), ensure_ascii=False)
print("Kaydedildi: plant_disease_model.pt, plant_disease_classes.json")