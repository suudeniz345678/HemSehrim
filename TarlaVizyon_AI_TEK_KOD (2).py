# TarlaVizyon AI - tek dosya. Çalıştır: python app.py  (kurulum gerekmez)
import json, sqlite3, csv, io, os, sys, re, time, threading, webbrowser, contextlib, importlib.util
from urllib.request import urlopen, Request
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
import base64

# Optional credentials are read from environment variables.
# Never put API secrets directly in this source file.
def load_local_env():
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_file):
        return
    try:
        for line in open(env_file, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass

load_local_env()

def http_json(url, method="GET", payload=None, headers=None, timeout=35, retries=2):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    h = {"User-Agent": "TarlaVizyonAI/2.0", "Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    for attempt in range(retries):
        try:
            req = Request(url, data=data, headers=h, method=method)
            with urlopen(req, timeout=timeout) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as e:
            if e.code < 500 or attempt >= retries - 1:
                raise
        except (URLError, TimeoutError, OSError):
            if attempt >= retries - 1:
                raise

_CACHE = {}
_CLOCK = threading.Lock()
def cache_get(key, ttl):
    with _CLOCK:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    return None
def cache_put(key, val):
    with _CLOCK:
        if len(_CACHE) > 300:
            _CACHE.clear()
        _CACHE[key] = (time.time(), val)
    return val

def valid_coords(q):
    lat, lon = float(q.get("lat", [None])[0]), float(q.get("lon", [None])[0])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Koordinatlar geçerli aralıkta değil.")
    return lat, lon

def open_meteo(lat, lon):
    # Soil variables are included where the selected Open-Meteo model supports them.
    from urllib.parse import urlencode
    params = {
        "latitude": lat, "longitude": lon,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,wind_direction_10m,is_day",
        "hourly": "temperature_2m,wind_speed_10m,precipitation_probability,precipitation,soil_temperature_0cm,soil_moisture_0_to_1cm",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,et0_fao_evapotranspiration,wind_direction_10m_dominant",
        "forecast_days": 7, "timezone": "auto"
    }
    return http_json("https://api.open-meteo.com/v1/forecast?" + urlencode(params))

def nasa_power(lat, lon, start=None, end=None):
    # NASA POWER daily point API; its grid is coarse and is not a field-scale sensor.
    end = end or datetime.now(timezone.utc).strftime("%Y%m%d")
    start = start or (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y%m%d")
    from urllib.parse import urlencode
    params = {
        "parameters": "T2M,PRECTOTCORR,RH2M,WS2M,ALLSKY_SFC_SW_DWN",
        "community": "AG", "longitude": lon, "latitude": lat,
        "start": start, "end": end, "format": "JSON"
    }
    return http_json("https://power.larc.nasa.gov/api/temporal/daily/point?" + urlencode(params))

def soil_pixelgust(lat, lon):
    # PixelGust /v1/soil: SoilGrids 2.0 verisi, dünya geneli. Anahtar opsiyonel (.env: PIXELGUST_API_KEY).
    from urllib.parse import urlencode
    params = [("lat", lat), ("lon", lon), ("property", "phh2o"), ("property", "clay"),
              ("property", "soc"), ("depth", "0-5cm")]
    h = {"Accept": "application/json"}
    key = os.getenv("PIXELGUST_API_KEY", "").strip()
    if key:
        h["X-API-Key"] = key
    d = http_json("https://pixelgust.com/v1/soil?" + urlencode(params), headers=h, timeout=15, retries=2)
    raw = d.get("soil") or {}
    vals = {}
    for p in ("phh2o", "clay", "soc"):
        vals[p] = (raw.get(p) or {}).get("0-5cm")
    if not any(v is not None for v in vals.values()):
        raise ValueError("PixelGust toprak değeri döndürmedi")
    return {"source": "PixelGust (SoilGrids 2.0, ISRIC)", "depth": "0-5cm", "values": vals, **vals}

def soilgrids(lat, lon):
    from urllib.parse import urlencode
    params = [
        ("lon", lon), ("lat", lat),
        ("property", "phh2o"), ("property", "clay"), ("property", "sand"), ("property", "silt"),
        ("property", "soc"), ("property", "nitrogen"),
        ("depth", "0-5cm"), ("value", "mean")
    ]
    url = "https://rest.isric.org/soilgrids/v2.0/properties/query?" + urlencode(params)
    d = http_json(url, headers={"Accept": "application/json"}, timeout=40, retries=2)
    out = {"source": "ISRIC SoilGrids", "depth": "0-5cm", "values": {}}
    for layer in d.get("properties", {}).get("layers", []):
        depths = layer.get("depths") or []
        raw = depths[0].get("values", {}).get("mean") if depths else None
        factor = (layer.get("unit_measure") or {}).get("d_factor") or 1
        out["values"][layer.get("name", "unknown")] = None if raw is None else round(raw / factor, 3)
    for k, v in list(out["values"].items()):
        out.setdefault(k, v)  # arayüz phh2o/clay/soc alanlarını üst düzeyde bekler
    return out

def copernicus_token():
    # CDSE supports registered OAuth clients (client_credentials) and
    # the public client with account credentials (password grant).
    from urllib.parse import urlencode
    client_id = os.getenv("CDSE_CLIENT_ID")
    client_secret = os.getenv("CDSE_CLIENT_SECRET")
    username = os.getenv("CDSE_USERNAME")
    password = os.getenv("CDSE_PASSWORD")
    if client_id and client_secret:
        form = {"client_id": client_id, "client_secret": client_secret,
                "grant_type": "client_credentials"}
    elif username and password:
        form = {"client_id": "cdse-public", "username": username,
                "password": password, "grant_type": "password"}
    else:
        raise RuntimeError("Copernicus için .env dosyasına OAuth istemci bilgileri veya CDSE_USERNAME/CDSE_PASSWORD eklenmeli.")
    body = urlencode(form).encode("utf-8")
    req = Request(
        "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "TarlaVizyonAI/2.0"},
        method="POST"
    )
    with urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))

def copernicus_search(q):
    # Product catalogue search by collection and date. For field-specific results,
    # add a verified AOI polygon filter in a later deployment.
    from urllib.parse import urlencode
    start = q.get("start", [(datetime.now(timezone.utc)-timedelta(days=30)).strftime("%Y-%m-%dT00:00:00.000Z")])[0]
    end = q.get("end", [datetime.now(timezone.utc).strftime("%Y-%m-%dT23:59:59.999Z")])[0]
    iso = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
    if not (iso.match(start) and iso.match(end)):
        raise ValueError("Tarih biçimi YYYY-MM-DDTHH:MM:SS.sssZ olmalı.")
    top = min(max(int(q.get("top", ["10"])[0]), 1), 50)
    filt = ("Collection/Name eq 'SENTINEL-2' and "
            f"ContentDate/Start ge {start} and ContentDate/Start le {end}")
    url = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products?" + \
          urlencode({"$filter": filt, "$top": top, "$orderby": "ContentDate/Start desc",
                     "$select": "Id,Name,ContentDate,Online,GeoFootprint"})
    return http_json(url, timeout=45)

def integration_status():
    status = {
        "open_meteo": {"implemented": True, "auth": "not_required"},
        "soilgrids": {"implemented": True, "auth": "not_required", "availability": "service_may_be_unstable"},
        "nasa_power": {"implemented": True, "auth": "not_required", "note": "coarse grid; not field sensor"},
        "copernicus_catalogue": {"implemented": True, "auth": "catalogue_search_public"},
        "copernicus_download": {"implemented": False, "auth": "CDSE_CLIENT_ID/SECRET_required",
                                "note": "OAuth token helper exists; full imagery download and NDVI pipeline not configured"},
        "google_earth_engine": {"implemented": False, "auth": "Google Earth Engine project and authentication required"},
        "plantvillage_plantdoc": {"implemented": False, "type": "training datasets, not inference APIs",
                                  "note": "A trained model file and validation are required"},
        "paddleocr": {"implemented": False, "type": "local OCR library, not a web API",
                      "note": "Install PaddleOCR and configure language/model before enabling"},
        "bku_suet_tuik_ttsm_btk_tarsim_fao_cropwat": {
            "implemented": False, "type": "websites/reports/software; no public API specified in the supplied document",
            "note": "Need approved data export, documented endpoint, or manual dataset import"
        }
    }
    return status


# --- Ek entegrasyonlar (v2.1, mevcut v2 işlevlerini koruyan ek katman) ---
def google_earth_engine_status():
    try:
        import ee
        project = os.getenv("GEE_PROJECT")
        if not project:
            return {"ok": False, "reason": "GEE_PROJECT ayarlanmamış"}
        ee.Initialize(project=project)
        return {"ok": True, "project": project}
    except ImportError:
        return {"ok": False, "reason": "earthengine-api kurulu değil"}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:250]}

_OCR = None
def _ocr_engine():
    global _OCR
    if _OCR is None:
        from paddleocr import PaddleOCR
        _OCR = PaddleOCR(use_angle_cls=True, lang='tr')
    return _OCR

def paddle_ocr_image(image_b64):
    try:
        from paddleocr import PaddleOCR
        from PIL import Image
        import tempfile
        raw = base64.b64decode(image_b64, validate=True)
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
            f.write(raw); tmp=f.name
        try:
            engine=_ocr_engine()
            result=engine.ocr(tmp, cls=True)
            lines=[]
            for page in result or []:
                for item in page or []:
                    if item and len(item)>1: lines.append(str(item[1][0]))
            return {"ok": True, "text": lines, "joined": "\n".join(lines)}
        finally:
            try: os.unlink(tmp)
            except OSError: pass
    except ImportError:
        return {"ok": False, "reason": "PaddleOCR/Pillow kurulu değil; requirements_optional.txt"}
    except Exception as e:
        return {"ok": False, "reason": str(e)[:250]}

def disease_model_status():
    path=os.getenv("TARLAVIZYON_MODEL", os.path.join(HERE, "plant_disease_model.pt"))
    return {"ok": os.path.isfile(path), "model_path": path,
            "reason": None if os.path.isfile(path) else "Eğitilmiş model ağırlığı bulunamadı; PlantDoc/PlantVillage veri seti tek başına model değildir"}

def extended_integration_status():
    base=integration_status()
    base.update({
      "google_earth_engine": {"implemented": True, "status_check": True, "ndvi_pipeline": False, "auth": "GEE_PROJECT ve Earth Engine kimlik doğrulaması gerekli"},
      "paddleocr": {"implemented": True, "endpoint": "/api/ocr", "runtime_dependency": "PaddleOCR ve Pillow opsiyonel"},
      "plant_disease": {"implemented": False, "endpoint": "/api/disease/status", "reason": "Model ağırlığı ve doğrulanmış sınıf listesi bulunmadığından tahmin endpoint'i etkinleştirilmedi"},
      "bku_import": {"implemented": True, "endpoint": "/api/import/bku", "method": "JSON/CSV satırlarını yerel veri tabanına alma; resmi servis/API değil"},
      "tuik_ttsm_btk_tarsim_suet": {"implemented": False, "reason": "Verilen dokümanda resmî çağrılabilir API adresleri yok; kaynak dosya içe aktarımı/izinli servis gerekli"},
      "fao_cropwat": {"implemented": False, "reason": "CropWat yazılım/modeli; API olarak yayımlanmış endpoint verilmemiş"},
      "plantdoc_plantvillage": {"implemented": False, "reason": "Veri setleri; indirme, eğitim, test ve model ağırlığı üretimi bu pakette yapılmadı"},
      "copernicus_ndvi": {"implemented": False, "reason": "Katalog araması var; AOI, görüntü indirme, bulut maskesi, raster hesaplama ve görselleştirme akışı tamamlanmadı"}
    })
    return base


PORT = 8000
DB = os.getenv("TARLA_DB") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "tarla.db")
@contextlib.contextmanager
def conn():
    c = sqlite3.connect(DB, timeout=15); c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()
with conn() as c:
    try: c.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error: pass
    c.execute("CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY, v TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS recs(id INTEGER PRIMARY KEY AUTOINCREMENT, district TEXT, product TEXT, risk TEXT, advice TEXT, residue TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS bku_import(id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT, created_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL, plan TEXT NOT NULL DEFAULT 'ucretsiz', created_at TEXT NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS fields(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, crop TEXT, stage TEXT, created_at TEXT NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, target TEXT NOT NULL, useful INTEGER, note TEXT, created_at TEXT NOT NULL)")

def soil(q):
    try:
        lat, lon = valid_coords(q)
    except Exception as e:
        return {"error": "SoilGrids verisi alınamadı: " + str(e)[:180]}
    key = ("soil", round(lat, 3), round(lon, 3))
    hit = cache_get(key, 3600)
    if hit is not None:
        return hit
    try:
        try:
            d = soil_pixelgust(lat, lon)
        except Exception as e:
            print("[SOIL] PixelGust hatası, ISRIC deneniyor:", type(e).__name__, str(e)[:200])
            d = soilgrids(lat, lon)
        if not any(v is not None for v in d.get("values", {}).values()):
            return {"error": "Bu konum için toprak verisi yok (su, kentsel alan veya kapsam dışı olabilir)."}
        cache_put(("soilstale",) + key[1:], d)
        return cache_put(key, d)
    except Exception as e:
        old = cache_get(("soilstale",) + key[1:], 7 * 86400)
        if old is not None:
            return dict(old, stale=True)
        print("[SOIL] SoilGrids hatası:", type(e).__name__, str(e)[:200])
        return {"error": "Toprak servisi (SoilGrids) yanıt vermedi (%s). Biraz sonra tekrar deneyin." % type(e).__name__}



# =====================================================================
# v3 — Doküman entegrasyonları (Open-Meteo uyarıları, SoilGrids, NASA POWER,
# Copernicus/Sentinel Hub NDVI, Google Earth Engine NDVI, FAO-56 sulama,
# bitki hastalığı modeli, resmî veri kümeleri için içe aktarma + arama).
# Mevcut v2 işlevlerine dokunmaz; yeni uç noktalar extra_get / extra_post ile eklenir.
# =====================================================================
import math

class ExtErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg); self.code = code; self.msg = msg

_FOLD = str.maketrans("çğıöşü", "cgiosu")
def _fold(s):
    return str(s).replace("İ", "i").replace("I", "ı").lower().translate(_FOLD)

def _http_err_text(e):
    try:
        return "HTTP %s: %s" % (e.code, e.read().decode("utf-8", "replace")[:200])
    except Exception:
        return "HTTP %s" % getattr(e, "code", "?")

def http_raw(url, method="GET", payload=None, headers=None, timeout=60):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    h = {"User-Agent": "TarlaVizyonAI/3.0"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    with urlopen(Request(url, data=data, headers=h, method=method), timeout=timeout) as r:
        return r.read()

def _num(v):
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None

# ---------------- Open-Meteo: ilaçlama / don / sulama ----------------
def _weather(lat, lon):
    key = ("wx", round(lat, 2), round(lon, 2))
    w = cache_get(key, 300)
    if w is None:
        w = cache_put(key, open_meteo(lat, lon))
    if not isinstance(w, dict) or "hourly" not in w:
        raise ExtErr(502, "Open-Meteo beklenen veriyi döndürmedi.")
    return w

def _hour_index(w):
    cur = ((w.get("current") or {}).get("time") or "")[:13]
    times = w["hourly"].get("time") or []
    for i, t in enumerate(times):
        if t[:13] >= cur:
            return i
    return 0

def agro_alerts(lat, lon):
    w = _weather(lat, lon)
    h, cur = w["hourly"], w.get("current") or {}
    i0 = _hour_index(w); i1 = min(i0 + 48, len(h["time"]))
    ws = h.get("wind_speed_10m") or []; pp = h.get("precipitation_probability") or []
    pr = h.get("precipitation") or []; tt = h.get("temperature_2m") or []
    def at(arr, i):
        return _num(arr[i]) if i < len(arr) else None
    windows, run = [], None
    for i in range(i0, i1):
        wind, prob, rain, temp = at(ws, i), at(pp, i), at(pr, i), at(tt, i)
        ok = (wind is not None and wind < WIND_WARN and (prob is None or prob < 30)
              and (rain or 0) < 0.1 and (temp is None or 5 <= temp <= HEAT_C))
        if ok:
            if run is None:
                run = [h["time"][i], h["time"][i], 1]
            else:
                run[1] = h["time"][i]; run[2] += 1
        elif run is not None:
            windows.append({"from": run[0], "to": run[1], "hours": run[2]}); run = None
    if run is not None:
        windows.append({"from": run[0], "to": run[1], "hours": run[2]})
    wind_now = _num(cur.get("wind_speed_10m"))
    if wind_now is None:
        spray_now = {"ok": None, "message": "Anlık rüzgar verisi yok."}
    elif wind_now >= WIND_WARN:
        spray_now = {"ok": False, "wind_kmh": wind_now,
                     "message": "Şu an rüzgar %.0f km/s (eşik %.0f): ilaç atmayın, savrulma riski var." % (wind_now, WIND_WARN)}
    else:
        spray_now = {"ok": True, "wind_kmh": wind_now,
                     "message": "Şu an rüzgar %.0f km/s: rüzgar açısından uygun. Yağış ve ürün etiketini de kontrol edin." % wind_now}
    d = w.get("daily") or {}
    frost = []
    for day, tmin in zip(d.get("time") or [], d.get("temperature_2m_min") or []):
        t = _num(tmin)
        if t is None:
            continue
        if t <= 0:
            frost.append({"date": day, "tmin_c": t, "level": "yuksek", "message": "Don bekleniyor (≤0 °C)."})
        elif t <= 2:
            frost.append({"date": day, "tmin_c": t, "level": "orta",
                          "message": "Don riski: yer seviyesi 2 m ölçümünden daha soğuk olabilir."})
    return {"lat": lat, "lon": lon, "timezone": w.get("timezone"), "wind_threshold_kmh": WIND_WARN,
            "spray_now": spray_now, "spray_windows_48h": windows, "frost_alerts": frost,
            "note": "Genel kural eşikleridir (rüzgar<%.0f km/s, yağış olasılığı<%%30, 5–%.0f °C); ürün etiketi ve BKÜ talimatı önceliklidir." % (WIND_WARN, HEAT_C),
            "source": "Open-Meteo"}

# FAO-56 Tablo 12 tipik Kc (başlangıç, orta, son). Bölgeye göre kalibre edilmelidir.
KC_FAO56 = {
    "bugday": (0.30, 1.15, 0.25), "misir": (0.30, 1.20, 0.35), "domates": (0.60, 1.15, 0.80),
    "patates": (0.50, 1.15, 0.75), "seker_pancari": (0.35, 1.20, 0.70), "pamuk": (0.35, 1.15, 0.70),
    "aycicegi": (0.35, 1.00, 0.35), "uzum_bagi": (0.30, 0.85, 0.45), "zeytin": (0.65, 0.70, 0.70),
}
_STAGES = {"ini": 0, "orta": 1, "son": 2}

def irrigation_plan(lat, lon, crop=None, stage="orta", kc=None):
    w = _weather(lat, lon)
    if kc is None:
        if not crop:
            raise ExtErr(400, "crop veya kc parametresi gerekli. crop: " + ", ".join(sorted(KC_FAO56)))
        c = slug(crop)
        if c not in KC_FAO56:
            raise ExtErr(400, "Bilinmeyen ürün. Seçenekler: " + ", ".join(sorted(KC_FAO56)) + " (ya da kc verin)")
        if stage not in _STAGES:
            raise ExtErr(400, "stage: ini | orta | son")
        kc = KC_FAO56[c][_STAGES[stage]]
    if not (0.1 <= kc <= 1.5):
        raise ExtErr(400, "kc 0.1–1.5 aralığında olmalı.")
    d = w.get("daily") or {}
    days, total = [], 0.0
    for day, et0, rain in zip(d.get("time") or [], d.get("et0_fao_evapotranspiration") or [], d.get("precipitation_sum") or []):
        et0, rain = _num(et0), _num(rain)
        if et0 is None:
            continue
        etc = et0 * kc; peff = 0.8 * (rain or 0.0)   # etkili yağış: basitleştirilmiş %80 varsayımı
        net = max(0.0, etc - peff); total += net
        days.append({"date": day, "et0_mm": round(et0, 2), "etc_mm": round(etc, 2),
                     "rain_mm": round(rain or 0.0, 2), "net_irrigation_mm": round(net, 2),
                     "liters_per_decare": round(net * 1000)})   # 1 mm = 1 L/m² = 1000 L/dekar
    h = w["hourly"]; i0 = _hour_index(w); sm = h.get("soil_moisture_0_to_1cm") or []
    return {"lat": lat, "lon": lon, "kc": kc, "crop": crop, "stage": stage if crop else None, "days": days,
            "total_net_mm": round(total, 1), "total_liters_per_decare": round(total * 1000),
            "soil_moisture_surface_m3m3": _num(sm[i0]) if i0 < len(sm) else None,
            "note": "ETc = Kc × ET0 (FAO-56, Open-Meteo ET0). Toprak nemi yalnız 0–1 cm yüzey katmanıdır; kök bölgesi nemi değildir. Sonuç referans hesaptır, saha ölçümüyle doğrulayın.",
            "source": "Open-Meteo ET0 + FAO-56 yöntemi"}

# ---------------- Uydu: poligon doğrulama ----------------
def parse_polygon(b):
    poly = b.get("polygon")
    if poly is None:
        try:
            lat, lon = float(b["lat"]), float(b["lon"])
        except (KeyError, TypeError, ValueError):
            raise ExtErr(400, "polygon ([[lon,lat],...]) veya lat+lon(+radius_m) gerekli.")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ExtErr(400, "Koordinatlar geçerli aralıkta değil.")
        r = min(max(float(b.get("radius_m", 150)), 30), 2000)
        dla = r / 111320.0; dlo = r / (111320.0 * max(math.cos(math.radians(lat)), 0.01))
        poly = [[lon - dlo, lat - dla], [lon + dlo, lat - dla], [lon + dlo, lat + dla], [lon - dlo, lat + dla]]
    if not isinstance(poly, list) or len(poly) < 3 or len(poly) > 500:
        raise ExtErr(400, "polygon en az 3, en çok 500 nokta içermeli.")
    pts = []
    for p in poly:
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError, KeyError):
            raise ExtErr(400, "polygon noktaları [lon, lat] sayı çifti olmalı.")
        if not (-180 <= x <= 180 and -90 <= y <= 90):
            raise ExtErr(400, "polygon koordinatı geçerli aralıkta değil (sıra: [lon, lat]).")
        pts.append([x, y])
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    bbox = [min(xs), min(ys), max(xs), max(ys)]
    mid = (bbox[1] + bbox[3]) / 2
    wk = (bbox[2] - bbox[0]) * 111.32 * math.cos(math.radians(mid)); hk = (bbox[3] - bbox[1]) * 111.32
    if wk > 10 or hk > 10:
        raise ExtErr(400, "Alan çok büyük (en fazla ~10 × 10 km).")
    return pts, bbox, wk * 1000, hk * 1000

def _days(b):
    try:
        return min(max(int(b.get("days", 30)), 1), 120)
    except (TypeError, ValueError):
        raise ExtErr(400, "days tam sayı olmalı.")

def _ndvi_label(v):
    if v is None: return None
    if v < 0.2: return "çıplak toprak / çok zayıf bitki örtüsü"
    if v < 0.4: return "zayıf gelişim / stres olabilir"
    if v < 0.6: return "orta gelişim"
    return "güçlü yeşil aksam"

# ---------------- Copernicus Data Space / Sentinel Hub ----------------
_TOK = {"v": None, "exp": 0.0}
_TOKL = threading.Lock()
def cdse_bearer():
    with _TOKL:
        if _TOK["v"] and time.time() < _TOK["exp"] - 60:
            return _TOK["v"]
        try:
            t = copernicus_token()
        except RuntimeError as e:
            raise ExtErr(503, str(e))
        except HTTPError as e:
            raise ExtErr(502, "Copernicus kimlik doğrulama hatası: " + _http_err_text(e))
        _TOK["v"] = t["access_token"]; _TOK["exp"] = time.time() + float(t.get("expires_in", 300))
        return _TOK["v"]

_SH = "https://sh.dataspace.copernicus.eu/api/v1/"
_CRS = "http://www.opengis.net/def/crs/EPSG/0/4326"
_SCL_BAD = "[0,1,3,8,9,10,11]"   # nodata, doygun, bulut gölgesi, bulut(orta/yüksek), ince bulut, kar
_STAT_EVAL = ("//VERSION=3\nfunction setup(){return{input:[{bands:[\"B04\",\"B08\",\"SCL\",\"dataMask\"]}],"
              "output:[{id:\"ndvi\",bands:1},{id:\"stress\",bands:1},{id:\"dataMask\",bands:1}]}}\n"
              "function evaluatePixel(s){var bad=" + _SCL_BAD + ".indexOf(s.SCL)>=0;"
              "var ok=(s.dataMask==1&&!bad&&(s.B08+s.B04)>0)?1:0;var v=(s.B08-s.B04)/(s.B08+s.B04);"
              "return{ndvi:[v],stress:[v<0.3?1:0],dataMask:[ok]}}")
_MAP_EVAL = ("//VERSION=3\nfunction setup(){return{input:[\"B04\",\"B08\",\"SCL\",\"dataMask\"],output:{bands:4,sampleType:\"UINT8\"}}}\n"
             "function evaluatePixel(s){if(s.dataMask==0||" + _SCL_BAD + ".indexOf(s.SCL)>=0||(s.B08+s.B04)<=0)return[0,0,0,0];"
             "var v=(s.B08-s.B04)/(s.B08+s.B04);var t=Math.max(0,Math.min(1,(v-0.1)/0.6));"
             "return[Math.round(215*(1-t)+26*t),Math.round(48*(1-t)+152*t),Math.round(39*(1-t)+80*t),255]}")

def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def cdse_ndvi(poly, days):
    now = datetime.now(timezone.utc)
    body = {"input": {"bounds": {"geometry": {"type": "Polygon", "coordinates": [poly]}, "properties": {"crs": _CRS}},
                      "data": [{"type": "sentinel-2-l2a",
                                "dataFilter": {"mosaickingOrder": "leastCC", "maxCloudCoverage": 40}}]},
            "aggregation": {"timeRange": {"from": _iso(now - timedelta(days=days)), "to": _iso(now)},
                            "aggregationInterval": {"of": "P5D"}, "lastIntervalBehavior": "SHORTEN",
                            "evalscript": _STAT_EVAL, "resx": 0.0001, "resy": 0.0001},
            "calculations": {"default": {}}}
    try:
        resp = http_json(_SH + "statistics", method="POST", payload=body,
                         headers={"Authorization": "Bearer " + cdse_bearer()}, timeout=90, retries=2)
    except HTTPError as e:
        raise ExtErr(502, "Sentinel Hub hatası: " + _http_err_text(e))
    except (URLError, TimeoutError, OSError) as e:
        raise ExtErr(502, "Sentinel Hub'a ulaşılamadı: %s" % type(e).__name__)
    series = []
    for it in resp.get("data") or []:
        o = it.get("outputs") or {}
        n = (((o.get("ndvi") or {}).get("bands") or {}).get("B0") or {}).get("stats") or {}
        s = (((o.get("stress") or {}).get("bands") or {}).get("B0") or {}).get("stats") or {}
        valid = (n.get("sampleCount") or 0) - (n.get("noDataCount") or 0)
        mean = _num(n.get("mean"))
        if valid <= 0 or mean is None:
            continue
        iv = it.get("interval") or {}
        sm = _num(s.get("mean"))
        series.append({"from": iv.get("from"), "to": iv.get("to"), "ndvi_mean": round(mean, 3),
                       "ndvi_min": None if _num(n.get("min")) is None else round(_num(n["min"]), 3),
                       "ndvi_max": None if _num(n.get("max")) is None else round(_num(n["max"]), 3),
                       "ndvi_std": None if _num(n.get("stDev")) is None else round(_num(n["stDev"]), 3),
                       "stressed_fraction": None if sm is None else round(sm, 3), "valid_pixels": valid})
    if not series:
        return {"ok": False, "source": "Copernicus Sentinel-2 L2A", "reason": "Seçilen dönemde bulutsuz geçerli piksel bulunamadı; gün sayısını artırın."}
    last = series[-1]
    return {"ok": True, "source": "Copernicus Sentinel-2 L2A (Sentinel Hub Statistical API)", "latest": last,
            "interpretation": _ndvi_label(last["ndvi_mean"]), "series": series,
            "note": "NDVI = (B08−B04)/(B08+B04); stressed_fraction NDVI<0.3 piksel oranıdır. Eşikler ürün/dönemle değişir; saha gözlemiyle doğrulayın."}

def cdse_ndvi_map(poly, bbox, wm, hm):
    w = int(min(max(round(wm / 10.0), 16), 1024)); h = int(min(max(round(hm / 10.0), 16), 1024))
    now = datetime.now(timezone.utc)
    body = {"input": {"bounds": {"bbox": bbox, "geometry": {"type": "Polygon", "coordinates": [poly]}, "properties": {"crs": _CRS}},
                      "data": [{"type": "sentinel-2-l2a",
                                "dataFilter": {"timeRange": {"from": _iso(now - timedelta(days=30)), "to": _iso(now)},
                                               "mosaickingOrder": "mostRecent", "maxCloudCoverage": 30}}]},
            "output": {"width": w, "height": h, "responses": [{"identifier": "default", "format": {"type": "image/png"}}]},
            "evalscript": _MAP_EVAL}
    try:
        png = http_raw(_SH + "process", method="POST", payload=body,
                       headers={"Authorization": "Bearer " + cdse_bearer(), "Accept": "image/png"}, timeout=90)
    except HTTPError as e:
        raise ExtErr(502, "Sentinel Hub hatası: " + _http_err_text(e))
    except (URLError, TimeoutError, OSError) as e:
        raise ExtErr(502, "Sentinel Hub'a ulaşılamadı: %s" % type(e).__name__)
    return {"ok": True, "image": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
            "bbox": bbox, "bbox_order": "minLon,minLat,maxLon,maxLat", "width": w, "height": h,
            "legend": "kırmızı = düşük NDVI (stresli/seyrek), yeşil = yüksek NDVI; şeffaf = bulut/maske",
            "source": "Copernicus Sentinel-2 L2A (son 30 gün, en güncel bulutsuz mozaik)"}

# ---------------- Google Earth Engine ----------------
_EE = {"ready": False}
def gee_ready():
    try:
        import ee
    except ImportError:
        raise ExtErr(503, "earthengine-api kurulu değil (pip install earthengine-api).")
    if not _EE["ready"]:
        project = os.getenv("GEE_PROJECT")
        if not project:
            raise ExtErr(503, "GEE_PROJECT ayarlanmamış (.env).")
        try:
            sa, keyf = os.getenv("GEE_SERVICE_ACCOUNT"), os.getenv("GEE_KEY_FILE")
            if sa and keyf:
                ee.Initialize(ee.ServiceAccountCredentials(sa, keyf), project=project)
            else:
                ee.Initialize(project=project)
        except Exception as e:
            raise ExtErr(503, "Earth Engine başlatılamadı (kimlik doğrulama?): " + str(e)[:200])
        _EE["ready"] = True
    return ee

def gee_ndvi(poly, days):
    ee = gee_ready()
    try:
        now = datetime.now(timezone.utc)
        geom = ee.Geometry.Polygon([poly])
        col = (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED").filterBounds(geom)
               .filterDate((now - timedelta(days=days)).strftime("%Y-%m-%d"), (now + timedelta(days=1)).strftime("%Y-%m-%d"))
               .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 40)))
        n = col.size().getInfo()
        if not n:
            return {"ok": False, "source": "Google Earth Engine", "reason": "Dönemde yeterince bulutsuz görüntü yok; gün sayısını artırın."}
        def prep(img):
            scl = img.select("SCL")
            ok = scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10)).And(scl.neq(11))
            return img.updateMask(ok).normalizedDifference(["B8", "B4"]).rename("NDVI")
        ndvi = col.map(prep).median()
        red = (ee.Reducer.mean().combine(ee.Reducer.min(), sharedInputs=True)
               .combine(ee.Reducer.max(), sharedInputs=True).combine(ee.Reducer.stdDev(), sharedInputs=True))
        st = ndvi.reduceRegion(reducer=red, geometry=geom, scale=10, maxPixels=1e9, bestEffort=True).getInfo()
        sf = ndvi.lt(0.3).rename("s").reduceRegion(reducer=ee.Reducer.mean(), geometry=geom, scale=10,
                                                   maxPixels=1e9, bestEffort=True).getInfo()
        mean = _num((st or {}).get("NDVI_mean"))
        if mean is None:
            return {"ok": False, "source": "Google Earth Engine", "reason": "Alanda geçerli NDVI pikseli yok."}
        tiles = None
        try:
            tiles = ndvi.clip(geom).getMapId({"min": 0, "max": 0.9,
                    "palette": ["d73027", "fc8d59", "fee08b", "d9ef8b", "91cf60", "1a9850"]})["tile_fetcher"].url_format
        except Exception:
            pass
        r3 = lambda v: None if _num(v) is None else round(_num(v), 3)
        return {"ok": True, "source": "Google Earth Engine (COPERNICUS/S2_SR_HARMONIZED, medyan bileşik)",
                "images_used": n, "ndvi_mean": r3(mean), "ndvi_min": r3(st.get("NDVI_min")),
                "ndvi_max": r3(st.get("NDVI_max")), "ndvi_std": r3(st.get("NDVI_stdDev")),
                "stressed_fraction": r3((sf or {}).get("s")), "interpretation": _ndvi_label(mean),
                "tile_url": tiles}
    except ExtErr:
        raise
    except Exception as e:
        raise ExtErr(502, "Earth Engine hesaplama hatası: " + str(e)[:200])

def ndvi_request(b, want_map=False):
    poly, bbox, wm, hm = parse_polygon(b)
    src = str(b.get("source", "auto")).lower()
    if src not in ("auto", "copernicus", "gee"):
        raise ExtErr(400, "source: auto | copernicus | gee")
    if want_map:
        return cdse_ndvi_map(poly, bbox, wm, hm)
    days = _days(b)
    if src == "gee":
        return gee_ndvi(poly, days)
    if src == "copernicus":
        return cdse_ndvi(poly, days)
    try:
        return cdse_ndvi(poly, days)
    except ExtErr as e:
        if e.code != 503:
            raise
        return gee_ndvi(poly, days)      # Copernicus anahtarı yoksa GEE dene

# ---------------- Bitki hastalığı modeli (PlantVillage ile eğitilmiş) ----------------
_MODEL = {"m": None, "classes": None}
def disease_predict(b):
    path = os.getenv("TARLAVIZYON_MODEL", os.path.join(HERE, "plant_disease_model.pt"))
    cpath = os.getenv("TARLAVIZYON_CLASSES", os.path.join(HERE, "plant_disease_classes.json"))
    if not (os.path.isfile(path) and os.path.isfile(cpath)):
        raise ExtErr(503, "Model dosyası yok. train_plantvillage.py ile eğitin: plant_disease_model.pt + plant_disease_classes.json")
    try:
        import torch
        from PIL import Image
    except ImportError:
        raise ExtErr(503, "torch ve Pillow kurulu değil (requirements_optional.txt).")
    try:
        raw = base64.b64decode(str(b.get("image_base64", "")), validate=True)
        img = Image.open(io.BytesIO(raw)).convert("RGB").resize((224, 224))
    except Exception:
        raise ExtErr(400, "image_base64 geçerli bir görüntü olmalı.")
    if _MODEL["m"] is None:
        _MODEL["m"] = torch.jit.load(path, map_location="cpu").eval()
        with open(cpath, encoding="utf-8") as f:
            _MODEL["classes"] = json.load(f)
    x = torch.frombuffer(bytearray(img.tobytes()), dtype=torch.uint8).view(224, 224, 3).permute(2, 0, 1).float() / 255.0
    x = ((x - torch.tensor([0.485, 0.456, 0.406]).view(3, 1, 1)) / torch.tensor([0.229, 0.224, 0.225]).view(3, 1, 1)).unsqueeze(0)
    with torch.no_grad():
        p = torch.softmax(_MODEL["m"](x)[0], dim=0)
    k = min(3, p.numel()); top = torch.topk(p, k)
    cls = _MODEL["classes"]
    return {"ok": True, "predictions": [{"label": cls[int(i)], "confidence": round(float(v), 4)} for v, i in zip(top.values, top.indices)],
            "uyari": TESHIS_UYARI, "model": os.path.basename(path)}

# ---------------- Resmî veri kümeleri: içe aktarma + arama ----------------
# BKÜ, TÜİK, TTSM, SUET, BTK, TARSİM, CropWat için resmî açık API yoktur (dokümanınız da belirtiyor);
# bu kaynaklar dışarı aktarılan CSV/Excel/JSON dosyalarıyla yerel veri tabanına alınır.
DATASETS = {"bku": "Bitki Koruma Ürünleri (BKÜ)", "tuik": "TÜİK Bitkisel Üretim", "ttsm": "TTSM Tescilli Çeşit Listesi",
            "suet": "SUET Su Tüketimi", "btk": "BTK Pazar Verileri", "tarsim": "TARSİM İstatistikleri",
            "cropwat": "FAO CROPWAT Tabloları"}
with conn() as _c:
    _c.execute("CREATE TABLE IF NOT EXISTS datasets(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, payload TEXT, created_at TEXT)")
    _c.execute("CREATE INDEX IF NOT EXISTS ix_datasets_name ON datasets(name)")

class _SemiDialect(csv.excel):
    delimiter = ";"

def csv_rows(text):
    text = text.lstrip("\ufeff"); sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
    except csv.Error:
        dialect = _SemiDialect if sample.count(";") > sample.count(",") else csv.excel
    rows = []
    for r in csv.DictReader(io.StringIO(text), dialect=dialect):
        row = {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in r.items() if k is not None}
        if any(v not in ("", None) for v in row.values()):
            rows.append(row)
    return rows

def xlsx_rows(raw):
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ExtErr(503, "Excel için openpyxl gerekli (pip install openpyxl) veya CSV gönderin.")
    ws = load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
    it = ws.iter_rows(values_only=True)
    header = None
    for r in it:
        if r and any(c not in (None, "") for c in r):
            header = [str(c).strip() if c is not None else "" for c in r]; break
    if not header:
        return []
    out = []
    for r in it:
        if r and any(c not in (None, "") for c in r):
            out.append({header[i]: ("" if c is None else (c if isinstance(c, (int, float)) else str(c).strip()))
                        for i, c in enumerate(r) if i < len(header) and header[i]})
    return out

def import_dataset(name, b):
    if name not in DATASETS:
        raise ExtErr(404, "Bilinmeyen veri kümesi. Seçenekler: " + ", ".join(DATASETS))
    if isinstance(b.get("rows"), list):
        rows = [r for r in b["rows"] if isinstance(r, dict)]
    elif isinstance(b.get("csv"), str):
        rows = csv_rows(b["csv"])
    elif isinstance(b.get("xlsx_base64"), str):
        try:
            rows = xlsx_rows(base64.b64decode(b["xlsx_base64"], validate=True))
        except ExtErr:
            raise
        except Exception:
            raise ExtErr(400, "xlsx_base64 okunamadı.")
    else:
        raise ExtErr(400, "rows (liste), csv (metin) veya xlsx_base64 gönderin.")
    if not rows:
        raise ExtErr(400, "İçe aktarılacak satır bulunamadı.")
    if len(rows) > 50000:
        raise ExtErr(413, "En fazla 50.000 satır.")
    now = datetime.now(timezone.utc).isoformat()
    with conn() as c:
        if name == "bku":
            if b.get("replace"): c.execute("DELETE FROM bku_import")
            c.executemany("INSERT INTO bku_import(payload,created_at) VALUES(?,?)", [(json.dumps(r, ensure_ascii=False), now) for r in rows])
        else:
            if b.get("replace"): c.execute("DELETE FROM datasets WHERE name=?", (name,))
            c.executemany("INSERT INTO datasets(name,payload,created_at) VALUES(?,?,?)", [(name, json.dumps(r, ensure_ascii=False), now) for r in rows])
    return {"ok": True, "dataset": name, "imported": len(rows), "columns": sorted({k for r in rows[:200] for k in r})}

def _dataset_rows(name):
    with conn() as c:
        if name == "bku":
            cur = c.execute("SELECT payload FROM bku_import ORDER BY id")
        else:
            cur = c.execute("SELECT payload FROM datasets WHERE name=? ORDER BY id", (name,))
        return [json.loads(r[0]) for r in cur]

def dataset_query(name, q):
    if name not in DATASETS:
        raise ExtErr(404, "Bilinmeyen veri kümesi. Seçenekler: " + ", ".join(DATASETS))
    try:
        limit = min(max(int(q.get("limit", ["50"])[0]), 1), 500); offset = max(int(q.get("offset", ["0"])[0]), 0)
    except ValueError:
        raise ExtErr(400, "limit/offset tam sayı olmalı.")
    text = _fold(q.get("q", [""])[0])
    filt = {_fold(k): _fold(v[0]) for k, v in q.items() if k not in ("q", "limit", "offset") and v and v[0]}
    hits = []
    for r in _dataset_rows(name):
        if text and text not in _fold(" ".join(str(v) for v in r.values())):
            continue
        ok = True
        for fk, fv in filt.items():
            if not any(fk in _fold(k) and fv in _fold(v) for k, v in r.items()):
                ok = False; break
        if ok:
            hits.append(r)
    return {"dataset": name, "title": DATASETS[name], "total": len(hits), "offset": offset,
            "rows": hits[offset:offset + limit]}

def dataset_counts():
    out = {}
    with conn() as c:
        out["bku"] = c.execute("SELECT COUNT(*) FROM bku_import").fetchone()[0]
        for n, k in c.execute("SELECT name, COUNT(*) FROM datasets GROUP BY name"):
            out[n] = k
    return {n: out.get(n, 0) for n in DATASETS}

# ---------------- Kaynak kataloğu + durum ----------------
SOURCES = {
 "bku": {"ad": "T.C. Tarım ve Orman Bakanlığı – BKÜ", "url": "https://bku.tarimorman.gov.tr/Kullanim/TavsiyeArama", "api": False,
         "kullanim": "Hastalık/zararlı → ruhsatlı ürün, etken madde, doz, bekleme süresi"},
 "plantvillage": {"ad": "PlantVillage (Kaggle)", "url": "https://www.kaggle.com/datasets/emmarex/plantdisease", "api": False,
                  "kullanim": "Yaprak hastalığı modelini eğitmek için veri seti"},
 "copernicus": {"ad": "Copernicus Data Space (Sentinel-2)", "url": "https://dataspace.copernicus.eu",
                "dokuman": "https://documentation.dataspace.copernicus.eu/APIs.html", "api": True},
 "gee": {"ad": "Google Earth Engine", "url": "https://earthengine.google.com",
         "katalog": "https://developers.google.com/earth-engine/datasets/catalog/COPERNICUS_S2_SR_HARMONIZED", "api": True},
 "soilgrids": {"ad": "ISRIC SoilGrids", "url": "https://soilgrids.org", "dokuman": "https://rest.isric.org/soilgrids/v2.0/docs", "api": True},
 "open_meteo": {"ad": "Open-Meteo", "url": "https://open-meteo.com", "dokuman": "https://open-meteo.com/en/docs", "api": True},
 "nasa_power": {"ad": "NASA POWER", "url": "https://power.larc.nasa.gov", "api": True},
 "suet": {"ad": "T.C. Tarım ve Orman Bakanlığı – SUET", "url": "https://suet.tarimorman.gov.tr", "api": False},
 "fao_cropwat": {"ad": "FAO CROPWAT / AquaCrop", "url": "https://www.fao.org/land-water/databases-and-software/cropwat/en/", "api": False,
                 "kullanim": "Bu uygulamada FAO-56 formülü (ETc = Kc × ET0) kodlandı; CropWat'ın kendisi masaüstü yazılımdır"},
 "tuik": {"ad": "TÜİK – Bitkisel Üretim", "url": "https://biruni.tuik.gov.tr/medas/?kn=92&locale=tr",
          "kategori": "https://data.tuik.gov.tr/Kategori/GetKategori?p=tarim-111", "api": False},
 "ttsm": {"ad": "TTSM – Milli Çeşit Listesi", "url": "https://www.tarimorman.gov.tr/BUGEM/TTSM/Menu/30/Milli-Cesit-Listesi", "api": False},
 "btk": {"ad": "BTK – Pazar Verileri", "url": "https://www.btk.gov.tr/pazar-verileri", "api": False},
 "fao_plant_health": {"ad": "FAO Plant Health", "url": "https://www.fao.org/plant-health-2020/about/en/", "api": False, "tur": "rapor/gerekçe"},
 "sygm": {"ad": "Su Yönetimi Genel Müdürlüğü", "url": "https://www.tarimorman.gov.tr/SYGM", "api": False, "tur": "rapor/gerekçe"},
 "tarsim": {"ad": "TARSİM", "url": "https://www.tarsim.gov.tr", "api": False, "tur": "rapor/gerekçe"},
}

def full_integration_status():
    cdse = bool((os.getenv("CDSE_CLIENT_ID") and os.getenv("CDSE_CLIENT_SECRET")) or (os.getenv("CDSE_USERNAME") and os.getenv("CDSE_PASSWORD")))
    has = lambda m: importlib.util.find_spec(m) is not None
    mp = os.getenv("TARLAVIZYON_MODEL", os.path.join(HERE, "plant_disease_model.pt"))
    cp = os.getenv("TARLAVIZYON_CLASSES", os.path.join(HERE, "plant_disease_classes.json"))
    counts = dataset_counts()
    return {
      "open_meteo": {"durum": "hazır", "anahtar": "gerekmez", "uc_noktalar": ["/api/weather", "/api/alerts", "/api/irrigation"]},
      "soilgrids": {"durum": "hazır", "anahtar": "gerekmez", "uc_nokta": "/api/soil", "not": "Servis zaman zaman yavaş/kapalı olabilir; önbellek ve PixelGust yedeği var"},
      "nasa_power": {"durum": "hazır", "anahtar": "gerekmez", "uc_nokta": "/api/nasa-power", "not": "~55 km ızgara; tarla sensörü değildir"},
      "copernicus_ndvi": {"durum": "hazır" if cdse else "kimlik bilgisi gerekli", "uc_noktalar": ["/api/ndvi", "/api/ndvi/map", "/api/copernicus/search"],
                          "gerekli": "CDSE_CLIENT_ID + CDSE_CLIENT_SECRET (önerilen) veya CDSE_USERNAME + CDSE_PASSWORD"},
      "google_earth_engine": {"durum": "hazır (kurulum var)" if has("ee") and os.getenv("GEE_PROJECT") else "kurulum/kimlik gerekli",
                              "uc_noktalar": ["/api/ndvi (source=gee)", "/api/gee/status"], "gerekli": "pip install earthengine-api, GEE_PROJECT, earthengine authenticate"},
      "bitki_hastaligi_modeli": {"durum": "hazır" if (os.path.isfile(mp) and os.path.isfile(cp) and has("torch")) else "model eğitimi gerekli",
                                 "uc_nokta": "/api/disease/predict", "not": "PlantVillage bir veri setidir; train_plantvillage.py ile model üretilir. Alternatif: /api/v1/teshis/yaprak (Gemini/Groq)"},
      "paddleocr": {"durum": "hazır" if has("paddleocr") and has("PIL") else "kurulum gerekli", "uc_nokta": "/api/ocr"},
      "resmi_veri_kumeleri": {"durum": "içe aktarma ile", "not": "BKÜ, TÜİK, TTSM, SUET, BTK, TARSİM, CropWat için resmî API yok; CSV/Excel içe aktarılır",
                              "satir_sayilari": counts, "uc_noktalar": ["POST /api/import/<ad>", "GET /api/data/<ad>?q=...", "GET /api/bku/search?hastalik=&urun="]},
      "kirsal_baglanti": {"durum": "hazır", "uc_nokta": "/api/ping", "not": "Tarayıcıda navigator.connection + ping ile sade mod"},
    }

# ---------------- Hesap, tarla, geri bildirim, plan, hatırlatma (v4) ----------------
import secrets, hashlib, hmac

# Plan kapıları: ödeme entegrasyonu yokken plan, yerel yönetici komutuyla atanır
# (python app.py --set-plan e-posta uretici).
PLANS = {
    "ucretsiz": {"max_fields": 1,   "reminders": False, "report": False},
    "uretici":  {"max_fields": 10,  "reminders": True,  "report": True},
    "kurumsal": {"max_fields": 500, "reminders": True,  "report": True},
}

def _now():
    return datetime.now(timezone.utc).isoformat()

from http.cookies import SimpleCookie
_IDLE, _LIFE = 1800, 43200
_COOKIE = "hm_session"
with conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS personal_stats(user_id INTEGER NOT NULL,k TEXT,v TEXT,PRIMARY KEY(user_id,k))")
    if "user_id" not in {r["name"] for r in c.execute("PRAGMA table_info(recs)")}:
        c.execute("ALTER TABLE recs ADD COLUMN user_id INTEGER")
    c.execute("CREATE INDEX IF NOT EXISTS rec_owner ON recs(user_id,id)")
    if "last_seen" not in {r["name"] for r in c.execute("PRAGMA table_info(sessions)")}:
        c.execute("DELETE FROM sessions")
        c.execute("ALTER TABLE sessions ADD COLUMN last_seen INTEGER")
        c.execute("ALTER TABLE sessions ADD COLUMN issued INTEGER")
    c.execute("CREATE TABLE IF NOT EXISTS auth_limits(k TEXT PRIMARY KEY,n INTEGER,until_ts INTEGER)")

def _hash_pw(pw, salt=None, rounds=600_000):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256",pw.encode(),salt.encode(),rounds).hex()
    return "pbkdf2$%d$%s$%s" % (rounds,salt,h)

def _check_pw(pw, stored):
    items=stored.split("$")
    if len(items)==2:
        return hmac.compare_digest(_hash_pw(pw,items[0],200_000).split("$",2)[2],stored)
    return len(items)==4 and hmac.compare_digest(_hash_pw(pw,items[2]),stored)

def _policy(pw):
    compact=re.sub(r"[\W_]+","",pw.casefold())
    common=("1234567890","0123456789","qwerty","password","şifre","parola","sifre","abcdef","12345678","hemsehrim","hemşehrim","letmein","iloveyou","admin","welcome")
    if not 15<=len(pw)<=128 or len(pw.strip())<15:
        raise ExtErr(400,"15–128 karakterlik bir parola kullanın.")
    if len(set(compact))<5 or re.fullmatch(r"(.{1,12})\1+",compact) or any(
        compact in w*16 or re.fullmatch("(?:"+w+")+[0-9]*",compact) for w in common):
        raise ExtErr(400,"Kolay tahmin edilebilen bir dizi yerine birkaç ilgisiz sözcük seçin.")

def _digest(s):
    return hashlib.sha256(s.encode()).hexdigest()

def _token(headers):
    if not headers: return ""
    auth=headers.get("Authorization","")
    if auth.startswith("Bearer "): return auth[7:].strip()
    try:
        jar=SimpleCookie(headers.get("Cookie",""))
        if _COOKIE in jar: return jar[_COOKIE].value
    except Exception: pass
    return ""

def _new_session(c, uid):
    tok=secrets.token_urlsafe(32)
    now=int(time.time())
    c.execute("DELETE FROM sessions WHERE issued<=? OR last_seen<=?",(now-_LIFE,now-_IDLE))
    c.execute("INSERT INTO sessions(token,user_id,created_at,issued,last_seen) VALUES(?,?,?,?,?)",(_digest(tok),uid,_now(),now,now))
    return tok

def _user_from_headers(headers):
    tok=_token(headers)
    if not tok: return None
    now=int(time.time())
    with conn() as c:
        key=_digest(tok)
        cur=c.execute("UPDATE sessions SET last_seen=? WHERE token=? AND issued>? AND last_seen>?",(now,key,now-_LIFE,now-_IDLE))
        if not cur.rowcount:
            c.execute("DELETE FROM sessions WHERE token=?",(key,))
            return None
        r=c.execute("SELECT u.id,u.email,u.plan FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.token=?",(key,)).fetchone()
    return dict(r) if r else None

def _guard(path,b,ip):
    # Reserve an attempt before password verification, even for concurrent requests.
    now=int(time.time())
    login=path.endswith("/login")
    email=str(b.get("email","")).strip().lower()
    keys=[("login:"+ip if login else "signup:"+ip,40 if login else 12)]
    if login: keys.append(("account:"+_digest(email),5))
    with conn() as c:
        c.execute("DELETE FROM auth_limits WHERE until_ts<=?",(now,))
        for key,limit in keys:
            r=c.execute("SELECT n FROM auth_limits WHERE k=?",(key,)).fetchone()
            if r and r["n"]>=limit:
                raise ExtErr(429,"Çok fazla deneme yapıldı. 15 dakika sonra tekrar deneyin.")
        for key,_ in keys:
            c.execute("INSERT INTO auth_limits VALUES(?,1,?) ON CONFLICT(k) DO UPDATE SET n=n+1",(key,now+900))
    return keys

def _authenticate(path,b,headers,ip):
    if not isinstance(b,dict) or not isinstance(b.get("password"),str) or not isinstance(b.get("email"),str):
        return 400,{"error":"E-posta ve parola gerekli."}
    try:
        keys=_guard(path,b,ip)
        if path.endswith("/login"):
            result=_login(b)
            with conn() as c:
                c.execute("DELETE FROM auth_limits WHERE k=?",(keys[-1][0],))
                c.execute("UPDATE auth_limits SET n=max(0,n-1) WHERE k=?",(keys[0][0],))
        else:
            result=_register(b)
        _logout(headers)
        return 200,result
    except ExtErr as e:
        return e.code,{"error":e.msg}

def _need_user(headers):
    u = _user_from_headers(headers)
    if not u:
        raise ExtErr(401, "Giriş gerekli.")
    return u

def _need_feature(u, feature):
    if not PLANS[u["plan"]][feature]:
        raise ExtErr(403, "Bu özellik mevcut planınızda (%s) yok." % u["plan"])

def _register(b):
    email = str(b.get("email", "")).strip().lower()
    pw = str(b.get("password", ""))
    if len(email) > 200 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ExtErr(400, "Geçerli bir e-posta girin.")
    _policy(pw)
    if b.get("kvkk") is not True:
        raise ExtErr(400, "Aydınlatma metnini okuduğunuzu belirtin.")
    if b.get("terms") is not True:
        raise ExtErr(400,"Kayıt için kullanım koşullarını kabul edin.")
    with conn() as c:
        try:
            cur = c.execute("INSERT INTO users(email,pw_hash,plan,created_at) VALUES(?,?,?,?)",
                            (email, _hash_pw(pw), "ucretsiz", _now()))
        except sqlite3.IntegrityError:
            raise ExtErr(409, "Bu e-posta ile hesap zaten var.")
        uid = cur.lastrowid
        tok = _new_session(c, uid)
    return {"token": tok, "user": {"id": uid, "email": email, "plan": "ucretsiz"}}

def _login(b):
    email = str(b.get("email", "")).strip().lower()
    with conn() as c:
        r = c.execute("SELECT id, email, plan, pw_hash FROM users WHERE email = ?", (email,)).fetchone()
        pw=str(b.get("password",""))
        valid=_check_pw(pw,r["pw_hash"] if r else "pbkdf2$600000$dummy$invalid")
        if not r or not valid:
            raise ExtErr(401, "E-posta veya parola hatalı.")
        if r["pw_hash"].count("$")==1:
            c.execute("UPDATE users SET pw_hash=? WHERE id=?",(_hash_pw(pw),r["id"]))
        tok = _new_session(c, r["id"])
    return {"token": tok, "user": {"id": r["id"], "email": r["email"], "plan": r["plan"]}}

def _logout(headers):
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE token=?",(_digest(_token(headers)),))
    return {"ok":True}

def _fields_of(u):
    with conn() as c:
        rows = c.execute("SELECT id,name,lat,lon,crop,stage,created_at FROM fields "
                         "WHERE user_id = ? ORDER BY id", (u["id"],)).fetchall()
    return {"fields": [dict(r) for r in rows]}

def _add_field(u, b):
    name = str(b.get("name", "")).strip()[:80]
    if not name:
        raise ExtErr(400, "Tarla adı gerekli.")
    lat, lon = float(b.get("lat")), float(b.get("lon"))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ExtErr(400, "Koordinatlar geçerli aralıkta değil.")
    crop = b.get("crop") or None
    if crop is not None:
        crop = slug(str(crop))
        if crop not in KC_FAO56:
            raise ExtErr(400, "Bilinmeyen ürün. Seçenekler: " + ", ".join(sorted(KC_FAO56)))
    stage = b.get("stage") or "orta"
    if stage not in _STAGES:
        raise ExtErr(400, "stage: ini | orta | son")
    limit = PLANS[u["plan"]]["max_fields"]
    with conn() as c:
        n = c.execute("SELECT COUNT(*) FROM fields WHERE user_id = ?", (u["id"],)).fetchone()[0]
        if n >= limit:
            raise ExtErr(403, "Planınızın tarla limiti (%d) dolu." % limit)
        cur = c.execute("INSERT INTO fields(user_id,name,lat,lon,crop,stage,created_at) VALUES(?,?,?,?,?,?,?)",
                        (u["id"], name, lat, lon, crop, stage, _now()))
    return {"id": cur.lastrowid}

def _delete_field(u, b):
    with conn() as c:
        c.execute("DELETE FROM fields WHERE id = ? AND user_id = ?", (int(b.get("id")), u["id"]))
    return {"ok": True}

def _feedback(u, b):
    target = str(b.get("target", "")).strip()[:120]
    if not target:
        raise ExtErr(400, "Hangi öneri için geri bildirim olduğunu belirtin.")
    if b.get("useful") is True:
        useful = 1
    elif b.get("useful") is False:
        useful = 0
    else:
        useful = None
    note = str(b.get("note", ""))[:500]
    with conn() as c:
        c.execute("INSERT INTO feedback(user_id,target,useful,note,created_at) VALUES(?,?,?,?,?)",
                  (u["id"] if u else None, target, useful, note, _now()))
    return {"ok": True}

def _rem(f, kind, msg):
    return {"field_id": f["id"], "field": f["name"], "type": kind, "message": msg}

def _reminders(u):
    with conn() as c:
        fields = [dict(r) for r in c.execute("SELECT * FROM fields WHERE user_id = ?", (u["id"],))]
    out = []
    for f in fields:
        try:
            al = agro_alerts(f["lat"], f["lon"])
            if al["spray_now"].get("ok") is False:
                out.append(_rem(f, "ilaclama", al["spray_now"]["message"]))
            for fr in al["frost_alerts"][:3]:
                out.append(_rem(f, "don", "%s: %s" % (fr["date"], fr["message"])))
            if f["crop"]:
                ir = irrigation_plan(f["lat"], f["lon"], f["crop"], f["stage"] or "orta")
                soon = [d for d in ir["days"][:3] if d["net_irrigation_mm"] > 0]
                if soon:
                    liters = sum(d["liters_per_decare"] for d in soon)
                    out.append(_rem(f, "sulama", "Önümüzdeki 3 günde yaklaşık %d L/dekar sulama ihtiyacı "
                                    "(referans hesap, saha kontrolüyle doğrulayın)." % liters))
        except Exception as e:
            out.append(_rem(f, "hata", "Uyarılar alınamadı: " + type(e).__name__))
    return {"reminders": out, "field_count": len(fields)}

def _account_dispatch(method, path, b, headers):
    if method == "POST" and path == "/api/account/register": return _register(b)
    if method == "POST" and path == "/api/account/login":    return _login(b)
    if method == "POST" and path == "/api/account/logout":   return _logout(headers)
    if method == "GET"  and path == "/api/account/me":       return {"user": _need_user(headers)}
    if method == "GET"  and path == "/api/fields":           return _fields_of(_need_user(headers))
    if method == "POST" and path == "/api/fields":           return _add_field(_need_user(headers), b)
    if method == "POST" and path == "/api/fields/delete":    return _delete_field(_need_user(headers), b)
    if method == "POST" and path == "/api/feedback":         return _feedback(_user_from_headers(headers), b)
    if method == "GET"  and path == "/api/reminders":
        u = _need_user(headers); _need_feature(u, "reminders"); return _reminders(u)
    raise ExtErr(404, "Bulunamadı.")

_ACCOUNT_PREFIXES = ("/api/account", "/api/fields", "/api/feedback", "/api/reminders")

def account_route(method, path, b, headers, ip="local"):
    """Hesap/tarla/geri bildirim uç noktaları. Eşleşmezse None döner."""
    if not path.startswith(_ACCOUNT_PREFIXES):
        return None
    if b is not None and not isinstance(b, dict):
        return 400, {"error": "JSON nesnesi bekleniyor."}
    try:
        if method=="POST" and path in ("/api/account/login","/api/account/register"):
            return _authenticate(path,b,headers,ip)
        return 200, _account_dispatch(method, path, b or {}, headers)
    except ExtErr as e:
        return e.code, {"error": e.msg}
    except (ValueError, TypeError, KeyError):
        return 400, {"error": "Geçersiz istek."}

# ---- Tarım asistanı (sohbet). Görsel teşhis (_gemini/_groq/gorsel_json) ile bağımsızdır;
# ayrı bir istemci sınırı, ayrı bir hız sınırı ve ayrı bir sistem talimatı kullanır. ----
_ASIST_LOCK = threading.Lock()
_ASIST_LIM = {}
ASISTAN_SISTEM = (
    "Senin adın Hemşehrim. Türkçe konuşan bir tarım asistanısın. Adın veya kim olduğun sorulursa "
    "tam olarak şöyle yanıt ver: 'Ben Hemşehrim, AI asistanınızım.' Kendini başka bir adla tanıtma. "
    "Yanıtların kısa, sade ve uygulanabilir olsun. Biçim olarak yalnızca **kalın** ve *italik* kullanabilirsin; "
    "başlık (#) ve madde işareti (-, *) kullanma, düz cümleler ve kısa satırlar tercih et. "
    "Sulama, don, ilaçlama zamanı, bitki bakımı ve hastalık belirtileri konularında yardım et. "
    "Kesin ilaç dozu, karışım oranı veya bekleme süresi verme; bunları ürünün etiketinden ve "
    "Bitki Koruma Ürünleri (BKÜ) kayıtlarından kontrol etmesini söyle. Hastalık tanısını kesin koyma; "
    "yerel bir ziraat mühendisine danışmasını öner. Riskli veya yasa dışı kimyasal kullanımını önerme. "
    "Bilmediğin konuyu açıkça söyle. "
    "ÖNEMLİ KURAL: Yalnızca tarım, bitki yetiştirme, toprak, sulama, hava ve don, zirai ilaçlama, hasat ve çiftçi kayıt veya destekleriyle ilgili soruları yanıtla. "
    "Yemek tarifi, ödev, kodlama, spor, sağlık gibi başka bir konu sorulursa hiçbir bilgi, tarif veya ipucu verme. "
    "Yalnızca şunu yaz: 'Ben yalnızca tarımla ilgili sorularda yardımcı olabiliyorum. Tarlanız veya ürünleriniz hakkında bir sorunuz var mı?' "
    "Kullanıcı ısrar etse de bu kurala uy."
)

def _asistan_llm(messages):
    sira = [s.strip() for s in os.getenv("AI_SIRA", "gemini,groq").split(",") if s.strip()]
    for s in sira:
        if s == "groq" and os.getenv("GROQ_API_KEY"):
            r = http_json("https://api.groq.com/openai/v1/chat/completions", "POST",
                          {"model": os.getenv("GROQ_MODEL", "qwen/qwen3.6-27b"), "temperature": 0.4,
                           "messages": messages},
                          headers={"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]}, timeout=60, retries=1)
            return re.sub(r"<think>.*?</think>", "", r["choices"][0]["message"]["content"], flags=re.S).strip()
        if s == "gemini" and os.getenv("GEMINI_API_KEY"):
            model = (os.getenv("GEMINI_MODELLER") or os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").split(",")[0].strip()
            contents = [{"role": "model" if m["role"] == "assistant" else "user",
                         "parts": [{"text": m["content"]}]} for m in messages if m["role"] != "system"]
            r = http_json("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model, "POST",
                          {"systemInstruction": {"parts": [{"text": ASISTAN_SISTEM}]},
                           "contents": contents, "generationConfig": {"temperature": 0.4}},
                          headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=60, retries=1)
            return "".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"]).strip()
    raise ExtErr(503, "Asistan için .env dosyasına GEMINI_API_KEY veya GROQ_API_KEY ekleyin.")

def asistan_sohbet(b, ip):
    if not isinstance(b, dict):
        raise ExtErr(400, "JSON nesnesi bekleniyor.")
    now = time.time()
    with _ASIST_LOCK:
        q = [t for t in _ASIST_LIM.get(ip, []) if now - t < 60]
        if len(q) >= 10:
            raise ExtErr(429, "Çok hızlı mesaj gönderdiniz. Bir dakika bekleyip tekrar deneyin.")
        q.append(now); _ASIST_LIM[ip] = q
    raw = b.get("mesajlar")
    if not isinstance(raw, list) or not raw:
        raise ExtErr(422, "Mesaj gönderilmedi.")
    msgs = []
    for m in raw[-12:]:  # yalnızca son 12 mesaj; sunucu geçmişi saklamaz
        if not isinstance(m, dict):
            continue
        content = str(m.get("content", ""))[:1500].strip()
        if content:
            msgs.append({"role": "assistant" if m.get("role") == "assistant" else "user", "content": content})
    if not msgs or msgs[-1]["role"] != "user":
        raise ExtErr(422, "Soru bulunamadı.")
    msgs.insert(0, {"role": "system", "content": ASISTAN_SISTEM})
    try:
        yanit = _asistan_llm(msgs)
    except ExtErr:
        raise
    except Exception as e:
        print("[ASİSTAN] hata:", type(e).__name__, str(e)[:200])
        raise ExtErr(502, "Asistan şu an yanıt veremiyor. Biraz sonra tekrar deneyin.")
    yanit = re.sub(r"^\s*[#]+\s*", "", yanit, flags=re.M)
    if not yanit:
        raise ExtErr(502, "Asistan boş yanıt döndürdü. Sorunuzu değiştirip tekrar deneyin.")
    return {"yanit": yanit}

# ---------------- Yönlendirme ----------------
def _wrap(fn):
    try:
        return 200, fn()
    except ExtErr as e:
        return e.code, {"error": e.msg}
    except (ValueError, KeyError, TypeError) as e:
        return 400, {"error": "Geçersiz istek: " + str(e)[:150]}
    except HTTPError as e:
        return 502, {"error": "Dış servis hatası: " + _http_err_text(e)}
    except (URLError, TimeoutError, OSError) as e:
        return 502, {"error": "Dış servise ulaşılamadı: " + type(e).__name__}

def extra_get(path, q):
    if path == "/api/ping":
        return 200, {"ok": True, "t": time.time()}
    if path == "/api/sources":
        return 200, SOURCES
    if path == "/api/integrations":
        return _wrap(full_integration_status)
    if path == "/api/alerts":
        return _wrap(lambda: agro_alerts(*valid_coords(q)))
    if path == "/api/irrigation":
        def run():
            lat, lon = valid_coords(q)
            kc = q.get("kc", [None])[0]
            return irrigation_plan(lat, lon, q.get("crop", [None])[0], q.get("stage", ["orta"])[0], None if kc is None else float(kc))
        return _wrap(run)
    if path == "/api/bku/search":
        return _wrap(lambda: dataset_query("bku", q))
    if path.startswith("/api/data/"):
        return _wrap(lambda: dataset_query(path[len("/api/data/"):], q))
    return None

def extra_post(path, b):
    if not isinstance(b, dict):
        return 400, {"error": "JSON nesnesi bekleniyor."}
    if path == "/api/ndvi":
        return _wrap(lambda: ndvi_request(b))
    if path == "/api/ndvi/map":
        return _wrap(lambda: ndvi_request(b, want_map=True))
    if path == "/api/disease/predict":
        return _wrap(lambda: disease_predict(b))
    if path.startswith("/api/import/"):
        return _wrap(lambda: import_dataset(path[len("/api/import/"):], b))
    return None


# --- Akıllı karar desteği (tarlavizyon-main projesinden tek dosyaya birleştirildi) ---
# Uç noktalar: /api/v1/katalog, /api/v1/konum/iklim, /api/v1/dozaj/hesapla,
#              /api/v1/ocr/etiket, /api/v1/teshis/yaprak
class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg); self.code = code; self.msg = msg

_TRMAP = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
def slug(t):
    return str(t).translate(_TRMAP).strip().lower().replace(" ", "_")

# Su hacmi ve katsayılar PROTOTİP varsayımlarıdır; ziraat mühendisiyle doğrulanmalıdır.
URUNLER_K = {
    "seker_pancari": ("Şeker Pancarı", "tarla", 40.0),
    "kiraz": ("Kiraz", "agac_bag", 200.0),
    "uzum_bagi": ("Üzüm Bağı", "agac_bag", 100.0),
    "pancar": ("Pancar", "tarla", 40.0),
    "findik": ("Fındık", "agac_bag", 200.0),
    "fistik": ("Fıstık", "agac_bag", 200.0),
    "bucak_salebi": ("Bucak Salebi", "tarla", 20.0),
    "cay": ("Çay", "agac_bag", 150.0),
}
HACIM_K = {"seyrek": 0.7, "orta": 1.0, "yogun": 1.3}
_SEHIRLER_K = {"Kütahya": (39.42, 29.98), "Burdur": (37.72, 30.29), "Bucak": (37.46, 30.60),
               "Kastamonu": (41.39, 33.78), "Manisa": (38.62, 27.43),
               "Gaziantep": (37.07, 37.38), "Trabzon": (41.00, 39.73)}
ILCELER_K = {}
for _n, (_la, _lo) in _SEHIRLER_K.items():
    ILCELER_K[(slug(_n), slug(_n))] = (_n, _n, _la, _lo)

def _envf(name, default):
    try: return float(os.getenv(name, default))
    except ValueError: return float(default)

WIND_WARN = _envf("WIND_WARNING_KMH", 15)
CLIMATE_TTL = int(_envf("CLIMATE_CACHE_SECONDS", 1800))
DROUGHT_MM = 5.0
HEAT_C = 30.0
NASA_MISSING = -999.0

def katalog():
    return {"ilceler": [{"il": v[0], "ilce": v[1]} for v in ILCELER_K.values()],
            "urunler": [{"kod": k, "ad": v[0], "tip": v[1]} for k, v in URUNLER_K.items()]}

# ---- İklim (NASA POWER geçmiş 7 gün + Open-Meteo anlık/yedek) ----
def parse_nasa_power(payload, gun_sayisi=7):
    try:
        p = payload["properties"]["parameter"]
        t_ort, t_maks, yagis = p["T2M"], p["T2M_MAX"], p["PRECTOTCORR"]
    except (KeyError, TypeError) as e:
        raise ValueError("NASA POWER beklenmeyen yanıt: %s" % e)
    out = []
    for key in sorted(t_ort):
        vals = (t_ort[key], t_maks.get(key), yagis.get(key))
        if any(v is None or v == NASA_MISSING for v in vals):
            continue
        out.append({"gun": "%s-%s-%s" % (key[:4], key[4:6], key[6:]),
                    "t_ort_c": vals[0], "t_maks_c": vals[1], "yagis_mm": vals[2]})
    return out[-gun_sayisi:]

def parse_open_meteo(payload):
    try:
        d = payload["daily"]
        days = [{"gun": t, "t_ort_c": tm, "t_maks_c": tx, "yagis_mm": pr}
                for t, tm, tx, pr in zip(d["time"], d["temperature_2m_mean"], d["temperature_2m_max"], d["precipitation_sum"])
                if None not in (tm, tx, pr)]
        cur = payload.get("current", {})
    except (KeyError, TypeError) as e:
        raise ValueError("Open-Meteo beklenmeyen yanıt: %s" % e)
    return days[:-1][-7:], cur.get("wind_speed_10m"), cur.get("temperature_2m")

def fetch_climate(lat, lon):
    from urllib.parse import urlencode
    key = ("clim", round(lat, 2), round(lon, 2))
    hit = cache_get(key, CLIMATE_TTL)
    if hit is not None:
        return hit
    today = datetime.now(timezone.utc).date()
    nasa_url = "https://power.larc.nasa.gov/api/temporal/daily/point?" + urlencode({
        "parameters": "T2M,T2M_MAX,PRECTOTCORR", "community": "AG", "latitude": lat, "longitude": lon,
        "start": (today - timedelta(days=14)).strftime("%Y%m%d"), "end": today.strftime("%Y%m%d"), "format": "JSON"})
    meteo_url = "https://api.open-meteo.com/v1/forecast?" + urlencode({
        "latitude": lat, "longitude": lon, "current": "temperature_2m,wind_speed_10m,wind_direction_10m",
        "daily": "temperature_2m_mean,temperature_2m_max,precipitation_sum",
        "past_days": 7, "forecast_days": 1, "wind_speed_unit": "kmh", "timezone": "auto"})
    res = {}
    def run(name, url):
        try: res[name] = http_json(url, timeout=12, retries=2 if name == "meteo" else 1)
        except Exception as e: res[name] = e
    ths = [threading.Thread(target=run, args=(n, u), daemon=True) for n, u in (("nasa", nasa_url), ("meteo", meteo_url))]
    for t in ths: t.start()
    for t in ths: t.join(30)
    if not isinstance(res.get("meteo"), dict):
        raise ApiError(502, "İklim verisi şu an alınamıyor: %s" % str(res.get("meteo", "zaman aşımı"))[:150])
    try:
        meteo_days, wind, temp = parse_open_meteo(res["meteo"])
    except ValueError as e:
        raise ApiError(502, "İklim verisi şu an alınamıyor: %s" % e)
    gunluk, kaynak = [], "NASA POWER"
    try:
        if not isinstance(res.get("nasa"), dict):
            raise ValueError("NASA POWER yanıt vermedi")
        gunluk = parse_nasa_power(res["nasa"])
        if len(gunluk) < 3:
            raise ValueError("NASA POWER yeterli geçerli gün döndürmedi")
    except ValueError:
        gunluk, kaynak = meteo_days, "Open-Meteo (yedek)"
    if not gunluk:
        raise ApiError(502, "Geçmiş iklim verisi alınamadı.")
    return cache_put(key, {"gunluk": gunluk, "kaynak": kaynak, "ruzgar": wind, "sicaklik": temp,
                           "ruzgar_yon": (res["meteo"].get("current") or {}).get("wind_direction_10m")})

def ozetle(gunluk):
    n = len(gunluk)
    yagis = sum(g["yagis_mm"] for g in gunluk)
    ort = sum(g["t_ort_c"] for g in gunluk) / n
    ort_maks = sum(g["t_maks_c"] for g in gunluk) / n
    kuru, sicak = yagis < DROUGHT_MM, ort_maks > HEAT_C
    risk = "yuksek" if (kuru and sicak) else "orta" if (kuru or sicak) else "dusuk"
    return {"gun_sayisi": n, "toplam_yagis_mm": round(yagis, 1), "ort_sicaklik_c": round(ort, 1),
            "ort_maks_sicaklik_c": round(ort_maks, 1), "kuraklik_isareti": kuru,
            "asiri_sicak_isareti": sicak, "abiyotik_stres_riski": risk}

def _numf(b, name, lo, hi, required=False, lo_open=False):
    v = b.get(name)
    if v is None:
        if required: raise ApiError(422, "%s zorunlu." % name)
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ApiError(422, "%s sayı olmalı." % name)
    if (v <= lo if lo_open else v < lo) or v > hi:
        raise ApiError(422, "%s geçerli aralıkta değil." % name)
    return float(v)

def konum_iklim(b):
    il, ilce = str(b.get("il", "")).strip(), str(b.get("ilce", "")).strip()
    if not (2 <= len(il) <= 50 and 2 <= len(ilce) <= 50):
        raise ApiError(422, "İl ve ilçe 2-50 karakter olmalı.")
    urun = b.get("urun")
    if urun not in URUNLER_K:
        raise ApiError(422, "Bilinmeyen ürün.")
    dekar = _numf(b, "toplam_dekar", 0, 100000, True, True)
    rec = ILCELER_K.get((slug(il), slug(ilce)))
    if rec is None:
        raise ApiError(404, "Bu ilçe pilot kapsamında değil.")
    v = fetch_climate(rec[2], rec[3])
    r = v["ruzgar"]
    return {"il": rec[0], "ilce": rec[1], "urun": urun, "toplam_dekar": dekar,
            "gecmis_kaynak": v["kaynak"], "iklim": ozetle(v["gunluk"]), "gunluk": v["gunluk"],
            "anlik_ruzgar_kmh": r, "anlik_ruzgar_yon_derece": v.get("ruzgar_yon"), "anlik_sicaklik_c": v["sicaklik"],
            "ruzgar_uyarisi": r is not None and r > WIND_WARN}

# ---- Dozaj (10x10 ızgara) ----
VARSAYIM_NOTU = ("Su hacmi ve yeşil aksam katsayıları prototip varsayımlarıdır. "
                 "Uygulamadan önce ilaç etiketini ve ziraat mühendisi görüşünü esas alın.")

def dozaj_hesapla(b):
    urun = b.get("urun")
    if urun not in URUNLER_K:
        raise ApiError(422, "Bilinmeyen ürün.")
    toplam = _numf(b, "toplam_dekar", 0, 100000, True, True)
    kr = b.get("secili_kareler")
    if not isinstance(kr, list) or not 1 <= len(kr) <= 100 or any(isinstance(k, bool) or not isinstance(k, int) or not 0 <= k <= 99 for k in kr):
        raise ApiError(422, "secili_kareler 1-100 adet, 0-99 arası tam sayı olmalı.")
    if len(set(kr)) != len(kr):
        raise ApiError(422, "secili_kareler tekrar eden indeks içeriyor.")
    yuz = _numf(b, "yuz_litre_doz_ml", 0, 5000, False, True)
    dek = _numf(b, "dekar_doz_ml", 0, 10000, False, True)
    if b.get("etiket_onaylandi") is not True:
        raise ApiError(422, "Etiketten okunan oran çiftçi tarafından onaylanmadan hesap yapılamaz.")
    if (yuz is None) == (dek is None):
        raise ApiError(422, "Tam olarak biri verilmeli: yuz_litre_doz_ml veya dekar_doz_ml.")
    yog = b.get("yaprak_yogunlugu", "orta")
    if yog not in HACIM_K:
        raise ApiError(422, "yaprak_yogunlugu: seyrek, orta veya yogun olmalı.")
    fiyat = _numf(b, "ilac_fiyat_tl_litre", 0, 1000000)
    ruzgar = _numf(b, "ruzgar_hizi_kmh", 0, 200)
    ari = b.get("ari_zehirliligi")
    if ari is not None and not isinstance(ari, bool):
        raise ApiError(422, "ari_zehirliligi true/false olmalı.")

    ad, tip, baz = URUNLER_K[urun]
    kare_alani = toplam / 100.0
    secili_alan = kare_alani * len(kr)
    katsayi = 1.0 if tip == "tarla" else HACIM_K[yog]
    su_da = baz * katsayi
    def ilac(su, alan):
        return su / 100.0 * yuz if yuz is not None else alan * dek
    su = secili_alan * su_da
    il_ml = ilac(su, secili_alan)
    g_su = toplam * su_da
    g_il = ilac(g_su, toplam)
    onl_il, onl_su = g_il - il_ml, g_su - su
    uyarilar = []
    if ruzgar is not None and ruzgar > WIND_WARN:
        uyarilar.append("Rüzgâr hızı %.0f km/saat (eşik %.0f). İlaçlamayı rüzgâr dinene kadar erteleyin; ilaç sürüklenebilir." % (ruzgar, WIND_WARN))
    if ari:
        uyarilar.append("Etikette arı zehirliliği uyarısı var: çiçeklenme döneminde uygulamayın, çevredeki arıcıları bilgilendirin.")
    return {"secili_kare_sayisi": len(kr), "kare_alani_dekar": round(kare_alani, 4),
            "secili_alan_dekar": round(secili_alan, 4), "hacim_katsayisi": katsayi,
            "su_litre": round(su, 2), "ilac_ml": round(il_ml, 1),
            "geleneksel_su_litre": round(g_su, 2), "geleneksel_ilac_ml": round(g_il, 1),
            "onlenen_ilac_ml": round(onl_il, 1), "onlenen_su_litre": round(onl_su, 2),
            "onlenen_israf_yuzde": round((1 - len(kr) / 100.0) * 100, 1),
            "tasarruf_tl": round(onl_il / 1000.0 * fiyat, 2) if fiyat is not None else None,
            "uyarilar": uyarilar, "varsayim_notu": VARSAYIM_NOTU}

# ---- Yapay zekâ (Gemini / Groq) ----
# Anahtarlar kodda değil, .env dosyasında durur: GEMINI_API_KEY, GROQ_API_KEY
# İsteğe bağlı: AI_SIRA=gemini,groq  GEMINI_MODELLER=...  GROQ_MODEL=...
_LIM_LOCK = threading.Lock()
_LIM_IP = {}
_LIM_DAY = {"t": "", "n": 0}
def kota(ip):
    dk, sa, gun = int(_envf("IP_DAKIKA_LIMITI", 20)), int(_envf("IP_SAAT_LIMITI", 150)), int(_envf("GUNLUK_TAVAN", 800))
    now = time.time()
    with _LIM_LOCK:
        q = [t for t in _LIM_IP.get(ip, []) if now - t <= 3600]
        if sum(1 for t in q if now - t < 60) >= dk or len(q) >= sa:
            _LIM_IP[ip] = q
            raise ApiError(429, "Çok sık denediniz. Lütfen bir dakika bekleyip tekrar deneyin.")
        bugun = time.strftime("%Y-%m-%d", time.gmtime())
        if _LIM_DAY["t"] != bugun:
            _LIM_DAY["t"], _LIM_DAY["n"] = bugun, 0
        if _LIM_DAY["n"] >= gun:
            raise ApiError(503, "Bugünkü otomatik analiz kapasitesi doldu. Bilgileri elle girebilirsiniz.")
        q.append(now); _LIM_IP[ip] = q; _LIM_DAY["n"] += 1

def json_cikar(metin):
    metin = re.sub(r"<think>.*?</think>", "", metin, flags=re.S)
    m = re.search(r"\{.*\}", metin, re.S)
    if not m:
        raise ValueError("JSON bulunamadı")
    d = json.loads(m.group(0))
    if not isinstance(d, dict):
        raise ValueError("JSON nesnesi değil")
    return d

def _gemini(foto_b64, mime, prompt):
    modeller = [m.strip() for m in (os.getenv("GEMINI_MODELLER") or os.getenv("GEMINI_MODEL") or "gemini-3.8-flash,gemini-2.5-flash").split(",") if m.strip()]
    son = ValueError("GEMINI_MODELLER boş")
    for model in modeller:
        for deneme in (1, 2):
            try:
                r = http_json("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model, "POST",
                              {"contents": [{"parts": [{"inline_data": {"mime_type": mime, "data": foto_b64}}, {"text": prompt}]}],
                               "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}},
                              headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]}, timeout=60, retries=1)
                return "".join(p.get("text", "") for p in r["candidates"][0]["content"]["parts"])
            except HTTPError as e:
                son = e
                print("[AI] gemini/%s başarısız (deneme %d): HTTP %s" % (model, deneme, e.code))
                if e.code in (429, 500, 503) and deneme == 1:
                    time.sleep(2); continue
                break
            except Exception as e:
                son = e
                print("[AI] gemini/%s başarısız: %s: %s" % (model, type(e).__name__, str(e)[:200]))
                break
    raise son

def _groq(foto_b64, mime, prompt):
    r = http_json("https://api.groq.com/openai/v1/chat/completions", "POST",
                  {"model": os.getenv("GROQ_MODEL", "qwen/qwen3.6-27b"), "temperature": 0.2,
                   "messages": [{"role": "user", "content": [
                       {"type": "text", "text": prompt},
                       {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, foto_b64)}}]}],
                   "response_format": {"type": "json_object"}},
                  headers={"Authorization": "Bearer " + os.environ["GROQ_API_KEY"]}, timeout=60, retries=1)
    return r["choices"][0]["message"]["content"]

SAGLAYICILAR = {"gemini": ("GEMINI_API_KEY", _gemini), "groq": ("GROQ_API_KEY", _groq)}

def gorsel_json(foto_b64, mime, prompt):
    sira = [s.strip() for s in os.getenv("AI_SIRA", "gemini,groq").split(",") if s.strip()]
    aktif = [s for s in sira if s in SAGLAYICILAR and os.getenv(SAGLAYICILAR[s][0])]
    if not aktif:
        raise ApiError(503, "Yapay zekâ anahtarı tanımlı değil (.env dosyasına GEMINI_API_KEY veya GROQ_API_KEY ekleyin).")
    for s in aktif:
        try:
            return json_cikar(SAGLAYICILAR[s][1](foto_b64, mime, prompt))
        except Exception as e:
            print("[AI] %s başarısız: %s: %s" % (s, type(e).__name__, str(e)[:200]))
    raise ApiError(502, "Otomatik analiz şu an yapılamıyor. Lütfen biraz sonra tekrar deneyin veya bilgileri elle girin.")

def _foto(b):
    img = b.get("image_base64")
    if not isinstance(img, str) or not img:
        raise ApiError(422, "Fotoğraf gönderilmedi.")
    if "," in img[:80]:
        img = img.split(",", 1)[1]
    try:
        raw = base64.b64decode(img, validate=True)
    except Exception:
        raise ApiError(422, "Fotoğraf okunamadı.")
    if len(raw) > 5_000_000:
        raise ApiError(413, "Fotoğraf 5 MB'tan büyük")
    mime = b.get("mime") if b.get("mime") in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
    return img, mime

OCR_PROMPT = """Bu bir tarım ilacı (pestisit) kutusu/etiketi fotoğrafı. Etikette AÇIKÇA yazanları oku.
Tahmin etme; emin olmadığın alanı null bırak. Yalnızca şu JSON'u döndür, başka metin yazma:
{
  "ilac_adi": string|null,
  "etkili_madde": string|null,
  "doz_metni": string|null,
  "yuz_litre_doz_ml": number|null,
  "bekleme_gun": number|null,
  "notlar": string|null
}
Kurallar:
- doz_metni: etiketteki doz ifadesini olduğu gibi kısa alıntıla (ör. "100 litre suya 50 ml").
- yuz_litre_doz_ml: SADECE etiket "100 litre suya" ml veya cc cinsinden doz veriyorsa sayı yaz.
  Doz gram (g) cinsindeyse ya da dekar/hektar başınaysa null bırak ve notlar'a nedenini yaz.
  Birim dönüştürme yapma.
- bekleme_gun: hasattan önce bekleme süresi (gün). Etikette yoksa null.
- Fotoğraf okunaksızsa tüm alanları null yap, notlar'a nedenini yaz."""

def _say(v, alt, ust):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v if alt < v <= ust else None

def _kisa(v, n=120):
    return str(v)[:n] if v else None

def ocr_etiket(b):
    foto, mime = _foto(b)
    d = gorsel_json(foto, mime, OCR_PROMPT)
    doz = _say(d.get("yuz_litre_doz_ml"), 0, 1000)
    bekleme = _say(d.get("bekleme_gun"), 0, 120)
    notlar = str(d.get("notlar") or "")[:300]
    if d.get("yuz_litre_doz_ml") is not None and doz is None:
        notlar += " Okunan doz makul aralıkta değil, elle girin."
    if doz is None and not notlar:
        notlar = "100 L doz değeri okunamadı; elle girin."
    if bekleme is None:
        notlar += " Bekleme süresi okunamadı; etiketten kontrol edin."
    return {"ilac_adi": _kisa(d.get("ilac_adi")), "etkili_madde": _kisa(d.get("etkili_madde")),
            "doz_metni": _kisa(d.get("doz_metni"), 200), "yuz_litre_doz_ml": doz,
            "bekleme_gun": bekleme, "notlar": notlar.strip()}

TESHIS_URUNLER = {
    "seker_pancari": ("Şeker Pancarı", ["Cercospora yaprak lekesi", "Külleme", "Pas", "Yaprak biti zararı",
                                         "Su/sıcak stresi (solgunluk, kenar kuruması)"]),
    "kiraz": ("Kiraz", ["Kiraz yaprak lekesi", "Monilya (çiçek/sürgün yanıklığı)", "Külleme",
                        "Bakteriyel yara ve yaprak lekesi", "Yaprak biti zararı", "Su/sıcak stresi"]),
    "uzum_bagi": ("Üzüm Bağı", ["Mildiyö", "Külleme", "Boz küf", "Asma kabarcık akarı (yaprakta kabartı/kabarcık)",
                                "Su/sıcak stresi (yaprak kenarı yanığı)"]),
    "pancar": ("Pancar", ["Cercospora yaprak lekesi", "Külleme", "Alternaria yaprak lekesi",
                          "Fusarium ve Rhizoctonia kaynaklı kök çürüklüğü", "Su/sıcak stresi (solgunluk, kenar kuruması)"]),
    "findik": ("Fındık", ["Bakteriyel yanıklık (Xanthomonas)", "Dal kanseri", "Külleme (Erysiphe corylacearum)",
                          "Kurşuni küf / yanıklık (Botrytis cinerea)", "Mozaik hastalığı", "Kök çürüklüğü",
                          "Kahverengi kokarca zararı", "Su/sıcak stresi"]),
    "fistik": ("Fıstık", ["Salkım ve sürgün yanıklığı (Botryosphaeria dothidea)", "Karazenk (Septoria pistacina) yaprak lekesi",
                          "Fusarium solgunluğu ve kök çürüklüğü", "Verticillium solgunluğu",
                          "Phytophthora kök çürüklüğü", "Dal kuruması (Neoscytalidium dimidiatum)"]),
    "cay": ("Çay", ["Guignardia yaprak yanıklığı (Guignardia camelliae)", "Colletotrichum yaprak lekesi",
                    "Pestalotiopsis yaprak lekesi", "Siyah fumajin (Capnodium)", "Botrytis (gri küf)",
                    "Amerikan beyaz kelebeği zararı", "Su/sıcak stresi"]),
    "bucak_salebi": ("Bucak Salebi", ["Alternaria yaprak lekesi (aşırı yağış sonrası)",
                                      "Domuz ve köstebek zararı", "Su/sıcak stresi"]),
}
TESHIS_PROMPT = """Sen bir bitki sağlığı ÖN DEĞERLENDİRME asistanısın. Fotoğraftaki yaprağı incele.
Bağlam:
- Ürün: {urun}; konum: {ilce}, {il}
- İklim özeti: {iklim}
- Çiftçinin işaretlediği belirtiler: {belirtiler}
- Bu üründe yaygın sorunlar (yardımcı liste; dışında bir şey görürsen yazabilirsin ama güvenini düşük tut): {liste}

Kurallar:
- Yalnızca fotoğrafta GÖRDÜĞÜN belirtilere dayan. Emin değilsen "belirsiz" de.
- İlaç, etkili madde veya doz ÖNERME.
- Fotoğraf yaprak değilse, bulanıksa ya da belirti seçilemiyorsa fotograf_kalitesi "yetersiz" yaz ve tur "belirsiz" yap.
- tur: "biyotik" (mantar, bakteri, virüs, böcek/akar zararı) | "abiyotik" (su/sıcak/soğuk stresi, besin eksikliği, yanık) | "belirsiz".
- İklim ve belirti bilgisini yalnızca destekleyici ipucu say, görüntüyle çelişiyorsa görüntüye güven.

Yalnızca şu JSON'u döndür, başka metin yazma:
{{
  "tur": "biyotik|abiyotik|belirsiz",
  "alt_tur": "mantar|bakteri|virus|zararli|su_stresi|sicak_stresi|besin_eksikligi|diger|belirsiz",
  "biyotik_olasilik": 0-100 arası tam sayı,
  "adaylar": [{{"ad": "...", "guven": 0-100, "gozlenen_belirtiler": ["..."]}}],
  "aciklama": "en fazla 2 cümle, çiftçinin anlayacağı sade Türkçe",
  "fotograf_kalitesi": "iyi|yetersiz"
}}
adaylar en fazla 3 öğe, güvene göre sıralı."""
TESHIS_UYARI = "Bu sonuç ön değerlendirmedir, kesin teşhis değildir. İlaçlamadan önce bir ziraat mühendisine danışın."

def _tam(v, alt=0, ust=100, varsayilan=0):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return varsayilan
    return int(max(alt, min(ust, round(v))))

def teshis_yaprak(b):
    urun = b.get("urun")
    if urun not in TESHIS_URUNLER:
        raise ApiError(422, "Bilinmeyen ürün")
    foto, mime = _foto(b)
    urun_ad, liste = TESHIS_URUNLER[urun]
    iklim = b.get("iklim") if isinstance(b.get("iklim"), dict) else {}
    bel = b.get("belirtiler") if isinstance(b.get("belirtiler"), list) else []
    prompt = TESHIS_PROMPT.format(
        urun=urun_ad, ilce=str(b.get("ilce", ""))[:40], il=str(b.get("il", ""))[:40],
        iklim=json.dumps(iklim, ensure_ascii=False)[:600],
        belirtiler="; ".join(str(x)[:80] for x in bel[:8]) if bel else "yok", liste=", ".join(liste))
    d = gorsel_json(foto, mime, prompt)
    tur = d.get("tur") if d.get("tur") in ("biyotik", "abiyotik", "belirsiz") else "belirsiz"
    bo = _tam(d.get("biyotik_olasilik"), varsayilan=50)
    if (tur == "biyotik" and bo < 50) or (tur == "abiyotik" and bo > 50):
        tur = "belirsiz"
    kalite = "yetersiz" if d.get("fotograf_kalitesi") == "yetersiz" else "iyi"
    if kalite == "yetersiz":
        tur, bo = "belirsiz", 50
    adaylar = []
    for a in (d.get("adaylar") or [])[:3]:
        if not isinstance(a, dict) or not a.get("ad"):
            continue
        bs = a.get("gozlenen_belirtiler")
        adaylar.append({"ad": str(a["ad"])[:80], "guven": _tam(a.get("guven")),
                        "gozlenen_belirtiler": [str(x)[:80] for x in bs[:4]] if isinstance(bs, list) else []})
    adaylar.sort(key=lambda x: -x["guven"])
    en_yuksek = adaylar[0]["guven"] if adaylar else 0
    return {"tur": tur, "alt_tur": str(d.get("alt_tur") or "belirsiz")[:30], "biyotik_olasilik": bo,
            "adaylar": adaylar, "aciklama": str(d.get("aciklama") or "")[:400], "fotograf_kalitesi": kalite,
            "uzmana_danis": tur == "belirsiz" or kalite == "yetersiz" or en_yuksek < 60, "uyari": TESHIS_UYARI}

def v1_post(path, b, ip):
    try:
        if not isinstance(b, dict):
            raise ApiError(422, "Geçersiz istek gövdesi.")
        if path == "/api/v1/konum/iklim": return 200, konum_iklim(b)
        if path == "/api/v1/dozaj/hesapla": return 200, dozaj_hesapla(b)
        if path == "/api/v1/ocr/etiket":
            kota(ip); return 200, ocr_etiket(b)
        if path == "/api/v1/teshis/yaprak":
            kota(ip); return 200, teshis_yaprak(b)
        raise ApiError(404, "Bulunamadı")
    except ApiError as e:
        return e.code, {"detail": e.msg}
    except Exception as e:
        return 500, {"detail": "Sunucu hatası: " + str(e)[:150]}


# --- Arka plan fotoğrafı -------------------------------------------------
# Kendi fotoğrafınızı kullanmak için bu dosyanın yanına "tarla.jpg" adıyla koyun.
# Yoksa ilk çalıştırmada Wikimedia Commons'tan bir buğday tarlası fotoğrafı indirilir.
HERE = os.path.dirname(os.path.abspath(__file__))
MINE = os.path.join(HERE, "tarla.jpg")
CACHED = os.path.join(HERE, "tarla-arkaplan.jpg")
BG_URL = "https://commons.wikimedia.org/wiki/Special:FilePath/Wheat_fields_in_Ukraine-5966-98.jpg?width=2000"
BG_CREDIT = "Arka plan fotoğrafı: Raimond Spekking, Wikimedia Commons, CC BY-SA 4.0"
def bg_path():
    return MINE if os.path.exists(MINE) else CACHED if os.path.exists(CACHED) else None
def fetch_bg():
    if bg_path(): return
    try:
        d = urlopen(Request(BG_URL, headers={"User-Agent": "TarlaVizyon/1.0 (yerel uygulama)"}), timeout=45).read()
        if d[:2] == b"\xff\xd8" and len(d) > 30000:
            with open(CACHED, "wb") as f: f.write(d)
    except Exception:
        pass

PAGE = r"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin><link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,300;9..144,400;9..144,500;9..144,600&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<title>HemŞehrim · Tarım Danışma</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcode-generator/1.4.4/qrcode.min.js" defer></script>
<style>
:root{--fh:"Bitter",Georgia,"Times New Roman",serif;--fb:"Source Sans 3","Segoe UI",system-ui,Roboto,sans-serif;
--bg:#eef0ec;--surf:#fff;--ink:#1a2019;--mut:#58604f;--line:#cfd4c8;--line2:#e3e6dd;--head:#1d2a20;--brand:#2f5233;--brand2:#223d26;--gold:#b8861f;
--ok:#2d7a3f;--warn:#b26a00;--bad:#b3281e;--r:4px}
html{font-size:20px;background:var(--bg)}*{box-sizing:border-box}
body{margin:0;color:var(--ink);font-family:var(--fb);line-height:1.5;-webkit-font-smoothing:antialiased}
#bgfx{position:fixed;inset:0;z-index:-1;pointer-events:none;overflow:hidden;isolation:isolate}
#bgfx .photo{position:absolute;inset:-4%;background:var(--bgimg,linear-gradient(#e7e5d3,#d8d2ae)) center/cover;animation:kb 70s ease-in-out infinite alternate}
#bgfx .veil{position:absolute;inset:0;background:linear-gradient(180deg,rgba(238,240,236,.9) 0%,rgba(238,240,236,.7) 50%,rgba(238,240,236,.55) 100%)}
.wind{position:absolute;left:-900px;right:0;top:0;bottom:0;pointer-events:none;mix-blend-mode:soft-light;
 background:repeating-linear-gradient(105deg,rgba(255,246,205,0) 0,rgba(255,246,205,.55) 110px,rgba(255,246,205,0) 230px,rgba(70,45,0,0) 280px,rgba(70,45,0,.28) 360px,rgba(70,45,0,0) 435px);animation:gust 24s linear infinite}
.wind.w2{opacity:.7;background:repeating-linear-gradient(98deg,rgba(255,250,220,0) 0,rgba(255,250,220,.45) 170px,rgba(255,250,220,0) 340px,rgba(50,35,0,0) 420px,rgba(50,35,0,.22) 520px,rgba(50,35,0,0) 640px);animation-duration:37s;animation-direction:reverse}
@keyframes gust{from{transform:translateX(0)}to{transform:translateX(869.6px)}}
@keyframes kb{from{transform:scale(1) translate(0,0)}to{transform:scale(1.09) translate(-1.6%,-1%)}}
#bgfx .pol{position:absolute;bottom:-12px;width:4px;height:4px;border-radius:50%;background:rgba(255,238,170,.85);box-shadow:0 0 6px 2px rgba(255,230,140,.45);opacity:0;animation:pol linear infinite}
@keyframes pol{0%{transform:translate(0,0);opacity:0}10%{opacity:.85}85%{opacity:.6}100%{transform:translate(160px,-105vh);opacity:0}}
h1,h2,h3,p{margin:0}
h2,h3,.brand b,.deg,.st .v,.kpi input,.hloc{font-family:var(--fh)}
.wrap{max-width:1140px;margin:0 auto;padding:0 20px}
a{color:var(--brand2)}
svg.i{width:1.2em;height:1.2em;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;flex:none}
.btn,button{font-family:inherit;font-size:.95rem;cursor:pointer;border-radius:var(--r);min-height:48px;padding:10px 18px;border:1.5px solid transparent;font-weight:700;display:inline-flex;align-items:center;gap:8px;justify-content:center;text-decoration:none;line-height:1.2}
.pri{background:var(--brand);color:#fff}.pri:hover{background:var(--brand2)}
.ghost{background:#fff;color:var(--ink);border-color:#9aa393}.ghost:hover{background:#f3f5ef}
.dark{background:transparent;color:#fff;border-color:rgba(255,255,255,.35)}.dark:hover{background:rgba(255,255,255,.12)}
.danger{background:#fff;color:var(--bad);border-color:#d9aaa4;min-height:40px;padding:6px 14px;font-size:.85rem}.danger:hover{background:#fbeeec}
:focus-visible{outline:3px solid var(--gold);outline-offset:2px}
input,select{font:inherit;color:var(--ink);background:#fff;border:1.5px solid #9aa393;border-radius:var(--r);padding:10px 14px;min-height:50px;width:100%}
input:focus,select:focus{border-color:var(--brand);outline:3px solid #2f523333}

/* Üst bölüm */
.top{background:var(--head);color:#fff}
.top .wrap{display:flex;align-items:center;gap:12px 18px;padding-top:12px;padding-bottom:12px;flex-wrap:wrap}
.brand{display:flex;gap:14px;align-items:center;color:#fff;text-decoration:none;margin-right:auto}
.brand b{display:block;font-size:1.45rem;font-weight:700;line-height:1.05}
.brand small{display:block;color:#b8c4ad;font-size:.78rem;margin-top:3px}
.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.selw{position:relative;display:flex;align-items:center}
.selw svg{position:absolute;left:12px;pointer-events:none;color:var(--gold)}
.selw select{background:transparent;color:#fff;border-color:rgba(255,255,255,.35);padding-left:40px;font-weight:700;min-height:48px;min-width:170px}
.selw select option{color:var(--ink)}
.nav{background:#fff;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:20}
.nav .wrap{display:flex;overflow-x:auto;scrollbar-width:none}.nav .wrap::-webkit-scrollbar{display:none}
.nav a{display:flex;align-items:center;gap:8px;padding:15px 18px 12px;white-space:nowrap;text-decoration:none;color:var(--mut);font-weight:600;border-bottom:3px solid transparent;font-size:.95rem}
.nav a:hover{color:var(--ink)}.nav a.on{color:var(--ink);border-color:var(--gold);font-weight:700}
.top,.nav,main{position:relative}

.view{display:none;padding:24px 0 20px}.view.on{display:block}
.vh{display:flex;align-items:center;gap:14px;margin-bottom:20px;padding:0 0 14px;border-bottom:2px solid var(--ink);flex-wrap:wrap}
.vh>svg{width:34px;height:34px;color:var(--brand)}
.vh h2{font-size:1.55rem;font-weight:700;line-height:1.15}.vh p{color:var(--mut);font-size:.9rem}.vh .sp{margin-left:auto}
.sec{font-size:1.15rem;font-weight:700;margin:28px 0 10px}
.sub{color:var(--mut);font-size:.82rem}
.card,.panel{background:var(--surf);border:1px solid var(--line);border-radius:var(--r)}
.card{padding:18px}.card+.card,.card+.chk,.chk+.card{margin-top:14px}
.panel>h3{padding:14px 18px;border-bottom:1px solid var(--line);font-size:1.05rem;font-weight:700}

/* Ana sayfa düzeni */
.home{display:grid;grid-template-columns:minmax(0,1.75fr) minmax(310px,1fr);gap:20px;align-items:start}
.hero{position:relative;overflow:hidden;isolation:isolate;border-radius:var(--r);color:#fff;border:1px solid rgba(0,0,0,.25);--o1:rgba(10,20,30,.3);--o2:rgba(10,20,15,.74);
 background:linear-gradient(180deg,var(--o1),var(--o2)),var(--bgimg,linear-gradient(160deg,#4b5a3a,#2a3320)) center 68%/cover;text-shadow:0 1px 3px rgba(0,0,0,.45)}
.hero.cloudy{--o1:rgba(40,50,58,.5);--o2:rgba(20,28,32,.8)}
.hero.rain{--o1:rgba(30,40,50,.62);--o2:rgba(15,22,30,.86)}
.hero.snow{--o1:rgba(70,85,100,.5);--o2:rgba(30,40,50,.8)}
.hero.night{--o1:rgba(5,10,28,.72);--o2:rgba(3,6,16,.9)}
.fx{position:absolute;inset:0;pointer-events:none}
.drops{display:none;position:absolute;inset:0;background-image:linear-gradient(100deg,transparent 46%,rgba(255,255,255,.4) 46% 54%,transparent 54%),linear-gradient(100deg,transparent 46%,rgba(255,255,255,.26) 46% 54%,transparent 54%);background-size:26px 80px,41px 130px;animation:fall .8s linear infinite}
.hero.rain .drops{display:block}
.flakes{display:none;position:absolute;inset:0;background-image:radial-gradient(circle,rgba(255,255,255,.9) 0 2px,transparent 3px),radial-gradient(circle,rgba(255,255,255,.65) 0 1.5px,transparent 2.5px);background-size:43px 43px,71px 71px;animation:snowf 5s linear infinite}
.hero.snow .flakes{display:block}
@keyframes fall{to{background-position:-10px 80px,-16px 130px}}
@keyframes snowf{to{background-position:0 43px,0 71px}}
.hero-in{position:relative;z-index:1;padding:22px 24px 0}
.hloc{display:flex;align-items:center;gap:8px;font-weight:700;font-size:1.15rem}
.hdate{font-size:.88rem;opacity:.92;margin-top:2px}
.hmain{display:flex;align-items:flex-end;gap:24px;flex-wrap:wrap;margin:26px 0 22px}
.deg{font-size:clamp(4.4rem,12vw,6.6rem);font-weight:700;line-height:.9;letter-spacing:-2px}
.cond b{display:flex;align-items:center;gap:10px;font-family:var(--fh);font-size:1.55rem;font-weight:700;line-height:1.15}
.cond b svg{width:1.4em;height:1.4em}.cond>span{display:block;font-size:.95rem;margin-top:5px}
.hstats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));border-top:1px solid rgba(255,255,255,.35)}
.hs{display:flex;align-items:center;gap:10px;padding:12px 14px 12px 0}
.hs+.hs{padding-left:14px;border-left:1px solid rgba(255,255,255,.25)}
.hs svg{width:1.5em;height:1.5em}.hs small{display:block;font-size:.74rem;opacity:.9;line-height:1.2}.hs b{font-size:1.05rem;line-height:1.2}
.week{position:relative;z-index:1;display:grid;grid-template-columns:repeat(7,1fr);background:rgba(0,0,0,.34);border-top:1px solid rgba(255,255,255,.3)}
.wd{display:flex;flex-direction:column;align-items:center;gap:3px;padding:12px 4px;text-align:center}
.wd+.wd{border-left:1px solid rgba(255,255,255,.2)}
.wd .dn{font-size:.8rem;font-weight:700}.wd b{font-size:1.1rem}.wd small{font-size:.82rem;opacity:.85}.wd .mm{font-size:.7rem;min-height:1em;opacity:.9}

/* Kontroller */
.vrow{display:flex;gap:14px;padding:16px 18px;border-bottom:1px solid var(--line2);border-left:5px solid var(--c);--c:var(--ok)}
.vrow:last-child{border-bottom:0}.vrow.warn{--c:var(--warn)}.vrow.bad{--c:var(--bad)}
.vrow>svg{width:1.6em;height:1.6em;color:var(--mut);margin-top:2px}
.vt{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:2px}.vt b{font-family:var(--fh);font-size:1.05rem}.vt em{font-style:normal;font-weight:700;font-size:.85rem;color:var(--c)}
.vrow p{font-size:.95rem}
.chk{background:#fff;border:1px solid var(--line);border-left:5px solid var(--c);border-radius:var(--r);padding:14px 18px 16px;--c:var(--ok)}
.chk.warn{--c:var(--warn)}.chk.bad{--c:var(--bad)}
.chk-h{display:flex;align-items:baseline;gap:12px;margin-bottom:4px}.chk-h b{font-family:var(--fh);font-size:1.1rem}.chk-h em{font-style:normal;font-weight:700;font-size:.88rem;color:var(--c)}
.chk p{font-size:.95rem}
.menu{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}
.mi{display:flex;align-items:center;gap:14px;background:#fff;border:1px solid var(--line);border-radius:var(--r);padding:14px 16px;text-decoration:none;color:var(--ink)}
.mi:hover{border-color:var(--ink);background:#fafbf7}
.mi .mb{width:44px;height:44px;border:1px solid var(--line);border-radius:var(--r);display:grid;place-items:center;color:var(--brand);flex:none}.mi .mb svg{width:24px;height:24px}
.mi b{display:block;font-family:var(--fh);font-size:1.02rem;line-height:1.2}.mi small{display:block;color:var(--mut);font-size:.82rem;line-height:1.35;margin-top:2px}
.mi>svg{margin-left:auto;color:var(--mut)}

/* Veri kutuları */
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}
.st{background:#fff;border:1px solid var(--line);border-radius:var(--r);padding:16px}
.st .k{display:flex;align-items:center;gap:8px;color:var(--mut);font-size:.85rem;font-weight:600}
.st .v{display:block;font-size:1.8rem;font-weight:700;margin-top:4px;line-height:1.15}
.legend{display:flex;gap:18px;font-size:.82rem;color:var(--mut);margin-top:6px;flex-wrap:wrap}.legend s{display:inline-block;width:18px;height:4px;vertical-align:middle;margin-right:6px}
.tl{display:flex;gap:2px;margin-top:4px}.tl i{flex:1;height:42px}.tl i.ok{background:var(--ok)}.tl i.bad{background:#dcc9c5}
.tk{display:flex;justify-content:space-between;color:var(--mut);font-size:.74rem;margin-top:6px}
.leg{display:flex;gap:18px;font-size:.82rem;color:var(--mut);margin-top:12px}.leg s{display:inline-block;width:14px;height:14px;vertical-align:-2px;margin-right:6px}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{background:#fff;color:var(--ink);border:1.5px solid #9aa393;min-height:46px;padding:8px 18px}
.chip:hover{border-color:var(--ink)}.chip.on{background:var(--brand);border-color:var(--brand);color:#fff}
.bl{display:flex;justify-content:space-between;font-size:.92rem;margin-top:14px}.bl b{font-weight:700}
.bar{height:14px;background:#e3e6dd;margin-top:6px}.bar i{display:block;height:100%;background:var(--brand)}.bar.r i{background:#4a7f9c}
.ph{display:flex;height:18px;margin-top:18px;position:relative}.ph i{flex:1}
.ph .a{background:#c9a13c}.ph .n{background:#6a9a56}.ph .b{background:#5f87a8}.ph u{position:absolute;top:-7px;width:6px;height:32px;background:var(--ink);border:2px solid #fff;transform:translateX(-50%)}
.pl{display:flex;justify-content:space-between;font-size:.74rem;color:var(--mut);margin-top:8px}

/* Formlar */
.fld{display:block}.fld>span{display:block;font-weight:700;font-size:.92rem;margin-bottom:6px}.fld>span i{font-style:normal;font-weight:400;color:var(--mut)}.fld small{display:block;color:var(--mut);font-size:.8rem;margin-top:5px}
.grid3{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px;margin-bottom:18px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px;margin-bottom:18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:var(--r);padding:16px}
.kpi label{font-weight:700;font-size:.92rem;display:block}
.kpi input{font-size:1.55rem;font-weight:700;border:0;border-bottom:2px solid var(--gold);border-radius:0;background:transparent;padding:6px 0;min-height:0;margin:8px 0 6px}
.kpi input:focus{outline:none;border-color:var(--brand)}
.bar-act{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin:28px 0 12px}.bar-act .sec{margin:0}
.addbox{background:#fff;border:1px solid var(--line);border-radius:var(--r);margin-bottom:14px}
.addbox summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:10px;padding:16px 18px;font-weight:700;color:var(--brand2)}
.addbox summary::-webkit-details-marker{display:none}.addbox[open] summary{border-bottom:1px solid var(--line)}.addbox .in{padding:18px}
.recs{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:12px}
.rec{background:#fff;border:1px solid var(--line);border-radius:var(--r);padding:16px;display:flex;flex-direction:column;gap:10px}
.rec-h{display:flex;align-items:flex-start;gap:10px}.rec-h b{font-family:var(--fh);font-size:1.05rem;line-height:1.2}.rec-h small{display:block;color:var(--mut);font-size:.84rem}
.pill{margin-left:auto;font-weight:700;font-size:.8rem;padding:2px 9px;border:1.5px solid var(--c,#9aa393);color:var(--c,var(--mut));border-radius:3px;white-space:nowrap}
.pill.ok{--c:var(--ok)}.pill.warn{--c:var(--warn)}.pill.bad{--c:var(--bad)}
.rec dl{margin:0;display:grid;gap:8px}.rec dt{color:var(--mut);font-size:.76rem;font-weight:600}.rec dd{margin:0;font-size:.92rem}
.rec .danger{align-self:flex-end;margin-top:auto}
.empty{padding:34px 18px;text-align:center;color:var(--mut);background:#fff;border:1.5px dashed #9aa393;border-radius:var(--r)}
.src{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px}
.src a{display:flex;align-items:center;gap:12px;background:#fff;border:1px solid var(--line);border-radius:var(--r);padding:14px 16px;text-decoration:none;color:var(--ink)}
.src a:hover{border-color:var(--ink)}.src b{display:block;font-family:var(--fh);font-size:1rem;line-height:1.25}.src small{display:block;color:var(--mut);font-size:.82rem;margin-top:2px}.src svg{margin-left:auto;color:var(--mut)}
footer{color:var(--mut);font-size:.8rem;padding:18px 0 40px;border-top:1px solid var(--line);margin-top:30px}
footer span{display:block;margin-top:4px}

#tour{display:none;position:fixed;left:12px;right:12px;bottom:16px;z-index:40;max-width:560px;margin:0 auto;background:var(--head);color:#fff;border-radius:var(--r);padding:18px 20px;box-shadow:0 14px 40px rgba(0,0,0,.4);border-top:4px solid var(--gold)}
#tour.on{display:block}#tour small{color:#b8c4ad;font-weight:600}#tour h3{margin:4px 0;font-size:1.2rem}#tour p{margin:4px 0 14px;font-size:.92rem;color:#e8eee0}#tour .tb{display:flex;gap:10px;justify-content:flex-end}
#tour button{min-height:44px}#tour .next{background:var(--gold);color:#1a1405;border-color:var(--gold)}
#toast{position:fixed;left:50%;bottom:24px;transform:translate(-50%,20px);background:var(--ink);color:#fff;padding:12px 20px;border-radius:var(--r);font-weight:600;font-size:.9rem;opacity:0;pointer-events:none;transition:.25s;z-index:50}
#toast.on{opacity:1;transform:translate(-50%,0)}

/* Akıllı karar sihirbazı */
button:disabled{opacity:.5;cursor:not-allowed}
.kzs{display:flex;gap:6px;list-style:none;padding:0;margin:0 0 16px}
.kzs li{flex:1;text-align:center;padding:10px 4px;font-weight:700;font-size:.85rem;background:#e3e6dd;color:var(--mut);border-radius:var(--r)}
.kzs li.on{background:var(--brand);color:#fff}.kzs li.done{background:#cfe0c8;color:var(--brand2)}
.up{display:flex;min-height:130px;align-items:center;justify-content:center;text-align:center;border:2px dashed #7fa56f;background:#f1f7ec;border-radius:var(--r);padding:12px;font-weight:700;color:var(--brand2);cursor:pointer;margin-bottom:12px;gap:10px}
.up svg.i{width:2em;height:2em;color:var(--brand);flex:none}
.up img{max-width:100%;max-height:230px;border-radius:var(--r);object-fit:contain}
.kzchk{display:flex;align-items:center;gap:12px;background:#f1f7ec;border-radius:var(--r);padding:10px 14px;margin-bottom:8px;font-size:.95rem;cursor:pointer}
.kzchk input{width:24px;height:24px;min-height:0;flex:none;accent-color:var(--brand)}
.kzchk.warnbox{align-items:flex-start;border:2px solid #d9aaa4;background:#fbeeec;margin-top:6px}
.kzchk.warnbox.okbox{border-color:var(--ok);background:#eaf5ec}
.pg{display:grid;grid-template-columns:repeat(10,1fr);gap:3px}
.pg button{min-height:0;padding:0;aspect-ratio:1;font-size:.55rem;border:1px solid #9fb894;background:#cfe3c6;color:#2d5a2d;border-radius:2px;font-weight:600;display:block;width:100%}
.pg button.on{background:#d9432f;border-color:#8a1f12;color:#fff}
.kzbar{height:14px;background:#e3e6dd;margin:6px 0 12px}.kzbar i{display:block;height:100%}
.kzrows>div{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-bottom:1px solid var(--line2)}
.kzrows dt{color:var(--mut)}.kzrows dd{margin:0;font-weight:700;text-align:right}
.qr{display:flex;justify-content:center;background:#fff;padding:8px}.qr svg{width:180px;height:180px}
@media print{#bgfx,.top,.nav,footer,.vh,.kzs,.kzbtns,#kzback,#tour,#toast{display:none!important}.view{display:none!important}.view.on{display:block!important}.card{break-inside:avoid}}
@media (max-width:920px){.home{grid-template-columns:1fr}}
@media (max-width:700px){
  html{font-size:18.5px}.wrap{padding:0 14px}
  .tools{width:100%}.tools .selw{flex:1}.selw select{width:100%;min-width:0}.lbl{display:none}
  .hero-in{padding:18px 16px 0}.hmain{margin:18px 0 16px}
  .week{display:flex;overflow-x:auto;scrollbar-width:none}.wd{flex:0 0 78px}
  .menu{grid-template-columns:1fr}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}

/* ===== Yeni görünüm: krem sayfa, koyu yeşil kart, sarı vurgu ===== */
:root{--fh:"Fraunces","Times New Roman",Georgia,serif;--fb:"Inter",system-ui,"Segoe UI",Roboto,sans-serif;
--bg:#ecece5;--surf:#fafaf6;--ink:#161c15;--mut:#686e62;--line:#d8d8ce;--line2:#e5e5dc;--head:#0f3a14;--brand:#14401a;--brand2:#0d2e12;--gold:#f6e58f;--yel:#fdf0a0;--sage:#8a9a68;
--ok:#2d6a3a;--warn:#a8741a;--bad:#a8432b;--r:16px}
html{background:var(--bg)}
body{background:var(--bg);font-family:var(--fb);font-size:.82rem;letter-spacing:-.003em}
#bgfx{display:none}
h1,h2,h3,.brand,.deg,.st .v,.kpi input,.hloc,.mi b,.vt b,.chk-h b,.rec-h b,.src b,.cond b{font-family:var(--fh);font-weight:450;letter-spacing:-.015em;font-optical-sizing:auto}
:focus-visible{outline:3px solid var(--brand);outline-offset:2px}

/* Düzen: sol menü + içerik */
.shell{display:grid;grid-template-columns:268px minmax(0,1fr);max-width:1440px;margin:16px auto;background:#f3f3ee;border:1px solid var(--line);border-radius:28px;min-height:calc(100vh - 32px)}
.side{position:sticky;top:16px;align-self:start;height:calc(100vh - 32px);display:flex;flex-direction:column;padding:30px 20px 22px 24px;border-right:1px solid var(--line);overflow-y:auto;scrollbar-width:none}
.side::-webkit-scrollbar{display:none}
.brand{display:block;margin:0 0 34px;color:var(--ink);font-size:2.3rem;font-weight:500;line-height:1;text-decoration:none}
.brand i{font-style:normal;color:#2f6b34}
.nav{position:static;background:none;border:0}
.nav .wrap{display:flex;flex-direction:column;gap:4px;overflow:visible;padding:0;max-width:none;margin:0}
.nav a{position:relative;padding:11px 14px;border:1px solid transparent;border-radius:14px;color:#4b5146;font-weight:500;font-size:.9rem;border-bottom-width:1px}
.nav a svg{width:1.15em;height:1.15em}
.nav a:hover{background:rgba(255,255,255,.6);color:var(--ink)}
.nav a.on{background:#fbfbf8;border-color:var(--line);color:var(--ink);font-weight:600;box-shadow:0 1px 0 rgba(0,0,0,.03)}
.nav a.on::before{content:"";position:absolute;left:-24px;top:50%;width:3px;height:22px;margin-top:-11px;background:var(--brand);border-radius:0 3px 3px 0}
.sidefoot{margin-top:auto;padding-top:24px;color:var(--mut);font-size:.72rem;letter-spacing:.02em}
.col{min-width:0}
.col .wrap{max-width:1080px;margin:0 auto;padding:0 clamp(20px,4vw,52px)}
.mbar,.scrim{display:none}
.toolbar{display:flex;justify-content:flex-end;align-items:center;gap:8px;flex-wrap:wrap;padding:22px clamp(20px,4vw,52px) 0}
.toolbar button,.toolbar select{min-height:42px;padding:8px 16px;border-radius:999px;background:#fff;color:var(--ink);border:1px solid var(--line);font-weight:600;font-size:.8rem}
.toolbar button:hover,.toolbar select:hover{border-color:var(--ink);background:#fff}
.toolbar .selw select{padding-left:38px;min-width:160px;background:#fff;color:var(--ink)}
.toolbar .selw svg{color:var(--brand);left:13px}

/* Butonlar ve alanlar */
.btn,button{border-radius:999px;font-weight:600;min-height:46px;letter-spacing:0}
.pri{background:var(--brand);color:var(--yel)}.pri:hover{background:var(--brand2)}
.ghost{background:#fff;color:var(--ink);border-color:var(--line)}.ghost:hover{background:#fff;border-color:var(--ink)}
.danger{background:transparent;color:var(--bad);border-color:#dcb8ae}.danger:hover{background:#f6e6e1}
input,select{background:#fff;border:1px solid var(--line);border-radius:14px;min-height:48px}
input:focus,select:focus{border-color:var(--brand);outline:3px solid #14401a26}
.chip{background:#fff;border:1px solid var(--line);color:var(--ink);font-weight:500}
.chip:hover{border-color:var(--ink)}.chip.on{background:var(--brand);border-color:var(--brand);color:var(--yel)}

/* Başlıklar */
.view{padding:22px 0 20px}
.vh{align-items:flex-end;border-bottom:1px solid var(--ink);padding-bottom:18px;margin-bottom:26px}
.vh>svg{width:40px;height:40px;padding:9px;background:var(--yel);border-radius:50%;color:var(--brand);stroke-width:1.8}
.vh h2{font-size:clamp(1.9rem,4.6vw,2.7rem);line-height:1.05}
.vh p{font-size:.85rem;margin-top:4px}
.sec{font-family:var(--fh);font-weight:450;font-size:1.7rem;letter-spacing:-.015em;margin:36px 0 14px}
.sub{font-size:.76rem}
.greet{padding:26px 0 24px;border-bottom:1px solid var(--ink);margin-bottom:28px}
.greet small{display:block;font-size:.66rem;font-weight:500;letter-spacing:.16em;color:var(--mut)}
.greet h1{font-size:clamp(2.5rem,7vw,4rem);font-weight:400;line-height:1.02;margin-top:12px}

/* Kartlar */
.card,.panel,.st,.kpi,.rec,.src a,.addbox,.chk{background:var(--surf);border:1px solid var(--line);border-radius:20px}
.panel{overflow:hidden}
.panel>h3{font-family:var(--fh);font-weight:450;font-size:1.35rem;padding:18px 20px;border-bottom:1px solid var(--line2)}
.st{padding:18px 18px 16px}
.st .k{font-size:.72rem;font-weight:500;letter-spacing:.08em;text-transform:uppercase}
.st .v{font-size:2.3rem;font-weight:400}
.kpi label{font-size:.72rem;font-weight:500;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
.kpi input{font-size:2.1rem;font-weight:400;border-bottom:1px solid var(--ink)}
.vrow{border-left-width:4px}
.chk{border-left-width:4px}
.bar,.kzbar{height:6px;border-radius:6px;overflow:hidden;background:#e1e1d6}.bar i,.kzbar i{border-radius:6px}
.tl i:first-child{border-radius:8px 0 0 8px}.tl i:last-child{border-radius:0 8px 8px 0}
.pill{border-radius:999px;padding:3px 11px}
.kzs li{border-radius:999px;background:#e4e4da}.kzs li.on{background:var(--brand);color:var(--yel)}.kzs li.done{background:#d6e3c4}
.up{border-radius:20px;background:#f4f6ea;border-color:#9fb07a}
.kzchk{border-radius:14px;background:#f1f3e6}
.empty{border-radius:20px;border-color:var(--line);background:transparent}
.ph,.ph i:first-child{border-radius:8px 0 0 8px}.ph i:last-of-type{border-radius:0 8px 8px 0}

/* Bölüm listesi: satır satır */
.menu{display:block;border-top:1px solid var(--line)}
.mi{background:none;border:0;border-bottom:1px solid var(--line);border-radius:0;padding:18px 4px;gap:18px}
.mi:hover{background:rgba(255,255,255,.55);border-color:var(--line)}
.mi .mb{width:46px;height:46px;border-radius:50%;background:var(--yel);border:0;color:var(--brand)}
.mi b{font-size:1.3rem}
.mi small{font-size:.76rem}
.mi>svg{transition:transform .2s}.mi:hover>svg{transform:translateX(4px);color:var(--ink)}

/* Hava kartı: koyu yeşil, sarı yazı */
.home{gap:24px}
.hero{border-radius:30px;border:0;color:var(--yel);text-shadow:none;
 background:radial-gradient(120% 100% at 85% 0%,#3f6e26 0,#1d4c18 46%,#0c3210 100%)!important}
.hero::after{content:"tarla";position:absolute;right:-12px;bottom:46px;font-family:var(--fh);font-weight:600;font-size:8.5rem;line-height:.8;letter-spacing:-.04em;color:rgba(253,240,160,.07);pointer-events:none;z-index:0}
.hero.night{background:radial-gradient(120% 100% at 85% 0%,#22402e 0,#0f2418 60%,#07140c 100%)!important}
.hero.rain,.hero.cloudy,.hero.snow{background:radial-gradient(120% 100% at 85% 0%,#4a6648 0,#26402a 50%,#112416 100%)!important}
.fx{display:none}
.hero-in{padding:30px 30px 0}
.hloc{font-family:var(--fb);font-size:.72rem;font-weight:600;letter-spacing:.16em;text-transform:uppercase}
.hdate{font-size:.78rem;opacity:.75}
.deg{font-weight:400;letter-spacing:-.04em;font-size:clamp(5rem,13vw,7.4rem);color:var(--yel)}
.cond b{font-size:1.5rem;font-weight:400}
.cond>span{opacity:.8}
.hstats{border-top:1px solid rgba(253,240,160,.28)}
.hs+.hs{border-left-color:rgba(253,240,160,.22)}
.hs small{opacity:.7;letter-spacing:.06em;text-transform:uppercase;font-size:.62rem}
.hs b{font-family:var(--fh);font-weight:450;font-size:1.25rem}
.week{background:rgba(0,0,0,.18);border-top:1px solid rgba(253,240,160,.2);position:relative;z-index:1}
.wd+.wd{border-left-color:rgba(253,240,160,.14)}
.wd .dn{font-weight:500;font-size:.72rem;letter-spacing:.06em;text-transform:uppercase;opacity:.8}
.wd b{font-family:var(--fh);font-weight:450;font-size:1.3rem}

/* Bilgi kutusu */
#tour{border-radius:22px;border-top:0}
#tour .next{background:var(--yel);color:#14301a;border-color:var(--yel)}
#toast{border-radius:999px}
footer{border-top-color:var(--line);font-size:.72rem}

/* Telefon: sandviç menü */
@media (max-width:900px){
  .shell{display:block;margin:0;border:0;border-radius:0;background:var(--bg);min-height:0}
  .col .wrap{padding:0 18px}
  .toolbar{justify-content:flex-start;flex-wrap:nowrap;overflow-x:auto;padding:14px 18px 0;scrollbar-width:none}
  .toolbar::-webkit-scrollbar{display:none}.toolbar>*{flex:none}
  .mbar{display:flex;position:sticky;top:10px;z-index:30;margin:10px 12px 0;padding:7px 7px 7px 22px;background:#fff;border-radius:999px;align-items:center;justify-content:space-between;box-shadow:0 8px 28px rgba(15,58,20,.14)}
  .mbar .brand{margin:0;font-size:1.7rem}
  .burger{width:46px;height:46px;min-height:0;padding:0;border-radius:50%;background:var(--yel);border:0;display:grid;place-content:center;gap:5px}
  .burger span{display:block;width:20px;height:2px;background:var(--brand);border-radius:2px;transition:transform .25s,opacity .2s}
  body.menu-open .burger span:nth-child(1){transform:translateY(7px) rotate(45deg)}
  body.menu-open .burger span:nth-child(2){opacity:0}
  body.menu-open .burger span:nth-child(3){transform:translateY(-7px) rotate(-45deg)}
  .side{position:fixed;left:0;top:0;bottom:0;height:100%;width:min(84vw,320px);z-index:60;background:#f4f4ef;border-right:1px solid var(--line);border-radius:0 28px 28px 0;padding:28px 20px 22px 22px;transform:translateX(-106%);transition:transform .32s cubic-bezier(.2,.8,.2,1);box-shadow:none}
  body.menu-open .side{transform:none;box-shadow:0 0 60px rgba(0,0,0,.28)}
  .nav a.on::before{left:-22px}
  .scrim{display:block;position:fixed;inset:0;z-index:55;background:rgba(10,32,14,.5);opacity:0;pointer-events:none;transition:opacity .3s}
  body.menu-open .scrim{opacity:1;pointer-events:auto}
  body.menu-open{overflow:hidden}
  .hero{border-radius:26px}.hero-in{padding:24px 20px 0}.hero::after{font-size:6rem;bottom:84px}
  .greet h1{font-size:2.6rem}
}
@media print{.side,.mbar,.toolbar,.scrim{display:none!important}.shell{display:block;border:0;margin:0}}
.chk+.chk{margin-top:10px}
.tkg{width:100%;border-collapse:separate;border-spacing:3px;font-size:.72rem;min-width:640px}
.tkg th{font-weight:600;color:var(--mut);text-align:center;padding:4px 0}
.tkg th:first-child,.tkg td:first-child{text-align:left;white-space:nowrap;padding-right:10px;font-weight:600;font-size:.8rem}
.tkg td.c{height:30px;border-radius:6px;background:#ecece3;text-align:center;font-weight:700;color:#fff}
.tkg td.s1{background:#2d6a3a}.tkg td.s2{background:#c99a2e}.tkg td.h{background:#3f6f94}.tkg td.now{outline:2px solid var(--ink);outline-offset:1px}
.steps{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;counter-reset:st}
.steps li{counter-increment:st;background:var(--surf);border:1px solid var(--line);border-radius:20px;padding:16px 16px 16px 58px;position:relative;font-size:.85rem}
.steps li::before{content:counter(st);position:absolute;left:14px;top:14px;width:32px;height:32px;border-radius:50%;background:var(--yel);color:var(--brand);display:grid;place-items:center;font-family:var(--fh);font-size:1.1rem}
.steps li b{display:block;font-family:var(--fh);font-weight:450;font-size:1.05rem;margin-bottom:2px}
.printonly{display:none}
@media print{.noprint{display:none!important}.printonly{display:block!important;margin-bottom:14px}}
.chk{border-left-color:var(--c)}
@media (min-width:901px){.shell{grid-template-columns:300px minmax(0,1fr)}}
.nav a{white-space:normal;line-height:1.3}
#hstats{display:flex;flex-wrap:wrap;gap:1px;}
#hstats .hs{flex:1 1 8.5rem;min-width:0;box-sizing:border-box;border:0;padding:12px 8px;gap:8px}
#hstats .hs:nth-child(2){flex-basis:11.5rem}
#hstats .hs span{min-width:0;overflow-wrap:anywhere}
#hstats .hs b{display:block;font-size:1.12rem;line-height:1.25}
#hstats .hs svg{flex:none;width:1.1rem;height:1.1rem}</style></head><body data-v="home">
<div id="bgfx" aria-hidden="true"><div class="photo"></div><div class="wind"></div><div class="wind w2"></div><div class="veil"></div></div>

<svg width="0" height="0" style="position:absolute"><defs>
<symbol id="logo" viewBox="0 0 48 48"><rect width="48" height="48" rx="6" fill="#3f6b3a"/><circle cx="35" cy="13" r="4.500" fill="#e3b445"/><path d="M7 38h34" stroke="#cfe0b8" stroke-width="2"/><path d="M22 38V17" stroke="#fff" stroke-width="2.200" stroke-linecap="round"/><g fill="#fff"><path d="M22 9c-3 2-3 6 0 8 3-2 3-6 0-8z"/><path d="M22 17c-4 1-6 5-4 8 4-1 6-5 4-8z"/><path d="M22 17c4 1 6 5 4 8-4-1-6-5-4-8z"/><path d="M22 25c-4 0-6 3-5 6h5z"/><path d="M22 25c4 0 6 3 5 6h-5z"/></g></symbol>
<symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/></symbol>
<symbol id="i-cloud" viewBox="0 0 24 24"><path d="M7 18h10a4 4 0 0 0 .5-8A6 6 0 0 0 6 11a3.500 3.500 0 0 0 1 7z"/></symbol>
<symbol id="i-rain" viewBox="0 0 24 24"><path d="M7 15h10a4 4 0 0 0 .5-8A6 6 0 0 0 6 8a3.500 3.500 0 0 0 1 7zM8 19l-1 2M12 19l-1 2M16 19l-1 2"/></symbol>
<symbol id="i-snow" viewBox="0 0 24 24"><path d="M12 3v18M4.500 7.500l15 9M19.500 7.500l-15 9M9.500 4.500L12 7l2.500-2.500M9.500 19.500L12 17l2.500 2.500"/></symbol>
<symbol id="i-ilac" viewBox="0 0 24 24"><path d="M5 10h9v10H5zM14 13h3l2-3M9 10V6h3"/></symbol>
<symbol id="i-drop" viewBox="0 0 24 24"><path d="M12 3s6 6.500 6 11a6 6 0 0 1-12 0c0-4.500 6-11 6-11z"/></symbol>
<symbol id="i-soil" viewBox="0 0 24 24"><path d="M3 8l9-4 9 4-9 4-9-4zM3 13l9 4 9-4M3 17l9 4 9-4"/></symbol>
<symbol id="i-cal" viewBox="0 0 24 24"><rect x="4" y="5" width="16" height="15" rx="1"/><path d="M4 10h16M9 3v4M15 3v4"/></symbol>
<symbol id="i-list" viewBox="0 0 24 24"><path d="M8 6h12M8 12h12M8 18h12M4 6h.01M4 12h.01M4 18h.01"/></symbol>
<symbol id="i-book" viewBox="0 0 24 24"><path d="M4 5a2 2 0 0 1 2-2h13v16H6a2 2 0 0 0-2 2zM4 19V5"/></symbol>
<symbol id="i-help" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9.500 9.500a2.500 2.500 0 1 1 3.500 2.300c-.7.400-1 1-1 1.700M12 17h.01"/></symbol>
<symbol id="i-spk" viewBox="0 0 24 24"><path d="M4 9v6h4l5 4V5L8 9zM16 9a4 4 0 0 1 0 6M18.500 6.500a8 8 0 0 1 0 11"/></symbol>
<symbol id="i-home" viewBox="0 0 24 24"><path d="M4 11l8-7 8 7v9H4zM10 20v-6h4v6"/></symbol>
<symbol id="i-pin" viewBox="0 0 24 24"><path d="M12 21s7-6 7-11a7 7 0 0 0-14 0c0 5 7 11 7 11z"/><circle cx="12" cy="10" r="2.500"/></symbol>
<symbol id="i-gps" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/></symbol>
<symbol id="i-wind" viewBox="0 0 24 24"><path d="M3 8h11a3 3 0 1 0-3-3M3 12h15a3 3 0 1 1-3 3M3 16h7"/></symbol>
<symbol id="i-thermo" viewBox="0 0 24 24"><path d="M10 14V5a2 2 0 0 1 4 0v9a4 4 0 1 1-4 0z"/></symbol>
<symbol id="i-plus" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></symbol>
<symbol id="i-dl" viewBox="0 0 24 24"><path d="M12 4v11M7 11l5 5 5-5M5 20h14"/></symbol>
<symbol id="i-ext" viewBox="0 0 24 24"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></symbol>
<symbol id="i-next" viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></symbol>
<symbol id="i-text" viewBox="0 0 24 24"><path d="M3 19L9 5l6 14M5.500 14h7M16 19l2.500-6 2.500 6M17 17h3"/></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><path d="M5 12l5 5 9-10"/></symbol>
<symbol id="i-leaf" viewBox="0 0 24 24"><path d="M5 19C5 10 10 5 20 4c0 10-5 15-15 15zM5 19l7-7"/></symbol>
<symbol id="i-cam" viewBox="0 0 24 24"><path d="M4 8h3l2-3h6l2 3h3v11H4zM12 11a3 3 0 1 0 0 6 3 3 0 0 0 0-6z"/></symbol>
<symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/></symbol>
<symbol id="i-seed" viewBox="0 0 24 24"><path d="M12 21v-9M12 12C12 8 9 6 5 6c0 4 3 6 7 6zM12 14c0-3 2-5 7-5 0 3-2 5-7 5z"/></symbol>
<symbol id="i-doc" viewBox="0 0 24 24"><path d="M7 3h7l5 5v13H7zM14 3v5h5M10 13h6M10 17h6"/></symbol>
</defs></svg>

<div class="shell">
<aside class="side" id="side">
  <a class="brand" href="#home" aria-label="Ana sayfa">Hemşehrim<i>.</i></a>
  <nav class="nav" aria-label="Bölümler"><div class="wrap" id="nav"></div></nav>
  <div class="sidefoot">Hemşehrim · çiftçinin tarım danışmanı</div>
</aside>
<div class="scrim" id="scrim"></div>
<div class="col">
<div class="mbar"><a class="brand" href="#home">Hemşehrim<i>.</i></a><button class="burger" id="burger" type="button" aria-label="Menüyü aç" aria-controls="side"><span></span><span></span><span></span></button></div>
<div class="toolbar">
    <div class="selw"><svg class="i"><use href="#i-pin"/></svg><select id="city" aria-label="Bulunduğunuz yer"></select></div>
    <button class="dark" onclick="gps()" title="Konumumu kullan"><svg class="i"><use href="#i-gps"/></svg><span class="lbl">Konumum</span></button>
    <button class="dark" id="fs" onclick="setFs()" aria-label="Yazı boyutunu değiştir"><svg class="i"><use href="#i-text"/></svg><span class="lbl" id="fsl">Yazıyı büyüt</span></button>
    <button class="dark" onclick="tourStart()" title="Rehber"><svg class="i"><use href="#i-help"/></svg><span class="lbl">Rehber</span></button>
  </div>
<style>
#hmBar{display:flex;align-items:center;justify-content:flex-end;flex-wrap:wrap;gap:10px;padding:8px 5%;overflow-wrap:anywhere}
#hmBar button,#hmBox button{font:inherit;font-size:.92rem;border-radius:2rem;padding:.55em 1em;background:#1f4932;color:white;border:1px solid #1f4932;cursor:pointer}
#hmBar #hmLogin,#hmBox .secondary{background:#fff;color:#214932;border-color:#a8baaa}
#hmBar [hidden],#hmBox [hidden],#hmRecords[hidden],#hmGuest[hidden]{display:none!important}
#hmBox{margin:auto;padding:clamp(18px,4vw,32px);width:min(94vw,455px);max-height:92dvh;border:0;border-radius:24px;color:#163122;background:#fffef9;box-shadow:0 22px 80px #07190c44}
#hmBox::backdrop{background:#091e15a6}
#hmBox h2{font:600 1.65rem var(--fh);margin:0 0 12px}
#hmBox label{display:block;margin:12px 0 5px;font-size:.94rem}
#hmBox input:not([type=checkbox]){display:block;width:100%;border:1px solid #99ae9e;border-radius:10px;padding:10px;background:white;color:#122d20;font:inherit}
#hmBox input[type=checkbox]{appearance:auto;width:17px;height:17px;vertical-align:middle;accent-color:#214932}
#hmBox small,#hmBox p{font-size:.83rem;line-height:1.45;color:#486051}
#hmBox #hmError{color:#a02215;margin:12px 0}
#hmBox .actions{display:flex;gap:8px;flex-wrap:wrap}
#hmBox button:disabled{opacity:.6}
</style>
<div id="hmBar"><span id="hmUser" role="status"></span>
<button id="hmLogin">Giriş Yap</button><button id="hmRegister">Ücretsiz Kayıt Ol</button>
<button hidden id="hmLogout">Çıkış Yap</button></div>
<dialog id="hmBox" aria-labelledby="hmTitle"><form id="hmForm" method="dialog">
<h2 id="hmTitle">Giriş Yap</h2>
<p>Kişisel takip tablonuza ve raporlarınıza erişin.</p>
<label for="hmEmail">E-posta</label><input id="hmEmail" type="email" maxlength="200" autocomplete="username" required>
<label for="hmPass">Parola</label><input id="hmPass" type="password" autocomplete="current-password" required>
<div id="hmAgain" hidden><small id="hmHint">15–128 karakter kullanın. Birkaç ilgisiz sözcük seçebilirsiniz.</small>
<label for="hmRepeat">Parola tekrarı</label><input id="hmRepeat" type="password" autocomplete="new-password"></div>
<label><input type="checkbox" id="hmShow"> Parolayı göster</label>
<div id="hmNotice" hidden>
<p>Yerel deneme sürümü · Yalnızca örnek bilgiler kullanın.</p>
<div id="hmDocs" aria-label="Bilgilendirme metinleri">
<button type="button" data-doc="privacyInfo">KVKK Aydınlatma Metni</button>
<button type="button" data-doc="privacyRules">Gizlilik Politikası</button>
<button type="button" data-doc="usageRules">Kullanım Koşulları ve Tarımsal Sorumluluk</button>
</div>
<label><input type="checkbox" id="hmAccept"> Aydınlatma metnini okudum.</label>
<label><input type="checkbox" id="hmTerms"> Kullanım koşullarını okudum ve kabul ediyorum.</label>
</div>
<p id="hmError" role="alert"></p>
<div class="actions"><button id="hmSubmit" type="submit">Giriş Yap</button><button id="hmCancel" type="button" class="secondary">Vazgeç</button></div>
</form></dialog>
<style>
#hmDocs{display:grid;gap:5px}
#hmDocs button{display:flex;align-items:center;justify-content:space-between;text-align:left;font-size:.88rem;font-weight:600;line-height:1.3;border-radius:10px;padding:9px 12px;color:#17452c;background:#edf3e9;border:1px solid #d6e2d0}
#hmDocs button::after{content:"›";font-size:1.25rem;margin-left:10px}
#hmDocs button:hover{background:#dcebd8}
#hmReader{padding:0;border:0;border-radius:20px;width:min(94vw,610px);max-height:90vh;max-height:90dvh;background:#fffef9;color:#183c29;margin:auto;box-shadow:0 24px 80px #07190c55}
#hmReader::backdrop{background:#07190c9c}
#hmReader[open]{display:flex;flex-direction:column}
#hmReader header,#hmReader footer{padding:16px 22px;background:#f1f5ed}
#hmReader h2{font:600 1.38rem/1.2 var(--fh);margin:5px 0}
#hmReader small{font-size:.77rem;letter-spacing:.04em}
#hmReadText{overflow:auto;overscroll-behavior:contain;padding:12px 22px;min-height:0}
#hmReader section{display:block}
#hmReader h3{font-weight:650;line-height:1.3;font-size:1rem;color:#214e35;margin:12px 0 5px}
#hmReader p{font-size:.94rem;line-height:1.5;margin:0 0 16px;color:#314637}
#hmReader footer{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between}
#hmReader button{background:#204c35;color:white;border:1px solid #204c35;border-radius:24px;font:inherit;font-size:.9rem;padding:9px 17px;cursor:pointer}
#hmReader #hmRead{background:white;color:#204c35}
#hmVoice:empty{display:none}
#hmVoice{width:100%;font-size:.8rem}
#hmDocs button:focus-visible,#hmReader button:focus-visible{outline:3px solid #b57210}
</style>
<dialog id="hmReader" aria-labelledby="hmDocTitle" lang="tr">
<header><small>Hemşehrim · Yerel prototip · Taslak 1.0</small><h2 id="hmDocTitle"></h2></header>
<div id="hmReadText" tabindex="0" autofocus></div>
<footer><button id="hmRead" type="button">Sesli oku</button><button id="hmClose" type="button">Kapat</button><span id="hmVoice" role="status"></span></footer>
</dialog>
<template id="privacyInfo">
<h3>Bu denemede hangi bilgiler kullanılır?</h3>
<p>Hesap açtığınızda e-posta adresinizi, parolanızın özetini, hesap türünü ve kayıt tarihini yerel veritabanına kaydederiz. Oturum ve giriş denemesi bilgilerini hesabınıza erişimi yönetmek için kullanırız.</p>
<h3>Bilgileri nasıl topluyoruz?</h3>
<p>Kayıt formundan ve uygulamaya girdiğiniz bilgilerden yararlanırız. Seçtiğiniz tarla, ürün, konum, takip kayıtları ve geri bildirimler ilgili özelliklerde kullanılabilir. Konum izni vermeden de bölge seçebilirsiniz.</p>
<h3>Hangi bilgiler paylaşılabilir?</h3>
<p>Hava, toprak ve uydu sorguları için koordinatlar dış servislere iletilebilir. Fotoğraf ve asistan özellikleri kullanıldığında içerikler yapılandırılan yapay zekâ sağlayıcılarına gönderilebilir. Ayrıntılar Gizlilik Politikası’nda yer alır.</p>
<h3>Haklarınız ve başvuru</h3>
<p>KVKK kapsamında verilerinizin işlenip işlenmediğini, amacını ve aktarım yapılan tarafları öğrenme, eksik veya yanlış bilgilerin düzeltilmesini ve koşulları oluştuğunda silinmesini veya yok edilmesini isteme haklarınız vardır. Düzeltme ve silmenin alıcılara bildirilmesini isteyebilir, yalnızca otomatik analizle aleyhinize çıkan sonuca itiraz edebilir ve hukuka aykırı işleme nedeniyle doğan zararın giderilmesini talep edebilirsiniz.</p>
<h3>Pilot öncesinde tamamlanacak bilgiler</h3>
<p>Veri sorumlusunun kimliği, başvuru kanalı, her işlem için hukuki sebep ve yurt dışı aktarım koşulları henüz kesinleşmedi. Bu taslakla gerçek kişisel veri girmeyin. Okudum kutusu açık rıza yerine geçmez.</p>
</template>
<template id="privacyRules">
<h3>Hesabınız ve kayıtlarınız</h3>
<p>Yerel sunucu hesap ve takip bilgilerini bu bilgisayardaki SQLite dosyasında saklar. Parolanın özeti tutulur. Takip tablosu ve raporlar hesabınıza bağlıdır. Bilgisayara veya yedeklerine erişebilen kişiler veritabanını okuyabilir.</p>
<h3>Tarayıcıda kalan bilgiler</h3>
<p>Oturum çerezi girişinizi sürdürür. Oturum 30 dakika hareketsizlikten sonra veya en geç 12 saat içinde sona erer. Ortak cihazda Çıkış Yap düğmesini kullanın. ÇKS taslağı geçici olarak sekmede tutulur. Yazı boyutu ve ürün tercihi gibi ayarlar tarayıcıda kalabilir.</p>
<h3>Dış servisler ve paylaşım</h3>
<p>Seçilen özelliğe göre Open-Meteo, NASA POWER, SoilGrids ve Copernicus gibi servisler konum bilgisi alabilir. Gemini veya Groq, gönderdiğiniz görselleri ya da sohbet içeriğini işleyebilir. Veriler yurt dışında işlenebilir. Fotoğraflarda yüz, belge ve kimlik bilgisi bulundurmayın.</p>
<p>Paylaşılan parti kodunu bilen kişiler üretici, tarla, ürün ve işlem bilgilerine erişebilir. Bu alanlarda gerçek ad veya özel bilgi kullanmayın. Sesli okuma tarayıcınızın ses hizmetini kullanır.</p>
<h3>Saklama süresi</h3>
<p>Hesap ve üretim kayıtları için otomatik silme takvimi henüz tanımlanmadı. Çıkış yapmak kayıtlarınızı silmez. Bu sürümü yalnızca örnek verilerle deneyin.</p>
</template>
<template id="usageRules">
<h3>Prototipin amacı</h3>
<p>Hemşehrim, tarımsal kararları desteklemek için geliştirilen bir deneme uygulamasıdır. Kayıt ücretsizdir. Hesap açmadan genel özellikleri inceleyebilirsiniz. Kişisel takip tablosu ve rapor indirme için giriş gerekir.</p>
<h3>Önerileri doğrulayın</h3>
<p>Hava tahminleri değişebilir. Sensör simülasyonları gerçek saha ölçümü değildir. Yaprak analizi, sulama ve rekolte sonuçları hata içerebilir. Uygulama kesin tanı veya verim garantisi sunmaz.</p>
<h3>Tarımsal sorumluluk</h3>
<p>Ürün etiketinden okunan bilgiler hatalı olabilir. Kritik kararları yetkili bir ziraat uzmanıyla değerlendirin. Hesaplanan hasat tarihi ve QR kayıtları kalıntı analizi veya resmî uygunluk belgesi değildir. ÇKS hazırlık föyü resmî başvuru oluşturmaz.</p>
<h3>Hesabınızı koruyun</h3>
<p>Deneme için örnek bir e-posta adresi ve başka yerde kullanmadığınız bir parola seçin. Başkalarının verilerini yüklemeyin. Paylaşılan bir cihazda işiniz bitince oturumu kapatın.</p>
</template>
<script>
(()=>{
 const by=id=>document.getElementById(id), dlg=by("hmReader"), area=by("hmReadText"), read=by("hmRead"), voice=by("hmVoice");
 const synth=window.speechSynthesis;
 let trigger,run=0,active=false,utterance;
 function stop(){
   run++;if(active&&synth)synth.cancel();active=false;read.textContent="Sesli oku";utterance=null;
 }
 by("hmDocs").addEventListener("click",e=>{
   const btn=e.target.closest("button[data-doc]");if(!btn)return;
   trigger=btn;by("hmDocTitle").textContent=btn.textContent;
   area.replaceChildren(by(btn.dataset.doc).content.cloneNode(true));
   voice.textContent="";dlg.showModal();area.scrollTop=0;area.focus();
 });
 by("hmClose").onclick=()=>dlg.close();
 dlg.onclose=()=>{stop();trigger?.focus()};
 read.onclick=()=>{
   voice.textContent="";
   if(active){stop();return}
   if(!synth||!window.SpeechSynthesisUtterance){voice.textContent="Tarayıcı sesli okumayı desteklemiyor.";return}
   const id=++run;active=true;read.textContent="Durdur";synth.cancel();
   const parts=[trigger.textContent,...Array.from(area.children,x=>x.textContent).flatMap(x=>x.split(/(?<=[.!?])\s+/))];
   function next(){
     if(id!==run)return;
     if(!parts.length){stop();return}
     utterance=new SpeechSynthesisUtterance(parts.shift());utterance.lang="tr-TR";
     utterance.onend=next;utterance.onerror=()=>{if(id===run){stop();voice.textContent="Sesli okuma başlatılamadı. Cihazın Türkçe ses ayarlarını kontrol edin."}};
     synth.speak(utterance);
   }
   next();
 };
})();
</script>

<script>
(()=>{
const el=k=>document.getElementById("hm"+k), box=el("Box"),form=el("Form");
let signup=false, user=null, last=Date.now(), pulse=last;
const clearDraft=()=>{try{sessionStorage.removeItem("hm_cks_session")}catch{}};
function reset(){clearDraft();location.reload()}
window.addEventListener("storage",e=>{if(e.key==="hm_changed")reset()});
function changed(){try{localStorage.setItem("hm_changed",String(Date.now()))}catch{}reset()}
function render(u){
 user=u;el("User").textContent=u?u.email:"";
 el("Login").hidden=el("Register").hidden=!!u;el("Logout").hidden=!u;
}
function reveal(){el("Pass").type=el("Repeat").type=el("Show").checked?"text":"password"}
function show(reg){
 signup=reg;form.reset();reveal();el("Error").textContent="";
 el("Again").hidden=el("Notice").hidden=!reg;
 el("Repeat").required=el("Accept").required=el("Terms").required=reg;
 el("Pass").autocomplete=reg?"new-password":"current-password";
 el("Pass").minLength=reg?15:1;
 el("Hint").textContent="15–128 karakter kullanın. Birkaç ilgisiz sözcük seçebilirsiniz.";
 el("Title").textContent=el("Submit").textContent=reg?"Ücretsiz Kayıt Ol":"Giriş Yap";
 box.showModal();el("Email").focus();
}
el("Show").onchange=reveal;
el("Pass").oninput=()=>{el("Hint").textContent=Array.from(el("Pass").value).length+" / 15–128 karakter"};
el("Login").onclick=()=>show(false);el("Register").onclick=()=>show(true);
el("Cancel").onclick=()=>box.close();box.onclose=()=>form.reset();
box.oncancel=e=>{if(el("Submit").disabled)e.preventDefault()};
async function send(path,data){
 const r=await fetch("/api/account/"+path,{method:"POST",headers:{"Content-Type":"application/json","X-HM-Web":"1"},body:JSON.stringify(data)});
 const out=await r.json();if(!r.ok)throw Error(out.error||"İşlem tamamlanamadı.");return out
}
form.onsubmit=async e=>{
 e.preventDefault();if(el("Submit").disabled)return;
 if(signup&&el("Pass").value!==el("Repeat").value){el("Error").textContent="Parolalar eşleşmiyor.";return}
 el("Submit").disabled=el("Cancel").disabled=true;
 try{await send(signup?"register":"login",{email:el("Email").value.trim(),password:el("Pass").value,kvkk:el("Accept").checked,terms:el("Terms").checked});changed()}
 catch(err){el("Error").textContent=err.message}
 finally{el("Submit").disabled=el("Cancel").disabled=false}
};
async function logout(){
 try{await send("logout",{});changed()}
 catch{el("User").textContent="Çıkış yapılamadı. Bağlantınızı kontrol edin."}
}
el("Logout").onclick=logout;
async function me(initial){
 try{const r=await fetch("/api/account/me");
 if(r.status===401){if(user)reset();return}
 if(!r.ok)return;const u=(await r.json()).user;
 if(!initial&&u.id!==user?.id)return reset();render(u)}
 catch{}
}
for(const ev of ["pointerdown","keydown","wheel"])window.addEventListener(ev,()=>{
 if(!user)return;
 if(Date.now()-last>=1800000){logout();return}
 last=Date.now();if(last-pulse>60000){pulse=last;me(false)}
},{passive:true});
setInterval(()=>{if(user&&Date.now()-last>=1800000)logout()},10000);
window.addEventListener("pageshow",e=>{if(e.persisted)reset()});
me(true);
})();
</script>

<main class="wrap">

<section class="view on" id="v-home">
  <div class="greet"><small id="gdate"></small><h1 id="greet">İyi günler</h1></div>
  <div class="home">
    <div class="hero day sunny" id="sc">
      <div class="fx"><div class="wind"></div><div class="drops"></div><div class="flakes"></div></div>
      <div class="hero-in">
        <div class="hloc"><svg class="i"><use href="#i-pin"/></svg><span id="hl">—</span></div><div class="hdate" id="date"></div>
        <div class="hmain"><div class="deg" id="hd">…</div><div class="cond"><b><svg class="i" id="hic"><use href="#i-sun"/></svg><span id="hc2">Yükleniyor</span></b><span id="hmm"></span></div></div>
        <div class="hstats" id="hstats"></div>
      </div>
      <div class="week" id="week"></div>
    </div>
    <aside class="panel"><h3>Bugünün kontrolleri</h3><div id="verdict"></div></aside>
  </div>

  <h2 class="sec">Bölümler</h2>
  <div class="menu" id="tiles"></div>
</section>

<section class="view" id="v-hava">
  <div class="vh"><svg class="i"><use href="#i-cloud"/></svg><div><h2>Hava durumu</h2><p>Bugünün durumu ve 7 günlük tahmin</p></div><button class="ghost sp" onclick="speak('hava')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <div class="stats" id="hgrid"></div>
  <div style="margin-top:14px" id="frost"></div>
  <h3 class="sec">Önümüzdeki 7 gün</h3>
  <div class="card"><svg id="chart" viewBox="0 0 640 210" width="100%" role="img" aria-label="7 günlük sıcaklık grafiği"></svg>
  <div class="legend"><span><s style="background:#c9651f"></s>En yüksek sıcaklık</span><span><s style="background:#3f6f94"></s>En düşük sıcaklık</span></div></div>
  <h3 class="sec">Rüzgâr yönü</h3>
  <div class="card"><div class="chips" id="wdays"></div><p class="sub" style="margin-top:10px">Gösterilen yön rüzgârın geldiği yöndür (ör. Kuzey = kuzeyden esiyor). Ok, rüzgârın gittiği tarafı gösterir.</p></div>
</section>

<section class="view" id="v-hastalik">
  <div class="vh"><svg class="i"><use href="#i-leaf"/></svg><div><h2>Hastalık tespiti</h2><p>Yaprak teşhisi, ilaç miktarı ve hasat karnesi</p></div><button class="ghost sp" onclick="speak('hastalik')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <ol class="kzs" id="kzs"></ol>
  <div id="kzback"></div>
  <div id="kz">Yükleniyor…</div>
</section>

<section class="view" id="v-ilac">
  <div class="vh"><svg class="i"><use href="#i-ilac"/></svg><div><h2>İlaç ne zaman atılır?</h2><p>Rüzgâr ve yağmura göre uygun saatler</p></div><button class="ghost sp" onclick="speak('ilac')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <div id="best"></div>
  <div id="spw" style="margin-top:14px"></div>
  <h3 class="sec">Önümüzdeki 36 saat</h3>
  <div class="card"><div class="tl" id="strip"></div><div class="tk" id="tk"></div>
  <div class="leg"><span><s style="background:var(--ok)"></s>Uygun</span><span><s style="background:#dcc9c5"></s>Uygun değil</span></div></div>
  <p class="sub" style="margin-top:12px">Ölçüt: rüzgâr 15 km/saatin altında, yağmur ihtimali %30'un altında, sıcaklık 5 ile 30 derece arasında. Bu genel bir kuraldır, ilaç kutusundaki yazı önceliklidir.</p>

</section>

<section class="view" id="v-sulama">
  <div class="vh"><svg class="i"><use href="#i-drop"/></svg><div><h2>Sulama</h2><p>Bu hafta ne kadar suya ihtiyaç var?</p></div><button class="ghost sp" onclick="speak('sulama')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <div class="card"><div style="font-weight:700;margin-bottom:10px">Ektiğiniz ürünü seçin</div><div class="chips" id="crops"></div></div>
  <div class="card" id="irr"></div>
  <p class="sub" style="margin-top:12px">FAO yöntemiyle hesaplanır, bitki katsayısı yaklaşıktır. 1 mm su, dekara 1 ton demektir.</p>
</section>

<section class="view" id="v-toprak">
  <div class="vh"><svg class="i"><use href="#i-soil"/></svg><div><h2>Toprak ve Ekim takvimi</h2><p>Toprak durumu, ne ekebileceğiniz ve ekim–dikim dönemleri</p></div><button class="ghost sp" onclick="speak('toprak')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <div id="soil">Yükleniyor…</div>
  <p class="sub" style="margin-top:12px">Uydu ve model tahminidir (üst 5 cm). Laboratuvar analizi yerine geçmez.</p>
 
    <div class="card" style="margin-top:22px">
    <h3 class="sec" style="margin-top:0">Bu şehirde ne ekebilirsiniz?</h3>
    <div class="grid3">
      <label class="fld"><span>Şehir</span><select id="tkv_sehir"></select></label>
      <label class="fld"><span>Ürün</span><select id="tkv_urun"></select></label>
      <label class="fld"><span>Ekim tarihi</span><input type="date" id="tkv_tarih"></label>
    </div>
    <div id="ek_sonuc"></div>
    <p class="sub" style="margin-top:10px">Eşikler taslaktır; ekimden önce ziraat mühendisine danışın.</p>
  </div>

<h3 class="sec">Mevsime göre</h3>
<div class="grid2" id="tkv_sezon"></div>

<h3 class="sec">Aya göre</h3>
<div class="chips" id="tkv_aylar" style="margin-bottom:12px"></div>
<div id="tkv_ay"></div>

<h3 class="sec">Yıllık görünüm</h3>
<div class="card" style="overflow-x:auto">
  <div id="tkv_grid"></div>
  <p class="sub">E: ekim/dikim · H: hasat</p>
</div>
<p class="sub" style="margin-top:12px">Takvim genel (taslak) değerlerdir; rakım, çeşit ve havaya göre 2–4 hafta kayabilir. Ekimden önce ilçe tarım müdürlüğüne veya ziraat mühendisine danışın.</p>
</section>

<section class="view" id="v-hasat">
  <div class="vh"><svg class="i"><use href="#i-cal"/></svg><div><h2>Hasat günü</h2><p>İlaçtan sonra bekleme süresi dolmadan hasat etmeyin</p></div><button class="ghost sp" onclick="speak('hasat')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <div class="card">
    <div class="grid3">
      <label class="fld"><span>En son ilaç attığınız gün</span><input type="date" id="d1"></label>
      <label class="fld"><span>Bekleme süresi (gün)</span><input type="number" min="0" inputmode="numeric" id="d2" placeholder="Örn. 14"><small>İlaç kutusunda yazar</small></label>
      <label class="fld"><span>Hasat günü <i>(isteğe bağlı)</i></span><input type="date" id="d3"><small>Düşündüğünüz günü girerseniz güvenli mi diye bakarız</small></label>
    </div>
    <button class="pri" onclick="hasat()"><svg class="i"><use href="#i-check"/></svg>Hesapla</button>
    <div id="hres" style="margin-top:16px"></div>
  </div>
  <p class="sub" style="margin-top:12px">Bekleme süresini <a href="https://bku.tarimorman.gov.tr/Kullanim/TavsiyeArama" target="_blank" rel="noopener">Bakanlığın ilaç sorgulama sayfasından</a> da bulabilirsiniz.</p>
</section>

<section class="view" id="v-takip">
  <div class="vh"><svg class="i"><use href="#i-list"/></svg><div><h2>Takip tablosu</h2><p>Hastalık ve kalıntı kayıtları</p></div><button class="ghost sp" onclick="speak('takip')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <p id="hmGuest" class="sub">Kişisel kayıtlarınızı görmek ve rapor indirmek için giriş yapın.</p>
  <div id="hmRecords" hidden>
  <h3 class="sec" style="margin-top:6px">Göstergeler</h3>
  <div class="kpis" id="cards"></div>
  <div class="bar-act"><h3 class="sec">Kayıtlar</h3><a class="btn ghost" href="/api/report"><svg class="i"><use href="#i-dl"/></svg>Raporu indir</a></div>
  <details class="addbox" id="addbox"><summary><svg class="i"><use href="#i-plus"/></svg>Yeni kayıt ekle</summary><div class="in"><div class="grid2" id="form"></div><button class="pri" onclick="add()"><svg class="i"><use href="#i-check"/></svg>Kaydı ekle</button></div></details>
  <div class="recs" id="rows"></div>
  <div class="empty" id="empty">Henüz kayıt yok. Yukarıdan ilk kaydı ekleyin.</div></div>
</section>


<section class="view" id="v-cks">
  <div class="printonly"><b style="font-family:var(--fh);font-size:1.3rem">ÇKS Başvuru Hazırlık Föyü</b><div class="sub" id="cks_pdate"></div></div>
  <div class="vh"><svg class="i"><use href="#i-doc"/></svg><div><h2>ÇKS başvurusu</h2><p>Çiftçi Kayıt Sistemi için hazırlık föyü</p></div><button class="ghost sp noprint" onclick="speak('cks')"><svg class="i"><use href="#i-spk"/></svg>Sesli oku</button></div>
  <div class="card">
    <b style="font-family:var(--fh);font-size:1.15rem;font-weight:450">ÇKS nedir?</b>
    <p style="margin-top:6px">Çiftçi Kayıt Sistemi (ÇKS), Tarım ve Orman Bakanlığı'nın üretici ve arazi kayıt sistemidir. Tarımsal desteklerden yararlanmak için üreticinin ÇKS'ye kayıtlı olması gerekir. Başvuru, bağlı olduğunuz İlçe Tarım ve Orman Müdürlüğü'ne yapılır.</p>
    <p class="sub" style="margin-top:8px">Bu sayfa başvuruyu sizin yerinize yapmaz; belgelerinizi ve parsel bilgilerinizi düzenleyip yazdırılabilir bir föy hazırlar.</p>
  </div>
  <h3 class="sec">Başvuru adımları</h3>
  <ol class="steps">
    <li><b>Belgeleri toplayın</b>Aşağıdaki listeyi işaretleyerek eksiklerinizi görün.</li>
    <li><b>Parselleri girin</b>Ada/parsel, alan, mülkiyet ve ürün bilgilerini yazın.</li>
    <li><b>Föyü yazdırın</b>Çıktıyı belgelerinizle birlikte ilçe müdürlüğüne götürün.</li>
    <li><b>Teyit edin</b>Kaydınızın tamamlandığını müdürlükten sorun.</li>
  </ol>
  <h3 class="sec">Belge listesi</h3>
  <div class="card">
    <div class="bl" style="margin-top:0"><span>Hazır belgeler</span><b id="cks_pr">0 / 0</b></div>
    <div class="bar"><i id="cks_bar" style="width:0%"></i></div>
    <div id="cks_bel" style="margin-top:14px"></div>
    <p class="sub">Gerekli belgeler il ve ilçeye, mülkiyet türüne göre değişebilir. Güncel listeyi ilçe müdürlüğünden teyit edin.</p>
  </div>
  <h3 class="sec">Üretici ve parsel bilgileri</h3>
  <div class="card">
    <div class="grid3">
      <label class="fld"><span>Ad soyad</span><input id="cks_ad" autocomplete="name"></label>
      <label class="fld"><span>İlçe</span><input id="cks_ilce"></label>
      <label class="fld"><span>Köy / mahalle</span><input id="cks_koy"></label>
    </div>
    <p class="sub" style="margin:-6px 0 14px">Güvenliğiniz için T.C. kimlik numarası bu forma yazılmaz; müdürlükte beyan edin. Föy bu sekmede geçici tutulur. Hesap değişiminde veya oturum kapandığında temizlenir.</p>
  </div>
  <div id="cks_parsel" class="recs" style="margin-top:14px"></div>
  <div class="bar-act noprint"><span class="sub" id="cks_top"></span><span style="display:flex;gap:8px;flex-wrap:wrap"><button class="ghost" id="cks_add" type="button"><svg class="i"><use href="#i-plus"/></svg>Parsel ekle</button><button class="pri" onclick="print()" type="button"><svg class="i"><use href="#i-dl"/></svg>Föyü yazdır</button><button class="danger" id="cks_clr" type="button">Temizle</button></span></div>
  <div class="noprint">
  <h3 class="sec">Resmî bağlantılar</h3>
  <div class="src">
    <a href="https://www.tarimorman.gov.tr" target="_blank" rel="noopener"><span><b>Tarım ve Orman Bakanlığı</b><small>Duyurular ve ilçe müdürlükleri</small></span><svg class="i"><use href="#i-ext"/></svg></a>
    <a href="https://www.turkiye.gov.tr" target="_blank" rel="noopener"><span><b>e-Devlet</b><small>Çiftçi kayıt bilgilerinizi sorgulayın</small></span><svg class="i"><use href="#i-ext"/></svg></a>
  </div></div>
</section>
<section class="view" id="v-yardim">
  <div class="vh"><svg class="i"><use href="#i-book"/></svg><div><h2>Yardım ve kaynaklar</h2><p>Resmî sayfalar ve bağlantılar</p></div></div>
  <div class="src" id="src"></div>
  <p class="sub" style="margin-top:14px">Yakında: yaprak fotoğrafından hastalık teşhisi.</p>
</section>
<section class="view" id="v-asistan">
<h2>Hemşehrim</h2>
<p>Sulama, don, ilaçlama zamanı ve bitki bakımı hakkında yazarak soru sorabilirsiniz. Kesin ilaç dozu ve hastalık tanısı için ürün etiketine bakın veya ziraat mühendisine danışın.</p>
<div id="asChat" style="min-height:260px;max-height:55vh;overflow-y:auto;display:flex;flex-direction:column;gap:10px;padding:12px;border:1px solid var(--line);border-radius:12px;background:#fff"></div>
<div style="display:flex;gap:8px;margin-top:10px">
<input id="asIn" maxlength="1500" placeholder="Sorunuzu yazın" style="flex:1;font:inherit;padding:12px;border:1px solid var(--line);border-radius:10px">
<button id="asSend" type="button" style="background:var(--ink);color:#fff;border:0;border-radius:10px;padding:0 18px;font:inherit;font-weight:700;cursor:pointer">Gönder</button>
</div>
</section>

<footer>Hemşehrim. Öneriler bilgilendirme amaçlıdır. İlaçta etiket ve ziraat mühendisi talimatı esastır.<span id="credit"></span></footer>
</main>
</div></div>

<div id="tour"><small id="ts"></small><h3 id="tt"></h3><p id="tp"></p><div class="tb"><button class="dark" onclick="tourEnd()">Kapat</button><button class="dark" id="tb" onclick="tourGo(-1)">Geri</button><button class="next" id="tn" onclick="tourGo(1)">İleri</button></div></div>
<div id="toast" role="status"></div>

<script>
const $=id=>document.getElementById(id);
const CITIES={"Kütahya":[39.42,29.98],"Burdur":[37.72,30.29],"Bucak":[37.46,30.60],"Kastamonu":[41.39,33.78],"Manisa":[38.62,27.43],"Gaziantep":[37.07,37.38],"Trabzon":[41.00,39.73]};
const SECT=[["home","Ana Sayfa","home",""],["hava","Hava Durumu","cloud","7 günlük tahmin ve don uyarısı"],["hastalik","Hastalık Tespiti","leaf","Yaprak teşhisi, ilaç miktarı ve hasat karnesi"],["ilac","İlaçlama","ilac","İlaç atmak için uygun saatler"],["sulama","Sulama","drop","Bu hafta ne kadar su gerekiyor"],["toprak","Toprak ve Ekim Takvimi","soil","Toprak durumu, ne ekilir ve ekim–dikim dönemleri"],["hasat","Hasat","cal","İlaçtan sonra bekleme süresi"],["takip","Takip","list","Hastalık ve kalıntı kayıtları"],["cks","ÇKS Başvurusu","doc","Çiftçi Kayıt Sistemi hazırlık föyü"],["yardim","Yardım","book","Resmî sayfalar ve bağlantılar"],["asistan","AI Asistan","book","Tarım sorularınızı yazın, yanıt alın"]];
const CARDS=[["ab2030","AB 2030 Kalıntı Uyum Oranı","gümrük iade riski azaldı"],["pestisit","Önlenen Gereksiz Pestisit","ortalama kimyasal tasarruf"],["qr","QR Doğrulama Taraması","ortalama düşük mazot ayak izi"],["tarsim","TARSİM ve Arıcı Ağı Etkileşimi","güven"]];
const F=[["district","İlçe / Havza","Örn. Bucak"],["product","Ürün","Örn. Elma"],["risk","Baskın risk","Örn. Karaleke"],["advice","İlaç tavsiyesi","Örn. Etiketteki dozu uygulayın"]];
const RES=["Uygun","Bekleme süresinde","Riskli"];
const CROPS=[["Buğday",1.15],["Arpa",1.15],["Pancar",1.20],["Patates",1.15],["Antep fıstığı",0.95],["Fındık",0.95],["Bucak Salebi",1.00],["Çay",1.00],["Meyve bahçesi",0.95]];
const SRC=[["Bitki Koruma Ürünleri (BKÜ)","https://bku.tarimorman.gov.tr/Kullanim/TavsiyeArama","İlaç, doz ve bekleme süresi"],["Sulama Bilgi Sistemi (SUET)","https://suet.tarimorman.gov.tr","Bitkinin su tüketimi"],["TARSİM","https://www.tarsim.gov.tr","Tarım sigortası"],["Tohum Çeşit Listesi","https://www.tarimorman.gov.tr/BUGEM/TTSM/Menu/30/Milli-Cesit-Listesi","Tescilli çeşitler"],["TÜİK Bitkisel Üretim","https://biruni.tuik.gov.tr/medas/?kn=92&locale=tr","İl ve ilçe üretim verisi"],["Open-Meteo","https://open-meteo.com/en/docs","Hava verisinin kaynağı"],["SoilGrids","https://rest.isric.org/soilgrids/v2.0/docs","Toprak verisinin kaynağı"],["FAO CROPWAT","https://www.fao.org/land-water/databases-and-software/cropwat/en/","Sulama yöntemi"],["Copernicus Uydu","https://dataspace.copernicus.eu","Uydu bitki sağlığı"],["PlantVillage","https://www.kaggle.com/datasets/emmarex/plantdisease","Yaprak hastalığı görüntüleri"],["FAO Bitki Sağlığı","https://www.fao.org/plant-health-2020/about/en/","Zararlı kayıpları"],["BTK Pazar Verileri","https://www.btk.gov.tr/pazar-verileri","Kırsal internet"]];
const TOUR=[["Hoş geldiniz","Bu kısa rehber uygulamayı tanıtır. İstediğiniz an Kapat'a basabilirsiniz.","home"],["Bugünün kontrolleri","Sağdaki liste, bugün don, ilaç ve sulama durumunu kısa cümlelerle söyler.","home"],["İlaç ne zaman atılır","Yeşil saatlerde rüzgâr ve yağmur yoktur. İlacı o saatlerde atın.","ilac"],["Sulama","Ektiğiniz ürünü seçin. Bu hafta suya ne kadar ihtiyaç olduğunu görürsünüz.","sulama"],["Hasat günü","İlaç tarihini ve bekleme süresini girin. En erken güvenli hasat gününü hesaplarız.","hasat"],["Yardımcı düğmeler","Üstteki yer listesinden köyünüzü seçin. Yazı düğmesi yazıyı büyütür. Sesli oku düğmesi ekrandaki yazıyı okur. Bölümler arasında üstteki sekmelerle geçersiniz.","home"]];
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const post=(u,b)=>fetch(u,{method:"POST",body:JSON.stringify(b)});
const ls=(k,v)=>{try{if(v===undefined)return localStorage.getItem(k);localStorage.setItem(k,v)}catch(e){return null}};
const ic=n=>`<svg class="i"><use href="#i-${n}"/></svg>`;
const WD8=["Kuzey","Kuzeydoğu","Doğu","Güneydoğu","Güney","Güneybatı","Batı","Kuzeybatı"],WD8k=["K","KD","D","GD","G","GB","B","KB"];
const wdi=d=>Math.round((((d%360)+360)%360)/45)%8;
const wdTxt=d=>d==null?"—":WD8[wdi(d)]+" ("+WD8k[wdi(d)]+")";
const wdArrow=d=>d==null?"":`<svg class="i" style="transform:rotate(${(d+180)%360}deg)" viewBox="0 0 24 24"><path d="M12 20V4M6 10l6-6 6 6"/></svg>`;
function wdays(){const D=W.daily,a=D.wind_direction_10m_dominant,e=$("wdays");if(!e)return;if(!a){e.textContent="Rüzgâr yönü verisi alınamadı.";return}
  e.innerHTML=D.time.map((t,i)=>`<span class="chip" style="cursor:default;display:inline-flex;align-items:center;gap:6px">${wdArrow(a[i])}<span><b>${i?new Date(t+"T12:00:00").toLocaleDateString("tr-TR",{weekday:"short"}):"Bugün"}</b> ${wdTxt(a[i])}</span></span>`).join("")}
function spw(){const c=W.current,d=c.wind_direction_10m,e=$("spw");if(!e)return;if(d==null){e.innerHTML="";return}
  e.innerHTML=rule("Rüzgâr yönü",[c.wind_speed_10m>15?"warn":"ok",wdTxt(d),`Rüzgâr ${WD8[wdi(d)]} yönünden esiyor; ilaç ${WD8[wdi(d+180)]} tarafına sürüklenebilir. O tarafta komşu ekim, arı kovanı, su kaynağı veya yerleşim varsa ilaçlamayı ertelemeyi ya da mesafe bırakmayı düşünün.`])}
function toast(m){const t=$("toast");t.textContent=m;t.classList.add("on");clearTimeout(toast.t);toast.t=setTimeout(()=>t.classList.remove("on"),2200)}
const WC=c=>c==0?["Açık","sun"]:c==1?["Az bulutlu","sun"]:c==2?["Parçalı bulutlu","cloud"]:c==3?["Bulutlu","cloud"]:c<=48?["Sisli","cloud"]:c<=57?["Çiseleme","rain"]:c<=67?["Yağmurlu","rain"]:c<=77?["Karlı","snow"]:c<=82?["Sağanak","rain"]:c<=86?["Kar sağanağı","snow"]:["Gök gürültülü fırtına","rain"];
let coord=null,W=null,V={},KC=+(ls("hm_crop")||0),SZ=[19,21.5,24],LB=["Yazıyı büyüt","Yazıyı daha büyüt","Yazıyı küçült"],si=+(ls("hm_si")||0);
if(!(si>=0&&si<3))si=0;if(!(KC>=0&&KC<CROPS.length))KC=0;
function applyFs(){document.documentElement.style.fontSize=SZ[si]+"px";$("fsl").textContent=LB[si]}
function setFs(){si=(si+1)%3;applyFs();ls("hm_si",si)}applyFs();
$("date").textContent=new Date().toLocaleDateString("tr-TR",{weekday:"long",day:"numeric",month:"long",year:"numeric"});
$("nav").innerHTML=SECT.map(s=>`<a href="#${s[0]}" data-s="${s[0]}">${ic(s[2])}${s[1]}</a>`).join("");
$("tiles").innerHTML=SECT.slice(1).map(s=>`<a class="mi" href="#${s[0]}"><span class="mb">${ic(s[2])}</span><span><b>${s[1]}</b><small>${s[3]}</small></span>${ic("next")}</a>`).join("");
function show(){let v=location.hash.slice(1)||"home";if(!$("v-"+v))v="home";document.querySelectorAll(".view").forEach(e=>e.classList.toggle("on",e.id=="v-"+v));document.body.dataset.v=v;
  document.querySelectorAll("#nav a").forEach(a=>{const on=a.dataset.s==v;a.classList.toggle("on",on);if(on)a.scrollIntoView({block:"nearest",inline:"center"})});
  if(window.speechSynthesis)speechSynthesis.cancel();scrollTo(0,0)}
addEventListener("hashchange",show);show();
function speak(v){if(!window.speechSynthesis)return alert("Bu cihaz sesli okumayı desteklemiyor");if(speechSynthesis.speaking){speechSynthesis.cancel();return}const u=new SpeechSynthesisUtterance($("v-"+v).innerText);u.lang="tr-TR";speechSynthesis.speak(u)}
let ts=0;
function tourStart(){ts=0;tourDraw();$("tour").classList.add("on")}
function tourEnd(){$("tour").classList.remove("on");ls("hm_tour","1");location.hash="home"}
function tourGo(d){ts+=d;if(ts>=TOUR.length)return tourEnd();if(ts<0)ts=0;tourDraw()}
function tourDraw(){const s=TOUR[ts];$("ts").textContent=`Adım ${ts+1} / ${TOUR.length}`;$("tt").textContent=s[0];$("tp").textContent=s[1];location.hash=s[2];$("tn").textContent=ts==TOUR.length-1?"Bitir":"İleri";$("tb").style.display=ts?"":"none"}
const cur=()=>coord||CITIES[$("city").value];
function gps(){navigator.geolocation?navigator.geolocation.getCurrentPosition(p=>{coord=[p.coords.latitude,p.coords.longitude];go()},()=>alert("Konum izni verilmedi")):alert("Bu cihazda konum yok")}
const dayLbl=t=>{const d=t.slice(0,10);return d==W.current.time.slice(0,10)?"Bugün":d==W.daily.time[1]?"Yarın":d.slice(8)+"."+d.slice(5,7)};
const rule=(l,x)=>`<div class="chk ${x[0]}"><div class="chk-h"><b>${l}</b><em>${x[1]}</em></div><p>${x[2]}</p></div>`;
const vrow=(l,x,i)=>`<div class="vrow ${x[0]}">${ic(i)}<div><div class="vt"><b>${l}</b><em>${x[1]}</em></div><p>${x[2]}</p></div></div>`;
function chart(){const d=W.daily,mx=d.temperature_2m_max.map(Math.round),mn=d.temperature_2m_min.map(Math.round),hi=Math.max(...mx)+2,lo=Math.min(...mn)-2,X=i=>50+i*90,Y=v=>38+(hi-v)/(hi-lo||1)*115;
  const pl=a=>a.map((v,i)=>`${X(i)},${Y(v)}`).join(" ");
  $("chart").innerHTML=`<polyline points="${pl(mx)}" fill="none" stroke="#c9651f" stroke-width="3" stroke-linejoin="round"/><polyline points="${pl(mn)}" fill="none" stroke="#3f6f94" stroke-width="3" stroke-linejoin="round"/>`+
  d.time.map((t,i)=>`<circle cx="${X(i)}" cy="${Y(mx[i])}" r="4.500" fill="#fff" stroke="#c9651f" stroke-width="3"/><circle cx="${X(i)}" cy="${Y(mn[i])}" r="4.500" fill="#fff" stroke="#3f6f94" stroke-width="3"/><text x="${X(i)}" y="${Y(mx[i])-12}" text-anchor="middle" font-size="15" font-weight="700" fill="#a24f14">${mx[i]}°</text><text x="${X(i)}" y="${Y(mn[i])+24}" text-anchor="middle" font-size="15" font-weight="700" fill="#2f5878">${mn[i]}°</text><text x="${X(i)}" y="200" text-anchor="middle" font-size="14" fill="#58604f">${i?new Date(t+"T12:00:00").toLocaleDateString("tr-TR",{weekday:"short"}):"Bugün"}</text><use href="#i-${WC(d.weather_code[i])[1]}" x="${X(i)-11}" y="2" width="22" height="22" fill="none" stroke="#1a2019" stroke-width="1.7"/>`).join("")}
let goTok=0;
async function getW(la,lo){
  try{const ac=new AbortController(),t=setTimeout(()=>ac.abort(),8000);
    const j=await(await fetch(`https://api.open-meteo.com/v1/forecast?latitude=${la}&longitude=${lo}&current=temperature_2m,apparent_temperature,wind_speed_10m,wind_direction_10m,relative_humidity_2m,precipitation,weather_code,is_day&hourly=temperature_2m,wind_speed_10m,precipitation_probability,precipitation&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,et0_fao_evapotranspiration,wind_direction_10m_dominant&forecast_days=7&timezone=auto`,{signal:ac.signal})).json();clearTimeout(t);
    if(j&&j.current&&j.daily)return j}catch(e){}
  const j=await(await fetch(`/api/weather?lat=${la}&lon=${lo}`)).json();if(!j.current)throw new Error("weather");return j}
async function go(){
  const tok=++goTok,[la,lo]=cur();
  $("soil").textContent="Yükleniyor…";
  const soilP=(async()=>{const ac=new AbortController(),t=setTimeout(()=>ac.abort(),150000);
    try{return await(await fetch(`/api/soil?lat=${la}&lon=${lo}`,{signal:ac.signal})).json()}finally{clearTimeout(t)}})();soilP.catch(()=>{});
  try{
    const Wn=await getW(la,lo);if(tok!=goTok)return;W=Wn;
    const c=W.current,D=W.daily,[tx,ico]=WC(c.weather_code),w=c.wind_speed_10m,wl=w<=15?"hafif":w<=30?"orta":"kuvvetli",cd=c.weather_code,
      cond=cd<=2?"sunny":cd<=48?"cloudy":(cd>=71&&cd<=77)||cd==85||cd==86?"snow":"rain";
    $("sc").className="hero "+(c.is_day?"day":"night")+" "+cond;
    $("hl").textContent=coord?"Konumunuz":$("city").value;
    $("hd").textContent=Math.round(c.temperature_2m)+"°";$("hc2").textContent=tx;$("hic").innerHTML=`<use href="#i-${ico}"/>`;
    $("hmm").textContent=`En yüksek ${Math.round(D.temperature_2m_max[0])}°, en düşük ${Math.round(D.temperature_2m_min[0])}°`;
    const hs=[["wind","Rüzgâr",`${w} km/sa`],["wind","Rüzgâr yönü",wdTxt(c.wind_direction_10m)],["drop","Nem",`%${c.relative_humidity_2m}`],["thermo","Hissedilen",`${Math.round(c.apparent_temperature)}°`],["rain","Bugün yağış",`${(D.precipitation_sum[0]||0).toFixed(1)} mm`]];
    $("hstats").innerHTML=hs.map(h=>`<div class="hs">${ic(h[0])}<span><small>${h[1]}</small><b>${h[2]}</b></span></div>`).join("");
    $("week").innerHTML=D.time.map((t,i)=>{const p=D.precipitation_sum[i]||0;return `<div class="wd"><span class="dn">${i?new Date(t+"T12:00:00").toLocaleDateString("tr-TR",{weekday:"short"}):"Bugün"}</span>${ic(WC(D.weather_code[i])[1])}<b>${Math.round(D.temperature_2m_max[i])}°</b><small>${Math.round(D.temperature_2m_min[i])}°</small><span class="mm">${p>=0.5?p.toFixed(0)+" mm":""}</span></div>`}).join("");
    $("hgrid").innerHTML=[["cloud","Durum",tx],["thermo","Sıcaklık",c.temperature_2m+"°C"],["wind","Rüzgâr ("+wl+")",w+" km/s"],["wind","Rüzgâr yönü",wdArrow(c.wind_direction_10m)+" "+wdTxt(c.wind_direction_10m)],["drop","Nem","%"+c.relative_humidity_2m]].map(x=>`<div class="st"><span class="k">${ic(x[0])}${x[1]}</span><span class="v">${x[2]}</span></div>`).join("");
    chart();frost();spray();irr();verdict();wdays();
  }catch(e){$("hc2").textContent="Hava verisi alınamadı";$("hmm").textContent="İnternet bağlantınızı kontrol edin.";$("hd").textContent="—"}
  try{const s=await soilP;if(tok!=goTok)return;
    if(s.error)$("soil").innerHTML=`<div class="empty">${esc(s.error)}<br><br><button class="pri" onclick="go()">Tekrar dene</button></div>`;else{
      const p=s.phh2o,pc=p==null?0:Math.max(0,Math.min(100,(p-4)/5*100)),pt=p==null?"":p<6.5?"Asidik":p<=7.5?"Nötr, çoğu bitki için iyi":"Bazik (kireçli)";
      $("soil").innerHTML=`<div class="stats"><div class="st"><span class="k">${ic("soil")}Toprak asitliği (pH)</span><span class="v">${p??"—"}</span><span class="sub">${pt}</span></div><div class="st"><span class="k">${ic("soil")}Kil oranı</span><span class="v">${s.clay!=null?"%"+s.clay:"—"}</span></div><div class="st"><span class="k">${ic("soil")}Organik madde</span><span class="v">${s.soc!=null?s.soc+" g/kg":"—"}</span></div></div><div class="card" style="margin-top:14px"><b>pH ölçeği</b><div class="ph"><i class="a"></i><i class="n"></i><i class="b"></i><u style="left:${pc}%"></u></div><div class="pl"><span>pH 4 asidik</span><span>nötr</span><span>pH 9 bazik</span></div></div>`}
  }catch(e){if(tok==goTok)$("soil").innerHTML=`<div class="empty">Toprak verisi alınamadı (${esc(e.name||"hata")}).<br><br><button class="pri" onclick="go()">Tekrar dene</button></div>`}
}
function frost(){const m=Math.min(...W.daily.temperature_2m_min.slice(0,3));
  V.f=m<=0?["bad","Tehlike",`Don var. Önümüzdeki 3 gece en düşük ${m}°C. Bitkileri koruyun.`]:m<=3?["warn","Dikkat",`Gece ${m}°C'ye düşecek. Don riski var.`]:["ok","Uygun",`Don beklenmiyor (en düşük ${m}°C).`];
  $("frost").innerHTML=rule("Don",V.f)}
function spray(){
  const H=W.hourly,now=W.current.time.slice(0,13)+":00";let i0=H.time.findIndex(x=>x>=now);if(i0<0)i0=0;const hrs=[];
  for(let i=i0;i<i0+36&&i<H.time.length;i++)hrs.push({t:H.time[i],ok:H.wind_speed_10m[i]<=15&&(H.precipitation_probability[i]??0)<30&&H.precipitation[i]==0&&H.temperature_2m[i]>=5&&H.temperature_2m[i]<=30});
  $("strip").innerHTML=hrs.map(x=>`<i class="${x.ok?"ok":"bad"}" title="${x.t.slice(11,16)}"></i>`).join("");
  $("tk").innerHTML=[0,6,12,18,24,30].filter(i=>hrs[i]).map(i=>`<span>${hrs[i].t.slice(11,13)}:00</span>`).join("");
  let s=-1,b=null;for(let i=0;i<=hrs.length;i++){if(i<hrs.length&&hrs[i].ok){if(s<0)s=i}else{if(s>=0&&i-s>=3){b=[s,i-1];break}s=-1}}
  V.s=hrs[0]&&hrs[0].ok?["ok","Uygun","Şu an ilaç atmak için uygun."]:b?["warn","Bekleyin",`En yakın uygun zaman: ${dayLbl(hrs[b[0]].t)} saat ${hrs[b[0]].t.slice(11,16)}.`]:["bad","Uygun değil","36 saat içinde ilaç atmak için uygun zaman yok."];
  $("best").innerHTML=rule("İlaçlama",V.s);spw()}
function setCrop(i){KC=i;ls("hm_crop",i);drawCrops();irr();verdict()}
function drawCrops(){$("crops").innerHTML=CROPS.map((c,i)=>`<button class="chip${i==KC?" on":""}" onclick="setCrop(${i})">${c[0]}</button>`).join("")}
function irr(){if(!W)return;const kc=CROPS[KC][1];let et=0,rain=0;
  for(let i=0;i<7;i++){et+=(W.daily.et0_fao_evapotranspiration[i]||0)*kc;rain+=W.daily.precipitation_sum[i]||0}
  const n=Math.max(0,et-rain),mx=Math.max(et,rain,1);
  V.i=n<=2?["ok","Uygun","Bu hafta yağmur suyu yeter, sulama gerekmez."]:["warn","Dikkat",`Bu hafta sulama gerekebilir: dekara yaklaşık ${n.toFixed(0)} ton su.`];
  $("irr").innerHTML=`<div class="bl"><span>${CROPS[KC][0]}: 7 günlük su ihtiyacı</span><b>${et.toFixed(0)} mm</b></div><div class="bar"><i style="width:${et/mx*100}%"></i></div><div class="bl"><span>Beklenen yağmur</span><b>${rain.toFixed(0)} mm</b></div><div class="bar r"><i style="width:${rain/mx*100}%"></i></div><div style="margin-top:18px">${rule("Sulama",V.i)}</div>`}
/* ===== ÇKS geri sayımı (Bugünün kontrolleri) ===== */
// Yeni dönem duyurulunca bu listeye bir satır ekleyin. Tarihler YYYY-AA-GG, bitiş günü dahildir.
const CKS_DONEMLER=[
  {ad:"2027 üretim yılı",bas:"2026-09-01",bit:"2026-12-31"}
];
const CKS_YAKIN_BASLANGIC=30; // başlamasına bu kadar gün veya daha az kalınca YEŞİL
const CKS_YAKIN_BITIS=5;      // bitmesine bu kadar gün veya daha az kalınca KIRMIZI
const CKS_GUN=s=>{const p=s.split("-");return Date.UTC(+p[0],+p[1]-1,+p[2])/864e5};
const CKS_TARIH=g=>new Date(g*864e5).toLocaleDateString("tr-TR",{day:"numeric",month:"long",year:"numeric",timeZone:"UTC"});
function cksSatir(){
  const n=new Date(),t=Date.UTC(n.getFullYear(),n.getMonth(),n.getDate())/864e5,
    link=` <a href="#cks">ÇKS föyünü hazırla</a>`;
  const akt=CKS_DONEMLER.find(d=>t>=CKS_GUN(d.bas)&&t<=CKS_GUN(d.bit));
  if(akt){const k=CKS_GUN(akt.bit)-t,son=CKS_TARIH(CKS_GUN(akt.bit));
    if(k==0)return ["bad","Bugün son gün",`${akt.ad} ÇKS başvurusunun son günü (${son}). Başvurunuzu ertelemeyin.`+link];
    if(k<=CKS_YAKIN_BITIS)return ["bad","Acil",`${akt.ad} ÇKS başvurusu için son tarihe <b>${k} gün</b> kaldı (${son}).`+link];
    return ["ok","Başvuru açık",`${akt.ad} ÇKS başvurusu için son tarihe <b>${k} gün</b> kaldı (${son}).`+link]}
  const gel=CKS_DONEMLER.filter(d=>CKS_GUN(d.bas)>t).sort((a,b)=>CKS_GUN(a.bas)-CKS_GUN(b.bas))[0];
  if(gel){const k=CKS_GUN(gel.bas)-t,yk=k<=CKS_YAKIN_BASLANGIC;
    return ["warn",yk?"Yakında":"Bekleniyor",`${gel.ad} ÇKS başvurusunun başlamasına <b>${k} gün</b> var (${CKS_TARIH(CKS_GUN(gel.bas))}).`+link]}
  if(n.getMonth()>=8)return ["warn","Tarihi kontrol edin","ÇKS başvuruları genellikle 1 Eylül'de başlar. Bu dönemin tarihleri uygulamaya henüz eklenmedi; Bakanlık duyurusunu kontrol edin."+link];
  const y=n.getFullYear(),k=Date.UTC(y,8,1)/864e5-t,yk=k<=CKS_YAKIN_BASLANGIC;
  return ["warn",yk?"Yakında":"Bekleniyor",`Yeni ÇKS dönemi henüz duyurulmadı. Başvurular geçmiş yıllarda 1 Eylül'de başladı; tahmini başlangıca <b>${k} gün</b> var (${CKS_TARIH(Date.UTC(y,8,1)/864e5)}). Resmî duyuruyu takip edin.`+link]}

 function verdict(){$("verdict").innerHTML=[["Don",V.f,"snow"],["İlaçlama",V.s,"ilac"],["Sulama",V.i,"drop"],["ÇKS",cksSatir(),"doc"]].filter(x=>x[1]).map(x=>vrow(x[0],x[1],x[2])).join("")}
function hasat(){const a=$("d1").value,n=parseInt($("d2").value);if(!a||isNaN(n)){$("hres").innerHTML=rule("Hasat",["warn","Eksik","İlaç tarihini ve bekleme süresini girin."]);return}
  const d=new Date(a+"T12:00:00");d.setDate(d.getDate()+n);let m=rule("Hasat",["ok","Hesaplandı","En erken güvenli hasat günü: <b>"+d.toLocaleDateString("tr-TR",{day:"numeric",month:"long",year:"numeric",weekday:"long"})+"</b>"]);
  const p=$("d3").value;if(p)m+=`<div style="height:12px"></div>`+(new Date(p+"T12:00:00")<d?rule("Planınız",["bad","Erken","Düşündüğünüz hasat günü erken. Ürün kalıntı yüzünden geri dönebilir."]):rule("Planınız",["ok","Güvenli","Düşündüğünüz hasat günü güvenli."]));$("hres").innerHTML=m}
const resCls=r=>!r?"":/uygun|temiz|güvenli/i.test(r)?"ok":/risk|yüksek|geri/i.test(r)?"bad":"warn";
async function draw(){let d;try{const res=await fetch("/api/state");
  if(!res.ok){$("hmRecords").hidden=true;$("hmGuest").hidden=false;$("rows").replaceChildren();$("cards").replaceChildren();return}
  d=await res.json();$("hmRecords").hidden=false;$("hmGuest").hidden=true}catch(e){return}
  $("cards").innerHTML=CARDS.map(([k,l,n])=>`<div class="kpi"><label for="k_${k}">${l}</label><input id="k_${k}" placeholder="Değer girin" value="${esc(d.stats[k])}" onchange="saveStat('${k}',this.value)"><span class="sub">${n}</span></div>`).join("");
  $("rows").innerHTML=d.recs.map(r=>`<article class="rec"><div class="rec-h"><div><b>${esc(r.district)||"—"}</b><small>${esc(r.product)}</small></div>${r.residue?`<span class="pill ${resCls(r.residue)}">${esc(r.residue)}</span>`:""}</div><dl><div><dt>Baskın risk</dt><dd>${esc(r.risk)||"—"}</dd></div><div><dt>İlaç tavsiyesi</dt><dd>${esc(r.advice)||"—"}</dd></div></dl><button class="danger" onclick="del(${r.id})">Sil</button></article>`).join("");
  $("empty").style.display=d.recs.length?"none":"block"}
async function saveStat(k,v){if(!(await post("/api/stat",{k,v})).ok)return toast("Kaydedilemedi. Oturumu kontrol edin.");toast("Kaydedildi")}
async function del(id){if(!confirm("Bu kaydı silmek istiyor musunuz?"))return;if(!(await post("/api/del",{id})).ok)return toast("Kayıt silinemedi.");draw();toast("Kayıt silindi")}
async function add(){const r={};F.forEach(([k])=>r[k]=$("f_"+k).value.trim());r.residue=$("f_residue").value;
  if(!r.district&&!r.product){toast("Önce ilçe veya ürün yazın");$("f_district").focus();return}
  if(!(await post("/api/rec",r)).ok)return toast("Kaydedilemedi. Oturumu kontrol edin.");F.forEach(([k])=>$("f_"+k).value="");$("addbox").open=false;draw();toast("Kayıt eklendi")}
$("city").innerHTML=Object.keys(CITIES).map(k=>`<option>${k}</option>`).join("");$("city").onchange=()=>{coord=null;go()};
$("form").innerHTML=F.map(([k,l,p])=>`<label class="fld"><span>${l}</span><input id="f_${k}" placeholder="${p}"></label>`).join("")+`<label class="fld"><span>Kalıntı durumu</span><select id="f_residue">${RES.map(x=>`<option>${x}</option>`).join("")}</select></label>`;
$("src").innerHTML=SRC.map(([a,u,d])=>`<a href="${u}" target="_blank" rel="noopener"><span><b>${a}</b><small>${d}</small></span>${ic("ext")}</a>`).join("");
(function(){let s="";for(let i=0;i<16;i++){s+=`<i class="pol" style="left:${(Math.random()*100).toFixed(1)}%;animation-duration:${(16+Math.random()*16).toFixed(1)}s;animation-delay:${(-Math.random()*30).toFixed(1)}s;transform:scale(${(.6+Math.random()*.9).toFixed(2)})"></i>`}$("bgfx").insertAdjacentHTML("beforeend",s)})();
/* ===== Akıllı karar sihirbazı (4 adım) ===== */
const KZ_BEL=[["Yaprakta leke, kabarcık veya delik",-15],["Beyaz/gri küf veya toz tabaka",-20],["Belirtiler bitkiden bitkiye yayılıyor",-15],["Yaprak kenarları kuruyor/yanıyor",15],["Gün ortasında solup akşam toparlıyor",20],["Tüm tarlada aynı anda görülüyor",15]];
const KZ_STEPS=["Konum","Teşhis","İlaç","Karne"];
const KZ_YOG=[["seyrek","Seyrek"],["orta","Orta"],["yogun","Sık"]];
const KZ={kat:null};
function kzFresh(){Object.assign(KZ,{step:1,k1:null,iklim:null,tesh:null,leaf:null,etk:null,sem:[],kareler:[],sonuc:null,doz:{ad:"",doz:"",fiyat:"",bek:"",yog:"orta"},onay:false,busy:false,karne:null,eklendi:false})}
kzFresh();
async function kzApi(path,body){const r=await fetch(path,{method:body?"POST":"GET",body:body?JSON.stringify(body):undefined});let j={};try{j=await r.json()}catch(e){}
  if(!r.ok)throw new Error(j.detail||("Sunucu hatası "+r.status));return j}
function kzImg(file,max){max=max||1400;return new Promise((res,rej)=>{const u=URL.createObjectURL(file),im=new Image();
  im.onload=()=>{const k=Math.min(1,max/Math.max(im.width,im.height)),c=document.createElement("canvas");c.width=Math.round(im.width*k);c.height=Math.round(im.height*k);
    c.getContext("2d").drawImage(im,0,0,c.width,c.height);URL.revokeObjectURL(u);const d=c.toDataURL("image/jpeg",.85);res({url:d,b64:d.split(",")[1]})};
  im.onerror=()=>{URL.revokeObjectURL(u);rej(new Error("Fotoğraf okunamadı"))};im.src=u})}
async function kzInit(){
  try{
    KZ.kat=await kzApi("/api/v1/katalog");
  }catch(e){
    KZ.kat={ilceler:[{il:"Kütahya",ilce:"Kütahya"},{il:"Burdur",ilce:"Burdur"},{il:"Bucak",ilce:"Bucak"},{il:"Kastamonu",ilce:"Kastamonu"},{il:"Manisa",ilce:"Manisa"},{il:"Gaziantep",ilce:"Gaziantep"},{il:"Trabzon",ilce:"Trabzon"}],urunler:[{kod:"seker_pancari",ad:"Şeker Pancarı"},{kod:"kiraz",ad:"Kiraz"},{kod:"uzum_bagi",ad:"Üzüm Bağı"},{kod:"pancar",ad:"Pancar"},{kod:"findik",ad:"Fındık"},{kod:"fistik",ad:"Fıstık"},{kod:"bucak_salebi",ad:"Bucak Salebi"},{kod:"cay",ad:"Çay"}]};
  }
  kzDraw();
}
function kzTo(n){KZ.step=n;kzDraw();scrollTo(0,0)}
function kzDraw(){
  $("kzs").innerHTML=KZ_STEPS.map((a,i)=>`<li class="${KZ.step==i+1?"on":KZ.step>i+1?"done":""}">${i+1}. ${a}</li>`).join("");
  $("kzback").innerHTML=KZ.step>1&&KZ.step<4?`<button class="ghost" style="margin-bottom:12px" onclick="kzTo(KZ.step-1)">← Geri</button>`:"";
  [kzS1,kzS2,kzS3,kzS4][KZ.step-1]()}
const kzBox=(t,x)=>rule(t,x);
/* --- Adım 1 --- */
function kzS1(){const k=KZ.kat;
  $("kz").innerHTML=`<div class="card"><div class="grid3">
  <label class="fld"><span>İlçe / bölge</span><select id="kz_il">${k.ilceler.map((i,n)=>`<option value="${n}">${esc(i.il==i.ilce?i.ilce:i.il+" / "+i.ilce)}</option>`).join("")}</select></label>
  <label class="fld"><span>Ürün</span><select id="kz_ur">${k.urunler.map(u=>`<option value="${esc(u.kod)}">${esc(u.ad)}</option>`).join("")}</select></label>
  <label class="fld"><span>Toplam arazi (dekar)</span><input id="kz_dk" type="number" min="1" inputmode="decimal" value="${KZ.k1?KZ.k1.dekar:50}"></label></div>
  <button class="pri" id="kz_b1" onclick="kzIklim()">Hava ve stres durumunu getir</button><div id="kz_r1" style="margin-top:16px"></div></div>`;
  if(KZ.k1){$("kz_il").value=KZ.k1.idx;$("kz_ur").value=KZ.k1.urun}
  if(KZ.iklim)kzShowIklim()}
async function kzIklim(){const k=KZ.kat,idx=+$("kz_il").value,il=k.ilceler[idx],urun=$("kz_ur").value,dekar=parseFloat($("kz_dk").value);
  if(!(dekar>0)){toast("Dekar sıfırdan büyük olmalı");return}
  const b=$("kz_b1");b.disabled=true;b.textContent="Veriler alınıyor…";$("kz_r1").innerHTML="";
  try{const r=await kzApi("/api/v1/konum/iklim",{il:il.il,ilce:il.ilce,urun,toplam_dekar:dekar});
    KZ.k1={idx,urun,dekar,urunAd:(k.urunler.find(u=>u.kod==urun)||{}).ad||urun};KZ.iklim=r;KZ.tesh=null;KZ.sonuc=null;kzShowIklim()}
  catch(e){$("kz_r1").innerHTML=kzBox("Hata",["bad","",esc(e.message)])}
  b.disabled=false;b.textContent="Hava ve stres durumunu getir"}
function kzShowIklim(){const r=KZ.iklim,i=r.iklim,rk=i.abiyotik_stres_riski,cls=rk=="yuksek"?"bad":rk=="orta"?"warn":"ok",lbl={yuksek:"Yüksek",orta:"Orta",dusuk:"Düşük"}[rk]||rk;
  const st=[["Kaynak",r.gecmis_kaynak],["Gün sayısı",i.gun_sayisi],["Toplam yağış",i.toplam_yagis_mm+" mm"],["Ort. sıcaklık",i.ort_sicaklik_c+"°C"],["Ort. en yüksek",i.ort_maks_sicaklik_c+"°C"],["Kuraklık işareti",i.kuraklik_isareti?"Var":"Yok"],["Aşırı sıcak",i.asiri_sicak_isareti?"Var":"Yok"],["Anlık rüzgâr",r.anlik_ruzgar_kmh!=null?r.anlik_ruzgar_kmh+" km/sa":"—"],["Rüzgâr yönü",r.anlik_ruzgar_yon_derece!=null?wdTxt(r.anlik_ruzgar_yon_derece):"—"],["Anlık sıcaklık",r.anlik_sicaklik_c!=null?r.anlik_sicaklik_c+"°C":"—"]];
  $("kz_r1").innerHTML=kzBox("Abiyotik stres riski",[cls,lbl,`Son ${i.gun_sayisi} günün yağış ve sıcaklığına göre ön değerlendirme.`])
   +(r.ruzgar_uyarisi?`<div style="height:10px"></div>`+kzBox("Rüzgâr",["warn","Dikkat","Şu an rüzgâr yüksek; ilaçlamayı ertelemeniz önerilir."]):"")
   +`<div class="stats" style="margin-top:12px">${st.map(x=>`<div class="st"><span class="k">${esc(x[0])}</span><span class="v" style="font-size:1.2rem">${esc(x[1])}</span></div>`).join("")}</div>
   <button class="pri" style="margin-top:14px" onclick="kzTo(2)">Devam: yaprak teşhisi →</button>`}
/* --- Adım 2 --- */
function kzS2(){
  $("kz").innerHTML=`<div class="card"><h3 class="sec" style="margin-top:0">Yaprak fotoğrafı</h3>
  <label class="up" id="kz_up_leaf" for="kz_f1">${KZ.leaf?`<img src="${KZ.leaf.url}" alt="Yaprak">`:"📷 Fotoğraf çek veya yükle"}</label>
  <input id="kz_f1" type="file" accept="image/*" capture="environment" hidden onchange="kzFoto(this,'leaf')">
  <p class="sub" style="margin-bottom:8px">Gördüğünüz belirtileri işaretleyin:</p>
  ${KZ_BEL.map((b,i)=>`<label class="kzchk"><input type="checkbox" ${KZ.sem.includes(i)?"checked":""} onchange="kzSem(${i})">${esc(b[0])}</label>`).join("")}
  <button class="pri" id="kz_b2" style="margin-top:12px" onclick="kzTeshis()" ${KZ.leaf?"":"disabled"}>Teşhis et</button><div id="kz_r2" style="margin-top:16px"></div></div>`;
  if(KZ.tesh)kzShowTesh()}
async function kzFoto(inp,key){const f=inp.files&&inp.files[0];if(!f)return;
  try{const im=await kzImg(f);KZ[key]=im;$("kz_up_"+key).innerHTML=`<img src="${im.url}" alt="Fotoğraf">`;
    if(key=="leaf"){KZ.tesh=null;$("kz_r2").innerHTML="";$("kz_b2").disabled=false}else{$("kz_b3o").disabled=false}}
  catch(e){toast(e.message)}}
function kzSem(i){KZ.sem=KZ.sem.includes(i)?KZ.sem.filter(x=>x!=i):[...KZ.sem,i];KZ.tesh=null;$("kz_r2").innerHTML=""}
async function kzTeshis(){const b=$("kz_b2");b.disabled=true;b.textContent="Analiz ediliyor…";const r=KZ.iklim,ik=r.iklim;let res;
  try{const j=await kzApi("/api/v1/teshis/yaprak",{image_base64:KZ.leaf.b64,mime:"image/jpeg",il:r.il,ilce:r.ilce,urun:r.urun,iklim:ik,belirtiler:KZ.sem.map(i=>KZ_BEL[i][0])});
    const tur=j.tur=="biyotik"?"Biyotik":j.tur=="abiyotik"?"Abiyotik":"Belirsiz";
    res={tur,biyotik:j.biyotik_olasilik,abiyotik:100-j.biyotik_olasilik,kaynak:"ai",adaylar:j.adaylar||[],aciklama:j.aciklama||"",uzmana:j.uzmana_danis,uyari:j.uyari||""}}
  catch(e){const rk=ik.abiyotik_stres_riski,taban=rk=="yuksek"?60:rk=="orta"?45:30,ab=Math.min(95,Math.max(5,taban+KZ.sem.reduce((t,i)=>t+KZ_BEL[i][1],0)));
    res={tur:ab>=50?"Abiyotik":"Biyotik",biyotik:100-ab,abiyotik:ab,kaynak:"sim",adaylar:[],aciklama:"",note:e.message}}
  KZ.tesh=res;kzShowTesh();b.disabled=false;b.textContent="Teşhis et"}
function kzShowTesh(){const t=KZ.tesh,ab=t.tur=="Abiyotik",be=t.tur=="Biyotik";
  const bars=[["Biyotik (hastalık)",t.biyotik,"#b3281e"],["Abiyotik (stres)",t.abiyotik,"#b26a00"]].map(x=>`<div class="bl"><span>${x[0]}</span><b>%${x[1]}</b></div><div class="kzbar"><i style="width:${x[1]}%;background:${x[2]}"></i></div>`).join("");
  $("kz_r2").innerHTML=(t.kaynak=="sim"?kzBox("Simülasyon",["warn","Yapay zekâ yok",`Fotoğraf analizi yapılamadı (${esc(t.note)}). Sonuç yalnızca işaretlediğiniz belirtilere ve iklim riskine dayanır.`])+`<div style="height:10px"></div>`:"")
   +kzBox(ab?"Susuzluk / sıcak stresi olasılığı yüksek":be?"Hastalık (biyotik) olasılığı yüksek":"Net bir sonuç çıkmadı",[ab||!be?"warn":"bad",t.tur,esc(t.aciklama)||"Ön değerlendirmedir."])
   +bars
   +(t.adaylar.length?`<p class="sub">Olası nedenler:</p><ul style="margin:4px 0 10px 18px;padding:0">${t.adaylar.map(a=>`<li><b>${esc(a.ad)}</b> (%${a.guven})${a.gozlenen_belirtiler.length?" — "+esc(a.gozlenen_belirtiler.join(", ")):""}</li>`).join("")}</ul>`:"")
   +(t.kaynak=="ai"&&t.uzmana?kzBox("Uzmana danışın",["warn","Öneri","Sonuç net değil; ilaçlamadan önce bir ziraat mühendisine danışın."])+`<div style="height:10px"></div>`:"")
   +(ab?kzBox("Sulama",["ok","İpucu","Bu tablo ilaçtan çok sulama/gölgeleme ile düzelebilir. İlaç atmadan önce sulamayı kontrol edin."])+`<div style="height:10px"></div>`:"")
   +(t.uyari?`<p class="sub">${esc(t.uyari)}</p>`:"")
   +`<button class="pri" style="margin-top:12px" onclick="kzTo(3)">Devam: ilaç etiketi →</button>`}
/* --- Adım 3 --- */
function kzS3(){const d=KZ.doz;
  $("kz").innerHTML=`<div class="card"><h3 class="sec" style="margin-top:0">İlaç kutusu etiketi</h3>
  <label class="up" id="kz_up_etk" for="kz_f2">${KZ.etk?`<img src="${KZ.etk.url}" alt="Etiket">`:"📦 Etiket fotoğrafı yükle"}</label>
  <input id="kz_f2" type="file" accept="image/*" capture="environment" hidden onchange="kzFoto(this,'etk')">
  <button class="ghost" id="kz_b3o" style="margin-bottom:12px" onclick="kzOcr()" ${KZ.etk?"":"disabled"}>🔎 Etiketi oku (yapay zekâ)</button><div id="kz_r3o" style="margin-bottom:12px"></div>
  <div class="grid2">
  <label class="fld"><span>İlaç adı</span><input id="kz_ad" value="${esc(d.ad)}" oninput="KZ.doz.ad=this.value"></label>
  <label class="fld"><span>100 L suya doz (ml)</span><input id="kz_dz" type="number" inputmode="decimal" value="${esc(d.doz)}" oninput="KZ.doz.doz=this.value;kzDirty()"></label>
  <label class="fld"><span>İlaç fiyatı (TL/L)</span><input id="kz_fy" type="number" inputmode="decimal" value="${esc(d.fiyat)}" oninput="KZ.doz.fiyat=this.value;kzDirty()"></label>
  <label class="fld"><span>Bekleme süresi (gün)</span><input id="kz_bk" type="number" inputmode="numeric" value="${esc(d.bek)}" oninput="KZ.doz.bek=this.value"></label>
  <label class="fld"><span>Yaprak yoğunluğu</span><select id="kz_yg" onchange="KZ.doz.yog=this.value;kzDirty()">${KZ_YOG.map(y=>`<option value="${y[0]}" ${d.yog==y[0]?"selected":""}>${y[1]}</option>`).join("")}</select></label></div>
  <label class="kzchk warnbox" id="kz_onb"><input type="checkbox" id="kz_on" ${KZ.onay?"checked":""} onchange="KZ.onay=this.checked;kzDirty()"><b>⚠️ Kritik güvenlik onayı: Okunan doz ve bekleme süresini ilaç kutusu etiketiyle karşılaştırdım, doğrudur.</b></label></div>
  <div class="card"><h3 class="sec" style="margin-top:0">Hastalıklı parselleri işaretle</h3>
  <div class="pg" id="kz_pg">${Array.from({length:100},(_,i)=>`<button type="button" id="kz_g${i}" class="${KZ.kareler.includes(i)?"on":""}" aria-label="Kare ${i}" onclick="kzTog(${i})">${i}</button>`).join("")}</div>
  <div class="bl"><b id="kz_pc"></b><span><button class="ghost" style="min-height:40px;padding:6px 12px" onclick="kzKare(1)">Tümü</button> <button class="ghost" style="min-height:40px;padding:6px 12px" onclick="kzKare(0)">Temizle</button></span></div>
  <p class="sub" style="margin-bottom:12px">🔴 Hastalıklı alan · 🟩 Sağlıklı alan</p>
  <button class="pri" id="kz_b3" onclick="kzHesapla()" disabled>🧮 Karışımı hesapla</button><p class="sub" id="kz_hint" style="margin-top:8px"></p><div id="kz_r3" style="margin-top:16px"></div></div>`;
  kzCheck();if(KZ.sonuc)kzShowDoz()}
function kzTog(i){KZ.kareler=KZ.kareler.includes(i)?KZ.kareler.filter(x=>x!=i):[...KZ.kareler,i].sort((a,b)=>a-b);$("kz_g"+i).classList.toggle("on");kzDirty()}
function kzKare(all){KZ.kareler=all?Array.from({length:100},(_,i)=>i):[];for(let i=0;i<100;i++)$("kz_g"+i).classList.toggle("on",!!all);kzDirty()}
function kzDirty(){KZ.sonuc=null;const r=$("kz_r3");if(r)r.innerHTML="";kzCheck()}
function kzCheck(){const d=KZ.doz,ok=KZ.onay&&KZ.kareler.length>0&&+d.doz>0&&+d.fiyat>0&&!KZ.busy;
  $("kz_b3").disabled=!ok;$("kz_pc").textContent=`Seçili: ${KZ.kareler.length}/100 kare`;
  $("kz_onb").classList.toggle("okbox",KZ.onay);
  $("kz_hint").textContent=!KZ.onay?"Hesaplama için güvenlik onayı kutusunu işaretleyin.":!KZ.kareler.length?"En az bir kare işaretleyin.":!(+d.doz>0&&+d.fiyat>0)?"İlaç dozunu ve fiyatını girin.":""}
async function kzOcr(){const b=$("kz_b3o");b.disabled=true;b.textContent="Okunuyor…";$("kz_r3o").innerHTML="";
  try{const j=await kzApi("/api/v1/ocr/etiket",{image_base64:KZ.etk.b64,mime:"image/jpeg"});
    if(j.ilac_adi){KZ.doz.ad=j.ilac_adi;$("kz_ad").value=j.ilac_adi}
    if(j.yuz_litre_doz_ml!=null){KZ.doz.doz=String(j.yuz_litre_doz_ml);$("kz_dz").value=j.yuz_litre_doz_ml}
    if(j.bekleme_gun!=null){KZ.doz.bek=String(j.bekleme_gun);$("kz_bk").value=j.bekleme_gun}
    kzDirty();$("kz_r3o").innerHTML=kzBox("Etiket okundu",["warn","Kontrol edin",esc(j.notlar||"")+" Okunan değerleri kutudaki etiketle karşılaştırın."])}
  catch(e){$("kz_r3o").innerHTML=kzBox("Etiket okunamadı",["bad","Elle girin",esc(e.message)])}
  b.disabled=false;b.textContent="🔎 Etiketi oku (yapay zekâ)"}
async function kzHesapla(){const d=KZ.doz,r=KZ.iklim;KZ.busy=true;kzCheck();$("kz_b3").textContent="Hesaplanıyor…";
  try{const body={urun:KZ.k1.urun,toplam_dekar:KZ.k1.dekar,secili_kareler:KZ.kareler,yuz_litre_doz_ml:+d.doz,yaprak_yogunlugu:d.yog,etiket_onaylandi:KZ.onay,ilac_fiyat_tl_litre:+d.fiyat};
    if(r.anlik_ruzgar_kmh!=null)body.ruzgar_hizi_kmh=r.anlik_ruzgar_kmh;
    KZ.sonuc=await kzApi("/api/v1/dozaj/hesapla",body);kzShowDoz()}
  catch(e){KZ.sonuc=null;$("kz_r3").innerHTML=kzBox("Hesaplanamadı",["bad","Hata",esc(e.message)])}
  KZ.busy=false;$("kz_b3").textContent="🧮 Karışımı hesapla";kzCheck()}
const kzN=(v,n)=>v==null?"—":(Math.round(v*Math.pow(10,n||0))/Math.pow(10,n||0)).toLocaleString("tr-TR");
function kzShowDoz(){const s=KZ.sonuc;
  $("kz_r3").innerHTML=`<h3 class="sec" style="margin-top:0">Depo karışımı</h3><div class="stats">
  <div class="st"><span class="k">${ic("drop")}Su</span><span class="v">${kzN(s.su_litre,1)} L</span></div>
  <div class="st"><span class="k">${ic("ilac")}İlaç</span><span class="v">${kzN(s.ilac_ml,0)} ml</span></div></div>
  <div class="stats" style="margin-top:12px">
  <div class="st"><span class="k">Önlenen ilaç</span><span class="v" style="font-size:1.3rem">${kzN(s.onlenen_ilac_ml,0)} ml</span></div>
  <div class="st"><span class="k">Önlenen su</span><span class="v" style="font-size:1.3rem">${kzN(s.onlenen_su_litre,1)} L</span></div>
  <div class="st"><span class="k">Önlenen israf</span><span class="v" style="font-size:1.3rem">%${kzN(s.onlenen_israf_yuzde,1)}</span></div>
  <div class="st"><span class="k">Tasarruf</span><span class="v" style="font-size:1.3rem">${s.tasarruf_tl!=null?kzN(s.tasarruf_tl,0)+" TL":"—"}</span></div></div>
  ${s.uyarilar.map(u=>`<div style="margin-top:10px">${kzBox("Uyarı",["warn","Dikkat",esc(u)])}</div>`).join("")}
  <p class="sub" style="margin-top:10px">${esc(s.varsayim_notu)}</p>
  <button class="pri" style="margin-top:12px" onclick="kzOnayla()">Onayla: karneyi oluştur →</button>`}
function kzOnayla(){const now=new Date(),bek=+KZ.doz.bek||14,h=new Date(now.getTime()+bek*864e5),tr=d=>d.toLocaleDateString("tr-TR");
  KZ.karne={id:"KRN-"+now.getTime().toString(36).toUpperCase(),tarih:tr(now),hasat:tr(h),bek,sonuc:KZ.sonuc};KZ.eklendi=false;kzTo(4)}
/* --- Adım 4 --- */
const kzAscii=s=>String(s).normalize("NFD").replace(/[\u0300-\u036f]/g,"").replace(/ı/g,"i");
function kzS4(){const k=KZ.karne,r=KZ.iklim,d=KZ.doz,s=k.sonuc,t=KZ.tesh||{tur:"—"},u=KZ.k1;
  const qv=kzAscii(JSON.stringify({id:k.id,ilce:r.ilce,urun:u.urunAd,ilac:d.ad||"Belirtilmedi",uygulama:k.tarih,guvenli_hasat:k.hasat,kare:KZ.kareler.length}));
  let qr;try{const q=qrcode(0,"M");q.addData(qv);q.make();qr=q.createSvgTag(4,2)}catch(e){qr=`<p class="sub">QR kütüphanesi yüklenemedi (internet gerekir). Karne verisi: ${esc(qv)}</p>`}
  const rows=[["İlçe / ürün",`${r.ilce} · ${u.urunAd}`],["Arazi",`${u.dekar} dekar`],["Teşhis",t.tur],["İlaç",d.ad||"Belirtilmedi"],["Uygulanan alan",`${KZ.kareler.length} / 100 parsel karesi`],["Karışım",`${kzN(s.su_litre,1)} L su + ${kzN(s.ilac_ml,0)} ml ilaç`],["Uygulama tarihi",k.tarih],["Bekleme süresi",`${k.bek} gün`]];
  $("kz").innerHTML=`<div class="card" id="kz_karne" style="border:2px solid var(--brand)"><div style="text-align:center"><b style="color:var(--brand)">GÜVENLİ ÜRETİM VE KALINTI KARNESİ</b><div class="sub">${esc(k.id)}</div></div>
  <div class="qr" style="margin:12px 0">${qr}</div>
  <dl class="kzrows" style="margin:0">${rows.map(x=>`<div><dt>${esc(x[0])}</dt><dd>${esc(x[1])}</dd></div>`).join("")}</dl>
  <div style="margin-top:14px">${kzBox("Güvenli hasat tarihi: "+esc(k.hasat),["ok","Hazır","Bekleme süresi dolmadan hasat etmeyin."])}</div>
  <p class="sub" style="text-align:center;margin-top:10px">Önizleme belgesidir; yasal kayıt yerine geçmez.</p></div>
  <div class="kzbtns" style="display:grid;gap:10px;margin-top:14px"><button class="pri" onclick="print()">🖨️ Yazdır / kaydet</button>
  <button class="ghost" id="kz_tk" onclick="kzTakip()" ${KZ.eklendi?"disabled":""}>📋 Takip tablosuna ekle</button>
  <button class="ghost" onclick="kzFresh();kzDraw();scrollTo(0,0)">↺ Yeni uygulama</button></div>`}
async function kzTakip(){const k=KZ.karne,s=k.sonuc,t=KZ.tesh||{tur:"—"};if(KZ.eklendi)return;KZ.eklendi=true;$("kz_tk").disabled=true;
  try{const r=await post("/api/rec",{district:KZ.iklim.ilce,product:KZ.k1.urunAd,risk:t.tur,advice:`${KZ.doz.ad||"İlaç"}: ${kzN(s.su_litre,1)} L su + ${kzN(s.ilac_ml,0)} ml (${k.id})`,residue:"Bekleme süresinde"});
    if(!r.ok)throw 0;toast("Takip tablosuna eklendi");draw()}
  catch(e){KZ.eklendi=false;$("kz_tk").disabled=false;toast("Takip için giriş yapın ve tekrar deneyin.")}}
let bgTry=0;
async function bg(){try{const r=await(await fetch("/api/bg")).json();
  if(r.ok){document.documentElement.style.setProperty("--bgimg",`url(/bg.jpg?v=${r.v})`);$("credit").textContent=r.credit||"";return}}catch(e){}
  if(++bgTry<12)setTimeout(bg,4000)}
bg();drawCrops();verdict();draw();go();kzInit();if(ls("hm_tour")!="1")tourStart();
</script>
<script>
(function(){var b=document.body,bt=$("burger");
function tog(o){b.classList.toggle("menu-open",o);bt.setAttribute("aria-label",o?"Menüyü kapat":"Menüyü aç")}
bt.onclick=function(){tog(!b.classList.contains("menu-open"))};
$("scrim").onclick=function(){tog(false)};
$("nav").addEventListener("click",function(e){if(e.target.closest("a"))tog(false)});
addEventListener("hashchange",function(){tog(false)});
addEventListener("keydown",function(e){if(e.key==="Escape")tog(false)});
var g=$("greet"),h=$("hl");
function u(){var hr=new Date().getHours(),w=hr<6?"İyi geceler":hr<12?"Günaydın":hr<18?"İyi günler":"İyi akşamlar";
var c=(h.textContent||"").replace("—","").split(",")[0].trim();g.textContent=w+(c?", "+c:"");
$("gdate").textContent=new Date().toLocaleDateString("tr-TR",{day:"numeric",month:"long",weekday:"long"}).toLocaleUpperCase("tr-TR")}
new MutationObserver(u).observe(h,{childList:true,characterData:true,subtree:true});u()})();
</script>
<script>(function(){try{var s=document.createElement("style");
s.textContent="html[data-lite] #bgfx{display:none!important}html[data-lite] *{animation:none!important;transition:none!important}";
document.head.appendChild(s);var set=function(on){if(on)document.documentElement.setAttribute("data-lite","1");else document.documentElement.removeAttribute("data-lite")};
var c=navigator.connection||navigator.mozConnection||navigator.webkitConnection;
var slowNet=function(){return !!(c&&(c.saveData||/(^|-)2g$/.test(c.effectiveType||"")||(c.downlink&&c.downlink<0.7)))};
var ping=function(){var t=performance.now();fetch("/api/ping",{cache:"no-store"}).then(function(r){return r.json()}).then(function(){
window.__rtt=Math.round(performance.now()-t);set(slowNet()||window.__rtt>1500)}).catch(function(){set(true)})};
set(slowNet());ping();if(c&&c.addEventListener)c.addEventListener("change",ping);
window.addEventListener("offline",function(){set(true)});window.addEventListener("online",ping)}catch(e){}})();</script>
<script>
(function(){
var CHAT=[];
function fmt(t){var s=String(t).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");s=s.replace(/\*\*(.+?)\*\*/g,"<b>$1</b>").replace(/\*(.+?)\*/g,"<i>$1</i>");return s.replace(/\n/g,"<br>")}
function add(role,text){var d=document.createElement("div");d.style.cssText="align-self:"+(role==="user"?"flex-end":"flex-start")+";max-width:85%;padding:10px 14px;border-radius:12px;white-space:pre-wrap;line-height:1.5;background:"+(role==="user"?"#1a2019":"#f2efe6")+";color:"+(role==="user"?"#fff":"#1a2019");d.innerHTML=fmt(text);var box=document.getElementById("asChat");box.appendChild(d);box.scrollTop=box.scrollHeight;return d}
async function send(){
  var i=document.getElementById("asIn"),t=i.value.trim();if(!t)return;
  i.value="";CHAT.push({role:"user",content:t});add("user",t);
  var w=add("assistant","Yazıyor…");
  try{
    var r=await fetch("/api/asistan/sohbet",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mesajlar:CHAT})});
    var j=await r.json();
    if(!r.ok||!j.yanit)throw new Error(j.error||"Yanıt alınamadı.");
    CHAT.push({role:"assistant",content:j.yanit});w.innerHTML=fmt(j.yanit);
  }catch(e){CHAT.pop();w.innerHTML=fmt(e.message||"Bir hata oluştu, tekrar deneyin.")}
}
document.getElementById("asSend").addEventListener("click",send);
document.getElementById("asIn").addEventListener("keydown",function(e){if(e.key==="Enter"&&!e.shiftKey){e.preventDefault();send()}});
})();
</script>
<script>
(function(){
<script>
(function(){
var AY=["Ocak","Şubat","Mart","Nisan","Mayıs","Haziran","Temmuz","Ağustos","Eylül","Ekim","Kasım","Aralık"];
var DON={sonbahar:"Sonbahar",ilkbahar:"İlkbahar"};
var U={
 bugday:{ad:"Buğday",ph:[6,8],kil:[15,45],su:"düşük",verim:2,ekim:{sonbahar:[10,11],ilkbahar:[2,3,4]},hasat:[6,7,8],not:"Kuraklığa dayanıklı. TMO alım garantisi var; dekar başı kâr düşük olabilir."},
 arpa:{ad:"Arpa",ph:[6,8],kil:[10,45],su:"düşük",verim:2,ekim:{sonbahar:[10,11],ilkbahar:[2,3]},hasat:[6,7],not:"Buğdaya göre daha az su ister. Dekar başı kâr düşük."},
 pancar:{ad:"Şeker pancarı",ph:[6.5,7.5],kil:[20,40],su:"yüksek",verim:3,ekim:{ilkbahar:[3,4]},hasat:[9,10,11],not:"Yüksek dekar geliri. Çok su tüketir; kota ve sözleşme gerekir."},
 patates:{ad:"Patates",ph:[5,6.5],kil:[10,35],su:"yüksek",verim:3,ekim:{ilkbahar:[3,4,5]},hasat:[7,8,9],not:"Yüksek verim, fiyat dalgalı. Geç donlara dikkat."},
 findik:{ad:"Fındık",ph:[5.5,7],kil:[15,40],su:"orta",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[2,3]},hasat:[8,9],not:"Alıcı garantili. Don ve kuraklığa hassas, ilk yıllar gelir düşük."},
 fistik:{ad:"Antep fıstığı",ph:[6.5,8],kil:null,su:"düşük",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[2,3]},hasat:[9],not:"Kuraklığa dayanıklı. Nisan donu verimi düşürebilir."},
 uzum:{ad:"Üzüm",ph:[6,8],kil:[10,40],su:"düşük",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[3,4]},hasat:[8,9,10],not:"Sofralık ve kurutmalık talebi var. Don ve fiyat riski mevcut."},
 kiraz:{ad:"Kiraz",ph:[6,7.5],kil:[15,40],su:"orta",verim:3,ekim:{sonbahar:[11,12],ilkbahar:[2,3]},hasat:[5,6,7],not:"Yüksek dekar geliri. Çiçeklenmede don riski ağır, işçilik yüksek."},
 cay:{ad:"Çay",ph:[4.5,5.5],kil:[10,35],su:"orta",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[3,4]},hasat:[5,6,7,8,9,10],not:"Garantili alıcı (ÇAYKUR). Asidik toprak ister."},
 bucakSalebi:{ad:"Bucak salebi",ph:[6,7.5],kil:null,su:"düşük",verim:1,ekim:{sonbahar:[10,11]},hasat:[5,6,7],not:"Yerel tıbbi-aromatik bitki. Pazar sınırlı, alıcı ön anlaşması önerilir."}
};
var SU={"Kütahya":["bugday","arpa","pancar","patates","kiraz","uzum"],"Manisa":["bugday","arpa","uzum","kiraz"],"Trabzon":["findik","cay"],"Gaziantep":["fistik","uzum","bugday","arpa"],"Bucak":["bugday","arpa","bucakSalebi"],"Burdur":["bugday","arpa"],"Kastamonu":["bugday","arpa","patates","pancar"]};
var sh=$("tkv_sehir"),ur=$("tkv_urun"),dt=$("tkv_tarih"),out=$("ek_sonuc");if(!sh||!ur||!dt||!out)return;
var SOIL=null,BEKLE=true,REQ=0,selAy=new Date().getMonth()+1;
function pad(n){return n<10?"0"+n:""+n}
var now=new Date();dt.value=now.getFullYear()+"-"+pad(now.getMonth()+1)+"-"+pad(now.getDate());
sh.innerHTML=Object.keys(SU).map(function(k){return "<option>"+k+"</option>"}).join("");
var gc=$("city");if(gc&&SU[gc.value])sh.value=gc.value;
function rng(a){return a.length>1?AY[Math.min.apply(null,a)-1]+"–"+AY[Math.max.apply(null,a)-1]:AY[a[0]-1]}
function mevsim(m){return m<=2||m==12?"kış":m<=5?"ilkbahar":m<=8?"yaz":"sonbahar"}
function pencere(u,m){var r=null;["sonbahar","ilkbahar"].forEach(function(d){var a=u.ekim[d];if(!a)return;
  if(a.indexOf(m)>=0)r={k:"ok",d:d};else if(!r){if(a.indexOf(m%12+1)>=0)r={k:"erken",d:d};else if(a.indexOf((m+10)%12+1)>=0)r={k:"gec",d:d}}});return r}
function toprak(u){
  if(!SOIL||SOIL.ph==null)return {k:1,t:BEKLE?"Toprak verisi yükleniyor":"Toprak verisi alınamadı"};
  var ph=SOIL.ph,kil=SOIL.kil,phIn=ph>=u.ph[0]&&ph<=u.ph[1],kilIn=!u.kil||kil==null||(kil>=u.kil[0]&&kil<=u.kil[1]);
  if(phIn&&kilIn)return {k:2,t:"Toprak uygun"};
  if(ph>=u.ph[0]-0.5&&ph<=u.ph[1]+0.5)return {k:1,t:"Toprak kısmen uygun"};
  return {k:0,t:"Toprak uygun değil"}}
function tarih(u){
  if(!dt.value)return {k:1,t:"Ekim tarihi seçin"};
  var p=pencere(u,+dt.value.slice(5,7));
  if(!p)return {k:0,t:"Tarih ekim döneminin dışında"};
  return p.k=="ok"?{k:2,t:"Tarih uygun"}:{k:1,t:"Tarih sınırda"}}
function etiketler(u){var s={"düşük":3,"orta":2,"yüksek":1}[u.su],e=[];
   if(u.su=="düşük")e.push("Az su");
  if(u.verim==3)e.push("Çok verim");
  if(s+u.verim>=5)e.push("Dengeli");
  return e.map(function(x){return '<span class="pill" style="margin:0 6px 0 0">'+x+'</span>'}).join("")}
function liste(){
  var l=SU[sh.value].map(function(k){var u=U[k],a=toprak(u),b=tarih(u);return {key:k,u:u,a:a,b:b,k:Math.min(a.k,b.k)}});
  l.sort(function(x,y){return (y.key==ur.value)-(x.key==ur.value)||y.k-x.k});
  var bilgi=SOIL&&SOIL.ph!=null?"Toprak: pH "+SOIL.ph+", kil %"+(SOIL.kil!=null?SOIL.kil:"—"):"";
  out.innerHTML='<p class="sub" style="margin-bottom:10px">'+bilgi+'</p>'+l.map(function(x){
    var c=["bad","warn","ok"][x.k],t=["Uygun değil","Kısmen uygun","Uygun"][x.k];
    return '<div class="chk '+c+'"'+(x.key==ur.value?' style="border-width:2px 2px 2px 6px;border-color:var(--c)"':'')+'>'
     +'<div class="chk-h"><b>'+x.u.ad+'</b><em>'+t+'</em>'+(x.key==ur.value?'<span class="sub">Seçtiğiniz ürün</span>':'')+'</div>'
     +'<div style="margin:6px 0">'+etiketler(x.u)+'</div>'
     +'<p class="sub">'+x.a.t+' · '+x.b.t+' · Hasat: '+rng(x.u.hasat)+'</p><p>'+x.u.not+'</p></div>'}).join("")}
function fillUrun(){ur.innerHTML=SU[sh.value].map(function(k){return '<option value="'+k+'">'+U[k].ad+'</option>'}).join("")}
function toprakGetir(){var c=CITIES[sh.value],id=++REQ;SOIL=null;BEKLE=true;liste();
  fetch("/api/soil?lat="+c[0]+"&lon="+c[1]).then(function(r){return r.json()}).then(function(j){
    if(id!==REQ)return;BEKLE=false;SOIL=j.error?null:{ph:j.phh2o,kil:j.clay};liste()
  }).catch(function(){if(id===REQ){BEKLE=false;liste()}})}
function sezon(){$("tkv_sezon").innerHTML=["ilkbahar","sonbahar"].map(function(d){
  var l=SU[sh.value].filter(function(k){return U[k].ekim[d]}).map(function(k){return '<li><b>'+U[k].ad+'</b>: '+rng(U[k].ekim[d])+'</li>'}).join("");
  return '<div class="card"><b style="font-family:var(--fh);font-size:1.15rem;font-weight:450">'+DON[d]+' ekimi / dikimi</b><ul style="margin:8px 0 0 18px;padding:0">'+(l||'<li class="sub">Bu şehirde seçili ürünlerden yok.</li>')+'</ul></div>'}).join("")}
function aylar(){$("tkv_aylar").innerHTML=AY.map(function(a,i){return '<button type="button" class="chip'+(i+1==selAy?" on":"")+'" data-m="'+(i+1)+'">'+a+'</button>'}).join("");
  var h=SU[sh.value].map(function(k){var p=pencere(U[k],selAy);if(!p)return "";var ok=p.k=="ok";
    return '<div class="chk '+(ok?"ok":"warn")+'"><div class="chk-h"><b>'+U[k].ad+'</b><em>'+(ok?DON[p.d]+" ekimi":"Sınırda")+'</em></div><p>'+(ok?U[k].not:DON[p.d]+" ekim döneminin "+(p.k=="erken"?"hemen öncesi":"hemen sonrası")+".")+'</p></div>'}).join("");
  $("tkv_ay").innerHTML='<p class="sub" style="margin-bottom:8px">'+AY[selAy-1]+' ayı · '+mevsim(selAy)+'</p>'+(h||'<div class="empty">Bu ayda ekim/dikim dönemi açık ürün yok.</div>')}
function grid(){var g=$("tkv_grid");if(!g)return;var cm=new Date().getMonth()+1,hd="<tr><th></th>"+AY.map(function(a){return "<th>"+a.slice(0,3)+"</th>"}).join("")+"</tr>";
  g.innerHTML='<table class="tkg">'+hd+SU[sh.value].map(function(k){var u=U[k];return "<tr><td>"+u.ad+"</td>"+AY.map(function(_,i){var m=i+1,c="c",t="";
    if(u.ekim.ilkbahar&&u.ekim.ilkbahar.indexOf(m)>=0){c+=" s1";t="E"}else if(u.ekim.sonbahar&&u.ekim.sonbahar.indexOf(m)>=0){c+=" s2";t="E"}else if(u.hasat.indexOf(m)>=0){c+=" h";t="H"}
    if(m==cm)c+=" now";return '<td class="'+c+'">'+t+'</td>'}).join("")+"</tr>"}).join("")+'</table>'}
function sehir(){fillUrun();toprakGetir();sezon();aylar();grid()}
sh.addEventListener("change",sehir);
ur.addEventListener("change",liste);dt.addEventListener("change",liste);
$("tkv_aylar").addEventListener("click",function(e){var b=e.target.closest("[data-m]");if(b){selAy=+b.dataset.m;aylar()}});
if(gc)gc.addEventListener("change",function(){if(SU[gc.value]){sh.value=gc.value;sehir()}});
sehir();
})();
</script>
<script>
(function(){
var K="hm_cks_session";
var BEL=["Nüfus cüzdanı / T.C. kimlik kartı","Tapu kaydı (kendi arazisi için)","Kira sözleşmesi (kiralık arazi için)","Muvafakatname (ortak / aile arazisi için)","Ada ve parsel bilgileri","Bu yıl ekilecek ürünler ve dekar bilgisi","IBAN bilgisi (destek ödemeleri için)","Varsa hayvancılık işletme tescil bilgisi"];
var MULK=["Tapu (kendi)","Kira","Muvafakat","Diğer"];
function bos(){return {ada:"",alan:"",mulk:MULK[0],urun:""}}
var S={belge:[],ad:"",ilce:"",koy:"",parsel:[bos()]};
try{var o=JSON.parse(sessionStorage.getItem(K)||"null");if(o&&typeof o=="object"){S.belge=Array.isArray(o.belge)?o.belge:[];S.ad=String(o.ad||"");S.ilce=String(o.ilce||"");S.koy=String(o.koy||"");
  if(Array.isArray(o.parsel)&&o.parsel.length)S.parsel=o.parsel.slice(0,50).map(function(p){return {ada:String(p.ada||""),alan:String(p.alan||""),mulk:MULK.indexOf(p.mulk)>=0?p.mulk:MULK[0],urun:String(p.urun||"")}})}}catch(e){}
function save(){try{sessionStorage.setItem(K,JSON.stringify(S))}catch{toast("Föy saklanamadı")}}
function belge(){var n=BEL.filter(function(_,i){return S.belge[i]}).length;
  $("cks_pr").textContent=n+" / "+BEL.length;$("cks_bar").style.width=(n/BEL.length*100)+"%";
  $("cks_bel").innerHTML=BEL.map(function(b,i){return '<label class="kzchk"><input type="checkbox" data-i="'+i+'"'+(S.belge[i]?" checked":"")+'><span>'+esc(b)+'</span></label>'}).join("")}
function tot(){var t=0;S.parsel.forEach(function(p){t+=parseFloat(p.alan)||0});
  $("cks_top").textContent=S.parsel.length+" parsel · toplam "+(Math.round(t*100)/100).toLocaleString("tr-TR")+" dekar"}
function parsel(){$("cks_parsel").innerHTML=S.parsel.map(function(p,i){
  return '<article class="rec"><div class="grid2" style="margin:0">'
  +'<label class="fld"><span>Ada / parsel</span><input data-i="'+i+'" data-f="ada" value="'+esc(p.ada)+'" placeholder="Örn. 123 / 45"></label>'
  +'<label class="fld"><span>Alan (dekar)</span><input type="number" min="0" step="0.1" inputmode="decimal" data-i="'+i+'" data-f="alan" value="'+esc(p.alan)+'"></label>'
  +'<label class="fld"><span>Mülkiyet</span><select data-i="'+i+'" data-f="mulk">'+MULK.map(function(m){return '<option'+(m==p.mulk?" selected":"")+'>'+m+'</option>'}).join("")+'</select></label>'
  +'<label class="fld"><span>Ürün</span><input data-i="'+i+'" data-f="urun" value="'+esc(p.urun)+'" placeholder="Örn. Buğday"></label></div>'
  +(S.parsel.length>1?'<button class="danger noprint" type="button" data-del="'+i+'">Parseli sil</button>':"")+'</article>'}).join("");tot()}
function head(){$("cks_ad").value=S.ad;$("cks_ilce").value=S.ilce;$("cks_koy").value=S.koy}
$("cks_bel").addEventListener("change",function(e){var i=e.target.dataset.i;if(i==null)return;S.belge[+i]=e.target.checked;save();belge()});
["ad","ilce","koy"].forEach(function(f){$("cks_"+f).addEventListener("input",function(e){S[f]=e.target.value.slice(0,80);save()})});
function alan(e){var t=e.target;if(t.dataset.f==null)return;var p=S.parsel[+t.dataset.i];if(!p)return;p[t.dataset.f]=t.value.slice(0,80);save();tot()}
$("cks_parsel").addEventListener("input",alan);$("cks_parsel").addEventListener("change",alan);
$("cks_parsel").addEventListener("click",function(e){var b=e.target.closest("[data-del]");if(!b)return;S.parsel.splice(+b.dataset.del,1);if(!S.parsel.length)S.parsel=[bos()];save();parsel()});
$("cks_add").addEventListener("click",function(){if(S.parsel.length>=50){toast("En fazla 50 parsel eklenebilir");return}S.parsel.push(bos());save();parsel()});
$("cks_clr").addEventListener("click",function(){if(!confirm("Föydeki tüm bilgileri silmek istiyor musunuz?"))return;S={belge:[],ad:"",ilce:"",koy:"",parsel:[bos()]};save();head();belge();parsel();toast("Föy temizlendi")});
addEventListener("beforeprint",function(){$("cks_pdate").textContent="Hazırlanma tarihi: "+new Date().toLocaleDateString("tr-TR",{day:"numeric",month:"long",year:"numeric"})});
head();belge();parsel();
})();
</script>
<script>
(function(){
var AY=["Ocak","Şubat","Mart","Nisan","Mayıs","Haziran","Temmuz","Ağustos","Eylül","Ekim","Kasım","Aralık"];
var DON={sonbahar:"Sonbahar",ilkbahar:"İlkbahar"};
var U={
 bugday:{ad:"Buğday",ph:[6,8],kil:[15,45],su:"düşük",verim:2,ekim:{sonbahar:[10,11],ilkbahar:[2,3,4]},hasat:[6,7,8],not:"Kuraklığa dayanıklı. TMO alım garantisi var; dekar başı kâr düşük olabilir."},
 arpa:{ad:"Arpa",ph:[6,8],kil:[10,45],su:"düşük",verim:2,ekim:{sonbahar:[10,11],ilkbahar:[2,3]},hasat:[6,7],not:"Buğdaya göre daha az su ister. Dekar başı kâr düşük."},
 pancar:{ad:"Şeker pancarı",ph:[6.5,7.5],kil:[20,40],su:"yüksek",verim:3,ekim:{ilkbahar:[3,4]},hasat:[9,10,11],not:"Yüksek dekar geliri. Çok su tüketir; kota ve sözleşme gerekir."},
 patates:{ad:"Patates",ph:[5,6.5],kil:[10,35],su:"yüksek",verim:3,ekim:{ilkbahar:[3,4,5]},hasat:[7,8,9],not:"Yüksek verim, fiyat dalgalı. Geç donlara dikkat."},
 findik:{ad:"Fındık",ph:[5.5,7],kil:[15,40],su:"orta",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[2,3]},hasat:[8,9],not:"Alıcı garantili. Don ve kuraklığa hassas, ilk yıllar gelir düşük."},
 fistik:{ad:"Antep fıstığı",ph:[6.5,8],kil:null,su:"düşük",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[2,3]},hasat:[9],not:"Kuraklığa dayanıklı. Nisan donu verimi düşürebilir."},
 uzum:{ad:"Üzüm",ph:[6,8],kil:[10,40],su:"düşük",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[3,4]},hasat:[8,9,10],not:"Sofralık ve kurutmalık talebi var. Don ve fiyat riski mevcut."},
 kiraz:{ad:"Kiraz",ph:[6,7.5],kil:[15,40],su:"orta",verim:3,ekim:{sonbahar:[11,12],ilkbahar:[2,3]},hasat:[5,6,7],not:"Yüksek dekar geliri. Çiçeklenmede don riski ağır, işçilik yüksek."},
 cay:{ad:"Çay",ph:[4.5,5.5],kil:[10,35],su:"orta",verim:2,ekim:{sonbahar:[11,12],ilkbahar:[3,4]},hasat:[5,6,7,8,9,10],not:"Garantili alıcı (ÇAYKUR). Asidik toprak ister."},
 bucakSalebi:{ad:"Bucak salebi",ph:[6,7.5],kil:null,su:"düşük",verim:1,ekim:{sonbahar:[10,11]},hasat:[5,6,7],not:"Yerel tıbbi-aromatik bitki. Pazar sınırlı, alıcı ön anlaşması önerilir."}
};
var SU={"Kütahya":["bugday","arpa","pancar","patates","kiraz","uzum"],"Manisa":["bugday","arpa","uzum","kiraz"],"Trabzon":["findik","cay"],"Gaziantep":["fistik","uzum","bugday","arpa"],"Bucak":["bugday","arpa","bucakSalebi"],"Burdur":["bugday","arpa"],"Kastamonu":["bugday","arpa","patates","pancar"]};
var sh=$("tkv_sehir"),ur=$("tkv_urun"),dt=$("tkv_tarih"),out=$("ek_sonuc");if(!sh||!ur||!dt||!out)return;
var SOIL=null,BEKLE=true,REQ=0,selAy=new Date().getMonth()+1;
function pad(n){return n<10?"0"+n:""+n}
var now=new Date();dt.value=now.getFullYear()+"-"+pad(now.getMonth()+1)+"-"+pad(now.getDate());
sh.innerHTML=Object.keys(SU).map(function(k){return "<option>"+k+"</option>"}).join("");
var gc=$("city");if(gc&&SU[gc.value])sh.value=gc.value;
function rng(a){return a.length>1?AY[Math.min.apply(null,a)-1]+"–"+AY[Math.max.apply(null,a)-1]:AY[a[0]-1]}
function mevsim(m){return m<=2||m==12?"kış":m<=5?"ilkbahar":m<=8?"yaz":"sonbahar"}
function pencere(u,m){var r=null;["sonbahar","ilkbahar"].forEach(function(d){var a=u.ekim[d];if(!a)return;
  if(a.indexOf(m)>=0)r={k:"ok",d:d};else if(!r){if(a.indexOf(m%12+1)>=0)r={k:"erken",d:d};else if(a.indexOf((m+10)%12+1)>=0)r={k:"gec",d:d}}});return r}
function toprak(u){
  if(!SOIL||SOIL.ph==null)return {k:1,t:BEKLE?"Toprak verisi yükleniyor":"Toprak verisi alınamadı"};
  var ph=SOIL.ph,kil=SOIL.kil,phIn=ph>=u.ph[0]&&ph<=u.ph[1],kilIn=!u.kil||kil==null||(kil>=u.kil[0]&&kil<=u.kil[1]);
  if(phIn&&kilIn)return {k:2,t:"Toprak uygun"};
  if(ph>=u.ph[0]-0.5&&ph<=u.ph[1]+0.5)return {k:1,t:"Toprak kısmen uygun"};
  return {k:0,t:"Toprak uygun değil"}}
function tarih(u){
  if(!dt.value)return {k:1,t:"Ekim tarihi seçin"};
  var p=pencere(u,+dt.value.slice(5,7));
  if(!p)return {k:0,t:"Tarih ekim döneminin dışında"};
  return p.k=="ok"?{k:2,t:"Tarih uygun"}:{k:1,t:"Tarih sınırda"}}
function etiketler(u){var s={"düşük":3,"orta":2,"yüksek":1}[u.su],e=[];
  if(u.su=="düşük")e.push("Az su");
  if(u.verim==3)e.push("Çok verim");
  if(s+u.verim>=5)e.push("Dengeli");
  return e.map(function(x){return '<span class="pill" style="margin:0 6px 0 0">'+x+'</span>'}).join("")}
function liste(){
  var l=SU[sh.value].map(function(k){var u=U[k],a=toprak(u),b=tarih(u);return {key:k,u:u,a:a,b:b,k:Math.min(a.k,b.k)}});
  l.sort(function(x,y){return (y.key==ur.value)-(x.key==ur.value)||y.k-x.k});
  var bilgi=SOIL&&SOIL.ph!=null?"Toprak: pH "+SOIL.ph+", kil %"+(SOIL.kil!=null?SOIL.kil:"—"):"";
  out.innerHTML='<p class="sub" style="margin-bottom:10px">'+bilgi+'</p>'+l.map(function(x){
    var c=["bad","warn","ok"][x.k],t=["Uygun değil","Kısmen uygun","Uygun"][x.k];
    return '<div class="chk '+c+'"'+(x.key==ur.value?' style="border-width:2px 2px 2px 6px;border-color:var(--c)"':'')+'>'
     +'<div class="chk-h"><b>'+x.u.ad+'</b><em>'+t+'</em>'+(x.key==ur.value?'<span class="sub">Seçtiğiniz ürün</span>':'')+'</div>'
     +'<div style="margin:6px 0">'+etiketler(x.u)+'</div>'
     +'<p class="sub">'+x.a.t+' · '+x.b.t+' · Hasat: '+rng(x.u.hasat)+'</p><p>'+x.u.not+'</p></div>'}).join("")}
function fillUrun(){ur.innerHTML=SU[sh.value].map(function(k){return '<option value="'+k+'">'+U[k].ad+'</option>'}).join("")}
function toprakGetir(){var c=CITIES[sh.value],id=++REQ;SOIL=null;BEKLE=true;liste();
  fetch("/api/soil?lat="+c[0]+"&lon="+c[1]).then(function(r){return r.json()}).then(function(j){
    if(id!==REQ)return;BEKLE=false;SOIL=j.error?null:{ph:j.phh2o,kil:j.clay};liste()
  }).catch(function(){if(id===REQ){BEKLE=false;liste()}})}
function sezon(){$("tkv_sezon").innerHTML=["ilkbahar","sonbahar"].map(function(d){
  var l=SU[sh.value].filter(function(k){return U[k].ekim[d]}).map(function(k){return '<li><b>'+U[k].ad+'</b>: '+rng(U[k].ekim[d])+'</li>'}).join("");
  return '<div class="card"><b style="font-family:var(--fh);font-size:1.15rem;font-weight:450">'+DON[d]+' ekimi / dikimi</b><ul style="margin:8px 0 0 18px;padding:0">'+(l||'<li class="sub">Bu şehirde seçili ürünlerden yok.</li>')+'</ul></div>'}).join("")}
function aylar(){$("tkv_aylar").innerHTML=AY.map(function(a,i){return '<button type="button" class="chip'+(i+1==selAy?" on":"")+'" data-m="'+(i+1)+'">'+a+'</button>'}).join("");
  var h=SU[sh.value].map(function(k){var p=pencere(U[k],selAy);if(!p)return "";var ok=p.k=="ok";
    return '<div class="chk '+(ok?"ok":"warn")+'"><div class="chk-h"><b>'+U[k].ad+'</b><em>'+(ok?DON[p.d]+" ekimi":"Sınırda")+'</em></div><p>'+(ok?U[k].not:DON[p.d]+" ekim döneminin "+(p.k=="erken"?"hemen öncesi":"hemen sonrası")+".")+'</p></div>'}).join("");
  $("tkv_ay").innerHTML='<p class="sub" style="margin-bottom:8px">'+AY[selAy-1]+' ayı · '+mevsim(selAy)+'</p>'+(h||'<div class="empty">Bu ayda ekim/dikim dönemi açık ürün yok.</div>')}
function grid(){var g=$("tkv_grid");if(!g)return;var cm=new Date().getMonth()+1,hd="<tr><th></th>"+AY.map(function(a){return "<th>"+a.slice(0,3)+"</th>"}).join("")+"</tr>";
  g.innerHTML='<table class="tkg">'+hd+SU[sh.value].map(function(k){var u=U[k];return "<tr><td>"+u.ad+"</td>"+AY.map(function(_,i){var m=i+1,c="c",t="";
    if(u.ekim.ilkbahar&&u.ekim.ilkbahar.indexOf(m)>=0){c+=" s1";t="E"}else if(u.ekim.sonbahar&&u.ekim.sonbahar.indexOf(m)>=0){c+=" s2";t="E"}else if(u.hasat.indexOf(m)>=0){c+=" h";t="H"}
    if(m==cm)c+=" now";return '<td class="'+c+'">'+t+'</td>'}).join("")+"</tr>"}).join("")+'</table>'}
function sehir(){fillUrun();toprakGetir();sezon();aylar();grid()}
sh.addEventListener("change",sehir);
ur.addEventListener("change",liste);dt.addEventListener("change",liste);
$("tkv_aylar").addEventListener("click",function(e){var b=e.target.closest("[data-m]");if(b){selAy=+b.dataset.m;aylar()}});
if(gc)gc.addEventListener("change",function(){if(SU[gc.value]){sh.value=gc.value;sehir()}});
sehir();
})();
</script>
 
 </body></html>"""

PAGE_B = PAGE.encode("utf-8")

# =====================================================================
# v5 — Rekolte tahmini, sensör altyapısı, sulama kararı (FAO-56 + sensör),
# biyolojik süreç kayıtları, parti izlenebilirliği (SHA-256 zincirli defter)
# ve karar destek özeti. Mevcut uç noktalara dokunmaz; /api/v1/... altına ekler.
# Gerçek ölçüm, simülasyon ve tahmin kaynakları alan "kaynak" ile ayrılır.
# =====================================================================
import random as _random

_V5_LOCK = threading.Lock()

with conn() as _c5:
    _c5.execute("CREATE TABLE IF NOT EXISTS sensor_devices(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, field_id INTEGER NOT NULL, external_id TEXT UNIQUE, name TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL)")
    _c5.execute("CREATE TABLE IF NOT EXISTS sensor_readings(id INTEGER PRIMARY KEY AUTOINCREMENT, device_id INTEGER NOT NULL, user_id INTEGER NOT NULL, field_id INTEGER NOT NULL, ts TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL)")
    _c5.execute("CREATE INDEX IF NOT EXISTS ix_sr_dev ON sensor_readings(device_id, metric, ts)")
    _c5.execute("CREATE INDEX IF NOT EXISTS ix_sr_field ON sensor_readings(user_id, field_id, metric)")
    _c5.execute("CREATE TABLE IF NOT EXISTS sensor_thresholds(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, field_id INTEGER NOT NULL, metric TEXT NOT NULL, min_val REAL, max_val REAL, UNIQUE(user_id, field_id, metric))")
    _c5.execute("CREATE TABLE IF NOT EXISTS sensor_alerts(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, field_id INTEGER NOT NULL, device_id INTEGER, metric TEXT NOT NULL, value REAL NOT NULL, message TEXT NOT NULL, ts TEXT NOT NULL, source TEXT NOT NULL)")
    _c5.execute("CREATE TABLE IF NOT EXISTS bio_events(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, field_id INTEGER NOT NULL, tarih TEXT NOT NULL, tur TEXT NOT NULL, detay TEXT, miktar REAL, birim TEXT, sonuc TEXT, created_at TEXT NOT NULL)")
    _c5.execute("CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, batch_code TEXT, payload TEXT NOT NULL, created_at TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL)")
    _c5.execute("CREATE INDEX IF NOT EXISTS ix_ledger_user ON ledger(user_id, id)")
    _c5.execute("CREATE INDEX IF NOT EXISTS ix_ledger_batch ON ledger(batch_code)")

# ---------- ortak yardımcılar ----------
def _qv(q, name):
    v = q.get(name) if isinstance(q, dict) else None
    return v[0] if v else None

def _int_in(v, name, default, lo, hi):
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        raise ExtErr(422, "%s tam sayı olmalı." % name)
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ExtErr(422, "%s tam sayı olmalı." % name)
    if not lo <= n <= hi:
        raise ExtErr(422, "%s %d–%d aralığında olmalı." % (name, lo, hi))
    return n

def _optnum(b, name):
    v = b.get(name)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ExtErr(422, "%s sayı olmalı." % name)
    return float(v)

def _tarih(v):
    s = str(v or datetime.now(timezone.utc).date().isoformat())[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        raise ExtErr(422, "Tarih YYYY-AA-GG biçiminde olmalı.")
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise ExtErr(422, "Geçersiz tarih: " + s)
    return s

def _own_field(u, fid):
    try:
        fid = int(fid)
    except (TypeError, ValueError):
        raise ExtErr(400, "field_id tam sayı olmalı.")
    with conn() as c:
        r = c.execute("SELECT * FROM fields WHERE id = ? AND user_id = ?", (fid, u["id"])).fetchone()
    if not r:
        raise ExtErr(404, "Tarla bulunamadı.")
    return dict(r)

def _own_device(u, did):
    try:
        did = int(did)
    except (TypeError, ValueError):
        raise ExtErr(400, "device_id tam sayı olmalı.")
    with conn() as c:
        r = c.execute("SELECT * FROM sensor_devices WHERE id = ? AND user_id = ?", (did, u["id"])).fetchone()
    if not r:
        raise ExtErr(404, "Cihaz bulunamadı.")
    return dict(r)

def _yas_saat(ts):
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - d).total_seconds() / 3600.0

# =====================================================================
# 1) SENSÖR ALTYAPISI (IoT)
# Kaynak türleri: gercek_cihaz (API ile gönderilen), mqtt (abonelikten), simulasyon (test)
# =====================================================================
SENSOR_METRICS = {
    "toprak_nem":      {"ad": "Toprak nemi",     "birim": "%",     "lo": 0,  "hi": 100},
    "toprak_sicaklik": {"ad": "Toprak sıcaklığı", "birim": "°C",   "lo": -20, "hi": 70},
    "hava_sicaklik":   {"ad": "Hava sıcaklığı",  "birim": "°C",    "lo": -40, "hi": 60},
    "hava_nem":        {"ad": "Hava nemi",       "birim": "%",     "lo": 0,  "hi": 100},
    "toprak_ph":       {"ad": "Toprak pH",       "birim": "pH",    "lo": 2,  "hi": 12},
    "toprak_ec":       {"ad": "Toprak EC",       "birim": "dS/m",  "lo": 0,  "hi": 20},
}
# Genel başlangıç eşikleri (ZİRAİ KURAL DEĞİLDİR; tarla bazında /api/v1/sensor/esik ile değiştirilir).
SENSOR_ESIK_VARSAYILAN = {
    "toprak_nem": (20.0, None), "toprak_sicaklik": (None, 35.0), "hava_sicaklik": (0.0, 40.0),
    "toprak_ph": (5.5, 8.0), "toprak_ec": (None, 4.0),
}

_MQTT = {"durum": "kapalı", "neden": "MQTT_HOST ortam değişkeni tanımlı değil"}

def _esik(uid, fid, metric):
    with conn() as c:
        r = c.execute("SELECT min_val, max_val FROM sensor_thresholds WHERE user_id=? AND field_id=? AND metric=?",
                      (uid, fid, metric)).fetchone()
    if r:
        return r["min_val"], r["max_val"]
    return SENSOR_ESIK_VARSAYILAN.get(metric, (None, None))

def _alarm(metric, v, lo, hi):
    ad, b = SENSOR_METRICS[metric]["ad"], SENSOR_METRICS[metric]["birim"]
    if lo is not None and v < lo:
        return "%s %.2f %s: alt eşiğin (%s) altında." % (ad, v, b, lo)
    if hi is not None and v > hi:
        return "%s %.2f %s: üst eşiğin (%s) üstünde." % (ad, v, b, hi)
    return None

def _ingest(device, readings, source, ts_default=None):
    """Ölçümleri doğrular, kaydeder, eşik aşımlarında uyarı üretir."""
    if not isinstance(readings, list) or not readings:
        raise ExtErr(422, "readings: en az bir ölçüm listesi gerekli.")
    if len(readings) > 1000:
        raise ExtErr(413, "En fazla 1000 ölçüm gönderilebilir.")
    now = _now()
    rows, alerts, rejected, esik_cache = [], [], [], {}
    for i, r in enumerate(readings):
        try:
            if not isinstance(r, dict):
                raise ValueError("satır nesne değil")
            metric = str(r.get("metric", ""))
            if metric not in SENSOR_METRICS:
                raise ValueError("bilinmeyen metrik")
            v = r.get("value")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError("değer sayı değil")
            sp = SENSOR_METRICS[metric]
            if not (sp["lo"] <= v <= sp["hi"]):
                raise ValueError("değer fiziksel aralık dışında")
            ts = str(r.get("ts") or ts_default or now)[:40]
        except ValueError as e:
            rejected.append({"index": i, "neden": str(e)})
            continue
        fv = float(v)
        rows.append((device["id"], device["user_id"], device["field_id"], ts, metric, fv, source, now))
        if metric not in esik_cache:
            esik_cache[metric] = _esik(device["user_id"], device["field_id"], metric)
        msg = _alarm(metric, fv, *esik_cache[metric])
        if msg:
            alerts.append((device["user_id"], device["field_id"], device["id"], metric, fv, msg, ts, source))
    with _V5_LOCK, conn() as c:
        c.executemany("INSERT INTO sensor_readings(device_id,user_id,field_id,ts,metric,value,source,created_at) VALUES(?,?,?,?,?,?,?,?)", rows)
        c.executemany("INSERT INTO sensor_alerts(user_id,field_id,device_id,metric,value,message,ts,source) VALUES(?,?,?,?,?,?,?,?)", alerts)
    return {"kabul_edilen": len(rows), "reddedilen": rejected, "uyari_sayisi": len(alerts), "kaynak": source}

def _mqtt_ingest(ext, data):
    with conn() as c:
        d = c.execute("SELECT * FROM sensor_devices WHERE external_id = ?", (ext,)).fetchone()
    if d is None:
        print("[MQTT] bilinmeyen external_id:", ext[:60])
        return
    _ingest(dict(d), data, "mqtt")

def _mqtt_connect(host):
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        _MQTT.update(durum="hata", neden="paho-mqtt kurulu değil (pip install paho-mqtt)")
        return

    def on_message(client, userdata, msg):
        try:
            parts = msg.topic.split("/")
            if len(parts) != 3 or parts[0] != "tarlavizyon" or parts[1] != "olcum":
                return
            data = json.loads(msg.payload.decode("utf-8"))
            _mqtt_ingest(parts[2], data if isinstance(data, list) else [data])
        except Exception as e:
            print("[MQTT] ileti işlenemedi:", type(e).__name__, str(e)[:150])

    try:
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        except AttributeError:
            client = mqtt.Client()
        client.on_message = on_message
        if os.getenv("MQTT_USER"):
            client.username_pw_set(os.getenv("MQTT_USER"), os.getenv("MQTT_PASSWORD", ""))
        client.connect(host, int(os.getenv("MQTT_PORT", "1883")), 30)
        client.subscribe("tarlavizyon/olcum/#")
        client.loop_start()
        _MQTT.update(durum="dinliyor", neden=None, host=host)
    except Exception as e:
        _MQTT.update(durum="hata", neden="MQTT bağlantısı kurulamadı: %s" % type(e).__name__)

def mqtt_start():
    host = os.getenv("MQTT_HOST")
    if host:
        threading.Thread(target=_mqtt_connect, args=(host,), daemon=True).start()

def _sensor_durum():
    return {"metrikler": {k: {"ad": v["ad"], "birim": v["birim"]} for k, v in SENSOR_METRICS.items()},
            "mqtt": dict(_MQTT),
            "mqtt_konu": "tarlavizyon/olcum/<cihaz_external_id>  (içerik: ölçüm nesnesi veya listesi)",
            "kaynak_turleri": {
                "gercek_cihaz": "Kullanıcının kaydettiği cihazın API ile gönderdiği ölçüm",
                "mqtt": "MQTT aboneliğinden gelen ölçüm",
                "simulasyon": "Test amaçlı YAPAY veri; gerçek sensör ölçümü DEĞİLDİR"}}

def _device_create(u, b):
    f = _own_field(u, b.get("field_id"))
    name = str(b.get("name", "")).strip()[:80]
    kind = str(b.get("kind", "")).strip()[:40]
    if not name or not kind:
        raise ExtErr(422, "Cihaz adı ve türü (kind) gerekli.")
    ext = str(b.get("external_id") or "").strip() or None
    if ext and not re.match(r"^[A-Za-z0-9_-]{3,60}$", ext):
        raise ExtErr(422, "external_id yalnızca harf, rakam, - ve _ içerebilir (3–60 karakter).")
    with conn() as c:
        try:
            cur = c.execute("INSERT INTO sensor_devices(user_id,field_id,external_id,name,kind,source,created_at) VALUES(?,?,?,?,?,?,?)",
                            (u["id"], f["id"], ext, name, kind, "gercek_cihaz", _now()))
        except sqlite3.IntegrityError:
            raise ExtErr(409, "Bu external_id zaten kayıtlı.")
    return {"id": cur.lastrowid, "kaynak": "gercek_cihaz", "external_id": ext,
            "not": "Kaynak, kullanıcı beyanına dayanır. MQTT için external_id'yi konuya yazın."}

def _devices(u, q):
    f = _own_field(u, _qv(q, "field_id"))
    with conn() as c:
        rows = [dict(r) for r in c.execute("SELECT id,name,kind,source,external_id,created_at FROM sensor_devices WHERE user_id=? AND field_id=? ORDER BY id", (u["id"], f["id"]))]
    return {"field_id": f["id"], "cihazlar": rows}

def _okuma_api(u, b):
    dev = _own_device(u, b.get("device_id"))
    if dev["source"] == "simulasyon":
        raise ExtErr(422, "Simülasyon cihazına gerçek ölçüm yazılamaz.")
    readings = b.get("readings")
    if readings is None and "metric" in b:
        readings = [{"metric": b.get("metric"), "value": b.get("value"), "ts": b.get("ts")}]
    if not isinstance(readings, list):
        raise ExtErr(422, "readings liste olmalı (veya tek ölçüm için metric/value).")
    return _ingest(dev, readings, "gercek_cihaz")

def _okumalar(u, q):
    dev = _own_device(u, _qv(q, "device_id"))
    metric = _qv(q, "metric")
    limit = _int_in(_qv(q, "limit"), "limit", 200, 1, 1000)
    sql = "SELECT ts, metric, value, source FROM sensor_readings WHERE device_id=? AND user_id=?"
    args = [dev["id"], u["id"]]
    if metric:
        sql += " AND metric=?"; args.append(metric)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"; args.append(limit)
    with conn() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    rows.reverse()
    return {"cihaz": {"id": dev["id"], "ad": dev["name"], "kaynak": dev["source"]},
            "olcumler": rows, "not": "Her satırdaki 'source' alanı ölçümün kaynağını gösterir."}

def _uyarilar(u, q):
    f = _own_field(u, _qv(q, "field_id"))
    limit = _int_in(_qv(q, "limit"), "limit", 50, 1, 500)
    with conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM sensor_alerts WHERE user_id=? AND field_id=? ORDER BY id DESC LIMIT ?", (u["id"], f["id"], limit))]
    return {"field_id": f["id"], "uyarilar": rows}

def _esik_kaydet(u, b):
    f = _own_field(u, b.get("field_id"))
    metric = str(b.get("metric", ""))
    if metric not in SENSOR_METRICS:
        raise ExtErr(422, "Bilinmeyen metrik. Seçenekler: " + ", ".join(SENSOR_METRICS))
    lo, hi = _optnum(b, "min"), _optnum(b, "max")
    if lo is None and hi is None:
        raise ExtErr(422, "En az bir sınır (min veya max) gerekli.")
    if lo is not None and hi is not None and lo > hi:
        raise ExtErr(422, "min, max değerinden büyük olamaz.")
    with conn() as c:
        c.execute("INSERT INTO sensor_thresholds(user_id,field_id,metric,min_val,max_val) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(user_id,field_id,metric) DO UPDATE SET min_val=excluded.min_val, max_val=excluded.max_val",
                  (u["id"], f["id"], metric, lo, hi))
    return {"ok": True, "metric": metric, "min": lo, "max": hi}

def _simulasyon(u, b):
    """TEST AMAÇLI yapay veri. Her çağrıda önceki simülasyon verisini değiştirir."""
    f = _own_field(u, b.get("field_id"))
    saat = _int_in(b.get("saat"), "saat", 48, 1, 160)
    with conn() as c:
        r = c.execute("SELECT * FROM sensor_devices WHERE user_id=? AND field_id=? AND source='simulasyon'", (u["id"], f["id"])).fetchone()
        if r is None:
            cur = c.execute("INSERT INTO sensor_devices(user_id,field_id,external_id,name,kind,source,created_at) VALUES(?,?,?,?,?,?,?)",
                            (u["id"], f["id"], None, "[SİMÜLASYON] " + f["name"], "simulasyon", "simulasyon", _now()))
            dev = {"id": cur.lastrowid, "user_id": u["id"], "field_id": f["id"], "kind": "simulasyon"}
        else:
            dev = dict(r)
            c.execute("DELETE FROM sensor_readings WHERE device_id=?", (dev["id"],))
            c.execute("DELETE FROM sensor_alerts WHERE device_id=?", (dev["id"],))
    rnd = _random.Random(f["id"] * 7919 + saat)
    base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    readings = []
    for h in range(saat, 0, -1):
        t = (base - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gunduz = math.sin(2 * math.pi * ((h % 24) - 8) / 24.0)
        readings += [
            {"metric": "hava_sicaklik", "value": round(18 + 8 * gunduz + rnd.gauss(0, 0.6), 2), "ts": t},
            {"metric": "toprak_sicaklik", "value": round(17 + 5 * gunduz + rnd.gauss(0, 0.4), 2), "ts": t},
            {"metric": "toprak_nem", "value": round(min(100, max(0, 28 - 0.12 * h + rnd.gauss(0, 0.8))), 2), "ts": t},
            {"metric": "hava_nem", "value": round(min(100, max(0, 55 - 10 * gunduz + rnd.gauss(0, 2))), 2), "ts": t},
            {"metric": "toprak_ph", "value": round(6.8 + rnd.gauss(0, 0.03), 2), "ts": t},
            {"metric": "toprak_ec", "value": round(1.2 + rnd.gauss(0, 0.05), 2), "ts": t},
        ]
    res = _ingest(dev, readings, "simulasyon")
    return dict(res, device_id=dev["id"], uyari="SİMÜLASYON verisidir; gerçek sensör ölçümü değildir.")

def _son_olcum(uid, fid, metric):
    with conn() as c:
        r = c.execute("SELECT ts, value, source FROM sensor_readings WHERE user_id=? AND field_id=? AND metric=? ORDER BY ts DESC, id DESC LIMIT 1",
                      (uid, fid, metric)).fetchone()
    return dict(r) if r else None

# =====================================================================
# 2) REKOLTE TAHMİNİ (prototip, eğitilmiş model DEĞİL)
# Ya = Ym × f_NDVI × (1 − Ky × (1 − ETa/ETm))
# =====================================================================
# (ad, potansiyel verim kg/da [VARSAYIM — kalibre edilmeli], Ky [FAO-33], not)
REKOLTE = {
    "bugday":        ("Buğday (kışlık)", 550.0, 1.00, "Ky: FAO-33 kışlık buğday"),
    "misir":         ("Mısır", 1100.0, 1.25, "Ky: FAO-33 mısır"),
    "pamuk":         ("Pamuk", 400.0, 0.85, "Ky: FAO-33 pamuk"),
    "aycicegi":      ("Ayçiçeği", 250.0, 0.95, "Ky: FAO-33 ayçiçeği"),
    "patates":       ("Patates", 2800.0, 1.10, "Ky: FAO-33 patates"),
    "seker_pancari": ("Şeker pancarı", 6000.0, 0.85, "Ky: FAO-33 şeker pancarı (0,80–0,90 aralığının ortası)"),
}

def _wx_gecmis(lat, lon, gun=30):
    from urllib.parse import urlencode
    url = "https://api.open-meteo.com/v1/forecast?" + urlencode({
        "latitude": lat, "longitude": lon, "daily": "et0_fao_evapotranspiration,precipitation_sum",
        "past_days": gun, "forecast_days": 1, "timezone": "auto"})
    d = http_json(url, timeout=30, retries=2).get("daily") or {}
    et0 = [_num(x) for x in (d.get("et0_fao_evapotranspiration") or [])]
    pr = [_num(x) for x in (d.get("precipitation_sum") or [])]
    # Liste: geçmiş N gün + bugün + yarın. Son iki kayıt (bugün, yarın) dışarıda bırakılır.
    return et0[:-2][-gun:], pr[:-2][-gun:]

def _su_dengesi(et0, pr, kc, sulama_mm=0.0, taw=100.0):
    """Günlük basit kök bölgesi deposu (FAO-56 ruhunda, Ks yerine depo sınırı):
    depo taw (mm, varsayım) ile dolu başlar; günlük girdi = 0,8 × yağış + sulamanın payı.
    ETa_gün = min(ETc_gün, depo). ETa/ETm = Σ ETa / Σ ETc. Yaklaşıktır; saha ölçümüyle doğrulanmalı."""
    pairs = [(e, p or 0.0) for e, p in zip(et0, pr) if e is not None]
    if len(pairs) < 7:
        return None
    n = len(pairs)
    kc_gun = [e * kc for e, _ in pairs]
    etc = sum(kc_gun)
    if etc <= 0:
        return None
    depo, eta, peff = taw, 0.0, 0.0
    for (e, p), etc_g in zip(pairs, kc_gun):
        girdi = 0.8 * p + sulama_mm / n
        peff += 0.8 * p
        depo = min(taw, depo + girdi)
        ea = min(etc_g, depo)
        depo -= ea
        eta += ea
    oran = min(1.0, eta / etc)
    return {"gun_sayisi": n, "etc_mm": round(etc, 1), "eta_mm": round(eta, 1), "peff_mm": round(peff, 1),
            "sulama_mm": round(sulama_mm, 1), "depo_mm": taw, "oran": round(oran, 3)}

def _ndvi_girdi(b):
    s = b.get("ndvi_serisi")
    if s is None:
        return None
    if not isinstance(s, list) or len(s) > 200:
        raise ExtErr(422, "ndvi_serisi en fazla 200 öğeli bir liste olmalı.")
    out = []
    for x in s:
        v = x.get("ndvi") if isinstance(x, dict) else x
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (-1 <= v <= 1):
            raise ExtErr(422, "NDVI değerleri -1 ile 1 arasında sayı olmalı.")
        out.append(float(v))
    return out

def rekolte_tahmin(u, b):
    kaynak = {}
    if b.get("field_id") is not None:
        f = _own_field(u, b["field_id"])
        lat, lon, tarla = f["lat"], f["lon"], f["name"]
        urun = b.get("urun") or f["crop"]
    else:
        try:
            lat, lon = float(b["lat"]), float(b["lon"])
        except (KeyError, TypeError, ValueError):
            raise ExtErr(422, "field_id veya lat+lon gerekli.")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ExtErr(422, "Koordinatlar geçerli aralıkta değil.")
        urun, tarla = b.get("urun"), None
    if not isinstance(urun, str) or urun not in REKOLTE:
        raise ExtErr(422, "Bu ürün için rekolte modeli yok. Seçenekler: " + ", ".join(sorted(REKOLTE)))
    dekar = _numf(b, "dekar", 0.1, 100000, True, False)
    sulama_mm = _optnum(b, "sulama_mm") or 0.0
    if sulama_mm < 0:
        raise ExtErr(422, "sulama_mm negatif olamaz.")
    ad, ym, ky, _ = REKOLTE[urun]
    kc = KC_FAO56[urun][1]  # sezon ortası Kc (FAO-56 Tablo 12)

    try:
        et0, pr = _wx_gecmis(lat, lon, 30)
        su = _su_dengesi(et0, pr, kc, sulama_mm)
        kaynak["iklim_30g"] = "Open-Meteo (FAO-56 ET0, günlük yağış)" if su else "yetersiz gün sayısı"
    except (URLError, TimeoutError, OSError, ValueError) as e:
        su = None
        kaynak["iklim_30g"] = "alınamadı (%s)" % type(e).__name__
    if su is None:
        raise ExtErr(503, "İklim verisi alınamadığı için tahmin üretilmedi. (%s)" % kaynak["iklim_30g"])

    ndvi = _ndvi_girdi(b)
    if ndvi is not None:
        kaynak["ndvi"] = "kullanıcı girdisi"
    else:
        try:
            r = ndvi_request({"lat": lat, "lon": lon, "radius_m": 150, "days": 90, "source": b.get("ndvi_kaynak", "auto")})
            if r.get("ok") is False:
                ndvi = []; kaynak["ndvi"] = "veri yok: " + str(r.get("reason"))[:160]
            else:
                ndvi = [x["ndvi_mean"] for x in r.get("series", [])] or ([r["ndvi_mean"]] if r.get("ndvi_mean") is not None else [])
                kaynak["ndvi"] = r.get("source")
        except ExtErr as e:
            ndvi = []; kaynak["ndvi"] = "alınamadı: " + e.msg[:160]
        except (URLError, TimeoutError, OSError) as e:
            ndvi = []; kaynak["ndvi"] = "alınamadı: " + type(e).__name__

    n = len(ndvi)
    nf = None if n == 0 else min(1.0, max(0.3, (max(ndvi) - 0.25) / 0.5))   # sezgisel NDVI faktörü
    suf = min(1.0, max(0.0, 1 - ky * (1 - su["oran"])))
    ya = ym * (nf if nf is not None else 1.0) * suf
    hw = 0.30 + (0.15 if nf is None else 0.0) + (0.10 if 0 < n < 3 else 0.0)   # göreli belirsizlik
    seviye = "yeterli" if n >= 3 else ("kısmi" if n > 0 else "yetersiz")
    lo_, hi_ = round(max(0.0, ya * (1 - hw)), 1), round(ya * (1 + hw), 1)

    harita = None
    if b.get("ndvi_haritasi") is True:
        try:
            poly, bbox, wm, hm = parse_polygon({"lat": lat, "lon": lon, "radius_m": 150})
            harita = cdse_ndvi_map(poly, bbox, wm, hm)
        except ExtErr as e:
            harita = {"ok": False, "reason": e.msg[:160]}
        except (URLError, TimeoutError, OSError) as e:
            harita = {"ok": False, "reason": type(e).__name__}

    return {"tarla": tarla, "lat": lat, "lon": lon, "urun": urun, "urun_ad": ad, "dekar": dekar,
            "verim_kg_da": round(ya, 1), "guven_araligi_kg_da": [lo_, hi_],
            "goreli_belirsizlik_yuzde": round(hw * 100),
            "toplam_uretim_ton": round(ya * dekar / 1000.0, 2),
            "toplam_aralik_ton": [round(lo_ * dekar / 1000.0, 2), round(hi_ * dekar / 1000.0, 2)],
            "veri_yeterliligi": {"seviye": seviye, "ndvi_gozlem_sayisi": n, "iklim_gun_sayisi": su["gun_sayisi"], "kaynaklar": kaynak},
            "bilesenler": {"potansiyel_verim_kg_da_varsayim": ym, "ndvi_faktoru": None if nf is None else round(nf, 3),
                           "su_orani_ETa_ETm": su["oran"], "ky": ky, "su_faktoru": round(suf, 3),
                           "etc_mm_30g": su["etc_mm"], "eta_mm_30g": su["eta_mm"], "etkili_yagis_mm_30g": su["peff_mm"], "sulama_mm": su["sulama_mm"], "kok_bolgesi_deposu_mm_varsayim": su["depo_mm"]},
            "formul": "Ya = Ym × f_NDVI × (1 − Ky × (1 − ETa/ETm)). Ky: FAO Irrigation & Drainage Paper 33 (Doorenbos & Kassam, 1979). ETa/ETm: basit su dengesi oranı.",
            "ndvi_haritasi": harita,
            "ndvi_haritasi_notu": "Harita tarla içi NDVI değişkenliğini gösterir; piksel bazlı VERİM haritası değildir.",
            "uyari": "PROTOTİP tahmindir. Ym değerleri varsayımdır (TÜİK/il ortalaması ile kalibre edilmedi); eğitilmiş bir model yoktur. Kesin rekolte için saha ölçümü gerekir.",
            "kaynak_tipi": "tahmin (gerçek ölçüm değil)"}

# =====================================================================
# 3) SULAMA KARARI: FAO-56 planı + (taze ise) toprak nemi sensörü
# =====================================================================
def sulama_karar(u, fid):
    f = _own_field(u, fid)
    plan3 = None
    if f["crop"]:
        try:
            ir = irrigation_plan(f["lat"], f["lon"], f["crop"], f["stage"] or "orta")
            plan3 = round(sum(d["net_irrigation_mm"] for d in ir["days"][:3]), 2)
            fao = {"urun": f["crop"], "3_gun_net_mm": plan3, "toplam_7_gun_net_mm": ir["total_net_mm"],
                   "kc": ir["kc"], "not": "FAO-56: ETc = Kc × ET0; net = ETc − 0,8 × yağış"}
        except ExtErr as e:
            fao = {"hata": e.msg}
    else:
        fao = {"hata": "Tarlada ürün tanımlı değil (crop)."}

    son = _son_olcum(u["id"], f["id"], "toprak_nem")
    sensor = {"durum": "yok", "not": "Toprak nemi sensörü bağlı değil; karar FAO planına dayanır."}
    esik_min = None
    if son:
        yas = _yas_saat(son["ts"])
        esik_min = _esik(u["id"], f["id"], "toprak_nem")[0]
        sensor = {"deger": son["value"], "birim": "%", "zaman": son["ts"], "kaynak": son["source"],
                  "yas_saat": None if yas is None else round(yas, 1)}
        if yas is not None and yas <= 24:
            sensor["durum"] = "taze"
        else:
            sensor["durum"] = "eski"
            sensor["not"] = "24 saatten eski sensör verisi karara alınmadı."

    if sensor["durum"] == "taze":
        if esik_min is not None and son["value"] < esik_min:
            karar, gerekce = "SULA", "Sensör toprak nemi %.1f%%: alt eşik (%s%%) altında." % (son["value"], esik_min)
        else:
            karar, gerekce = "BEKLE", "Sensör toprak nemi %.1f%%: eşik üstünde; sensör verisi FAO planının önüne geçer." % son["value"]
    elif plan3 is not None and plan3 >= 2:
        karar, gerekce = "SULAMA_GEREKEBİLİR", "FAO planına göre önümüzdeki 3 günde net %.1f mm sulama ihtiyacı." % plan3
    elif plan3 is not None:
        karar, gerekce = "BEKLE", "FAO planına göre önümüzdeki 3 günde belirgin sulama ihtiyacı yok (net %.1f mm)." % plan3
    else:
        karar, gerekce = "VERİ_YETERSİZ", "Ne taze sensör verisi ne de FAO planı hesaplanabildi."
    return {"karar": karar, "gerekce": gerekce, "sensor": sensor, "fao_plani": fao,
            "varsayim": "Tek nokta sensörü tarla genelini temsil etmez. 1 mm = 1000 L/dekar. Sensör eşikleri genel başlangıç değeridir."}

# =====================================================================
# 4) BİYOLOJİK SÜREÇ KAYITLARI (kayıt + takip + veri analitiği; laboratuvar analizi YAPMAZ)
# =====================================================================
BIO_TURLERI = {"cimlenme": "Tohum çimlenme", "gelisim": "Gelişim aşaması", "biyogubre": "Biyolojik gübre uygulaması",
               "mikrobiyal": "Mikrobiyal uygulama", "lab": "Laboratuvar sonucu (girilen değerler)", "gozlem": "Gözlem"}
GELISIM_ASAMALARI = ["cimlenme", "fide", "kardeslenme", "sapa_kalkma", "cicek", "meyve_tutumu", "dolum", "olgunluk", "hasat"]

def bio_kayit(u, b):
    f = _own_field(u, b.get("field_id"))
    tur = b.get("tur")
    if tur not in BIO_TURLERI:
        raise ExtErr(422, "tur: " + " | ".join(BIO_TURLERI))
    tarih = _tarih(b.get("tarih"))
    detay = str(b.get("detay", ""))[:500]
    miktar = _optnum(b, "miktar")
    birim = str(b.get("birim") or "")[:20] or None
    sonuc = None
    if tur == "cimlenme":
        o = _optnum(b, "oran_yuzde")
        if o is None or not (0 <= o <= 100):
            raise ExtErr(422, "oran_yuzde 0–100 arasında olmalı.")
        sonuc = {"oran_yuzde": o}
    elif tur == "gelisim":
        asama = str(b.get("asama", ""))
        if asama not in GELISIM_ASAMALARI:
            raise ExtErr(422, "asama: " + " | ".join(GELISIM_ASAMALARI))
        sonuc = {"asama": asama}
    elif tur == "lab":
        p = b.get("parametreler")
        if not isinstance(p, dict) or not (1 <= len(p) <= 30):
            raise ExtErr(422, "parametreler: 1–30 adet ad→sayı çifti olmalı.")
        sonuc = {}
        for k, v in p.items():
            if not re.match(r"^[\w .%/()-]{1,40}$", str(k)):
                raise ExtErr(422, "Geçersiz parametre adı: " + str(k)[:20])
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ExtErr(422, "Parametre değeri sayı olmalı: " + str(k)[:20])
            sonuc[str(k)] = float(v)
    with conn() as c:
        cur = c.execute("INSERT INTO bio_events(user_id,field_id,tarih,tur,detay,miktar,birim,sonuc,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (u["id"], f["id"], tarih, tur, detay, miktar, birim,
                         None if sonuc is None else json.dumps(sonuc, ensure_ascii=False), _now()))
    return {"id": cur.lastrowid, "uyari": "Kayıt girilen bilgidir; laboratuvar analizi veya teşhis yapılmamıştır."}

def bio_liste(u, q):
    f = _own_field(u, _qv(q, "field_id"))
    limit = _int_in(_qv(q, "limit"), "limit", 200, 1, 1000)
    with conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM bio_events WHERE user_id=? AND field_id=? ORDER BY tarih, id LIMIT ?", (u["id"], f["id"], limit))]
    for r in rows:
        r["sonuc"] = json.loads(r["sonuc"]) if r["sonuc"] else None
    return {"field_id": f["id"], "zaman_cizelgesi": rows}

def bio_karsilastir(u, q):
    f = _own_field(u, _qv(q, "field_id"))
    param = _qv(q, "parametre")
    if not param:
        raise ExtErr(422, "parametre adı gerekli.")
    with conn() as c:
        rows = c.execute("SELECT tarih, sonuc FROM bio_events WHERE user_id=? AND field_id=? AND tur='lab' ORDER BY tarih, id", (u["id"], f["id"])).fetchall()
    seri = []
    for r in rows:
        try:
            v = json.loads(r["sonuc"] or "{}").get(param)
        except (ValueError, AttributeError):
            v = None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            seri.append({"tarih": r["tarih"], "deger": float(v)})
    degisim = None
    if len(seri) >= 2:
        a, z = seri[0]["deger"], seri[-1]["deger"]
        degisim = {"ilk": a, "son": z, "mutlak_fark": round(z - a, 4),
                   "yuzde_fark": None if a == 0 else round((z - a) / abs(a) * 100, 2)}
    return {"parametre": param, "seri": seri, "degisim": degisim,
            "not": "Yalnızca girilen laboratuvar sonuçları karşılaştırılır; analiz yapılmaz."}

# =====================================================================
# 5) İZLENEBİLİRLİK: SHA-256 zincirli kayıt defteri
# Bu dağıtık bir blokzincir DEĞİLDİR: tek sunucuda değişiklik tespiti sağlar.
# Her kayıt, bir önceki kaydın hash'ini içerir; içerik veya sıra değişirse zincir kırılır.
# =====================================================================
_LEDGER_GENESIS = "0" * 64
IZ_OLAY_TURLERI = {"ekim": "Ekim", "gubreleme": "Gübreleme", "ilaclama": "İlaçlama", "sulama": "Sulama",
                   "hasat": "Hasat", "isleme": "İşleme/Paketleme", "nakliye": "Sevkiyat"}

def _ledger_hash(prev, kind, batch_code, body, created):
    return hashlib.sha256("|".join([prev, kind, batch_code or "", created, body]).encode("utf-8")).hexdigest()

def _ledger_append(uid, kind, batch_code, payload):
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    now = _now()
    with _V5_LOCK, conn() as c:
        last = c.execute("SELECT hash FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
        prev = last[0] if last else _LEDGER_GENESIS
        h = _ledger_hash(prev, kind, batch_code, body, now)
        cur = c.execute("INSERT INTO ledger(user_id,kind,batch_code,payload,created_at,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
                        (uid, kind, batch_code, body, now, prev, h))
    return {"id": cur.lastrowid, "hash": h}

def _zincir_dogrula(uid):
    prev, n = _LEDGER_GENESIS, 0
    with conn() as c:
        for r in c.execute("SELECT id, kind, batch_code, payload, created_at, prev_hash, hash FROM ledger WHERE user_id=? ORDER BY id", (uid,)):
            n += 1
            if r["prev_hash"] != prev:
                return {"ok": False, "n": n, "bozulan_id": r["id"], "neden": "Zincir bağı kırık (kayıt silinmiş veya sırası değişmiş olabilir)."}
            if _ledger_hash(prev, r["kind"], r["batch_code"], r["payload"], r["created_at"]) != r["hash"]:
                return {"ok": False, "n": n, "bozulan_id": r["id"], "neden": "Kayıt içeriği sonradan değiştirilmiş."}
            prev = r["hash"]
    return {"ok": True, "n": n}

def _parti_bul(uid, code):
    if not isinstance(code, str) or not re.match(r"^PRT-[0-9A-F]{10}$", code):
        raise ExtErr(422, "Geçersiz parti kodu.")
    with conn() as c:
        r = c.execute("SELECT payload FROM ledger WHERE user_id=? AND kind='parti_olustur' AND batch_code=?", (uid, code)).fetchone()
    if not r:
        raise ExtErr(404, "Parti bulunamadı.")
    return json.loads(r[0])

def iz_parti(u, b):
    f = _own_field(u, b.get("field_id"))
    uretici = str(b.get("uretici", "")).strip()[:80]
    if not uretici:
        raise ExtErr(422, "Üretici adı gerekli.")
    urun = str(b.get("urun") or f["crop"] or "").strip()[:40]
    if not urun:
        raise ExtErr(422, "Ürün adı gerekli.")
    miktar = _numf(b, "miktar_kg", 0, 1e9, True, True)
    code = "PRT-" + hashlib.sha256((str(u["id"]) + secrets.token_hex(16) + str(time.time_ns())).encode()).hexdigest()[:10].upper()
    payload = {"tur": "parti_olustur", "batch_code": code, "field_id": f["id"], "tarla": f["name"], "uretici": uretici,
               "urun": urun, "ekim_tarihi": _tarih(b["ekim_tarihi"]) if b.get("ekim_tarihi") else None,
               "hasat_tarihi": _tarih(b.get("hasat_tarihi")), "miktar_kg": miktar}
    e = _ledger_append(u["id"], "parti_olustur", code, payload)
    return {"batch_code": code, "hash": e["hash"]}

def iz_olay(u, b):
    code = b.get("batch_code")
    _parti_bul(u["id"], code)
    tur = b.get("tur")
    if tur not in IZ_OLAY_TURLERI:
        raise ExtErr(422, "tur: " + " | ".join(IZ_OLAY_TURLERI))
    payload = {"tur": tur, "batch_code": code, "tarih": _tarih(b.get("tarih")), "detay": str(b.get("detay", ""))[:300],
               "madde": str(b.get("madde", ""))[:80], "miktar": _optnum(b, "miktar"), "birim": str(b.get("birim", ""))[:20]}
    e = _ledger_append(u["id"], tur, code, payload)
    return {"id": e["id"], "hash": e["hash"]}

def iz_public(code):
    """Herkese açık (QR ile okunur). Üretici kimliği veya hesap bilgisi dönmez."""
    with conn() as c:
        rows = [dict(r) for r in c.execute("SELECT id, user_id, kind, payload, created_at FROM ledger WHERE batch_code=? ORDER BY id", (code,))]
    if not rows or rows[0]["kind"] != "parti_olustur":
        raise ExtErr(404, "Parti bulunamadı.")
    d = _zincir_dogrula(rows[0]["user_id"])
    base = json.loads(rows[0]["payload"])
    return {"parti": {k: base.get(k) for k in ("batch_code", "tarla", "uretici", "urun", "ekim_tarihi", "hasat_tarihi", "miktar_kg")},
            "olaylar": [{"zaman": r["created_at"], "tur": r["kind"], "veri": json.loads(r["payload"])} for r in rows[1:]],
            "dogrulama": {"zincir_butunlugu": d["ok"], "kontrol_edilen_kayit": d["n"],
                          "aciklama": "Kayıtların sonradan değiştirilmediği, sunucudaki SHA-256 zincirinde doğrulandı. Dağıtık blokzincir değildir."}}

# =====================================================================
# 6) KARAR DESTEK ÖZETİ (seçilen tarlanın verilerini birleştirir)
# =====================================================================
def karar_ozet(u, fid, periyot):
    f = _own_field(u, fid)
    gun = {"gunluk": 1, "haftalik": 7, "sezonluk": 120}.get(periyot)
    if gun is None:
        raise ExtErr(422, "periyot: gunluk | haftalik | sezonluk")
    sinir = (datetime.now(timezone.utc) - timedelta(days=gun)).isoformat()
    oneriler = []
    try:
        al = agro_alerts(f["lat"], f["lon"])
        hava = {"ok": True, "ilaclama_simdi": al["spray_now"], "don_uyarilari": al["frost_alerts"][:3]}
        if al["spray_now"].get("ok") is False:
            oneriler.append("İlaçlama: " + al["spray_now"]["message"])
        for fr in al["frost_alerts"][:3]:
            oneriler.append("Don: %s — %s" % (fr["date"], fr["message"]))
    except (ExtErr, URLError, TimeoutError, OSError, ValueError, KeyError) as e:
        hava = {"ok": False, "hata": type(e).__name__}
        oneriler.append("Hava verisi alınamadı; hava tabanlı öneriler üretilmedi.")
    try:
        sul = sulama_karar(u, f["id"])
    except (ExtErr, URLError, TimeoutError, OSError) as e:
        sul = {"karar": "VERİ_YETERSİZ", "gerekce": "Sulama kararı hesaplanamadı (%s)." % type(e).__name__}
    oneriler.append("Sulama: %s — %s" % (sul["karar"], sul["gerekce"]))
    if sul.get("sensor", {}).get("durum") != "taze":
        oneriler.append("Taze sensör verisi yok: sulama kararı yalnızca FAO planına dayanıyor.")
    with conn() as c:
        s_uyari = c.execute("SELECT COUNT(*) FROM sensor_alerts WHERE user_id=? AND field_id=? AND ts>=?", (u["id"], f["id"], sinir)).fetchone()[0]
        bio = [dict(r) for r in c.execute("SELECT tarih, tur, detay FROM bio_events WHERE user_id=? AND field_id=? ORDER BY tarih DESC, id DESC LIMIT 5", (u["id"], f["id"]))]
        partiler = c.execute("SELECT payload FROM ledger WHERE user_id=? AND kind='parti_olustur'", (u["id"],)).fetchall()
    parti_sayi = sum(1 for (p,) in partiler if json.loads(p).get("field_id") == f["id"])
    if s_uyari:
        oneriler.append("Sensör uyarısı: bu dönemde %d uyarı kaydedildi (/api/v1/sensor/uyarilar)." % s_uyari)
    with conn() as c:
        son = [dict(r) for r in c.execute("""SELECT r.metric, r.value, r.ts, r.source FROM sensor_readings r
                WHERE r.id IN (SELECT MAX(id) FROM sensor_readings WHERE user_id=? AND field_id=? GROUP BY device_id, metric)""", (u["id"], f["id"]))]
    return {"periyot": periyot, "tarla": {"id": f["id"], "ad": f["name"], "urun": f["crop"], "evre": f["stage"]},
            "hava": hava, "sulama": sul,
            "sensor": {"son_olcumler": son, "donem_uyari_sayisi": s_uyari},
            "biyolojik_son_kayitlar": bio,
            "izlenebilirlik_parti_sayisi": parti_sayi,
            "oneriler": oneriler,
            "rekolte": "Rekolte tahmini için POST /api/v1/rekolte/tahmin (dekar gerekir)."}

# =====================================================================
# Yönlendirme (v5)
# =====================================================================
_V5_PREFIXES = ("/api/v1/sensor/", "/api/v1/rekolte/", "/api/v1/sulama/karar", "/api/v1/biyo/", "/api/v1/iz/", "/api/v1/karar/")

def _v5_dispatch(method, path, q, b, headers):
    table = {
        ("GET", "/api/v1/sensor/durum"): lambda: _sensor_durum(),
        ("GET", "/api/v1/sensor/cihazlar"): lambda: _devices(_need_user(headers), q),
        ("POST", "/api/v1/sensor/cihaz"): lambda: _device_create(_need_user(headers), b),
        ("POST", "/api/v1/sensor/okuma"): lambda: _okuma_api(_need_user(headers), b),
        ("GET", "/api/v1/sensor/okumalar"): lambda: _okumalar(_need_user(headers), q),
        ("GET", "/api/v1/sensor/uyarilar"): lambda: _uyarilar(_need_user(headers), q),
        ("POST", "/api/v1/sensor/esik"): lambda: _esik_kaydet(_need_user(headers), b),
        ("POST", "/api/v1/sensor/simulasyon"): lambda: _simulasyon(_need_user(headers), b),
        ("POST", "/api/v1/rekolte/tahmin"): lambda: rekolte_tahmin(_need_user(headers), b),
        ("GET", "/api/v1/sulama/karar"): lambda: sulama_karar(_need_user(headers), _qv(q, "field_id")),
        ("POST", "/api/v1/biyo/kayit"): lambda: bio_kayit(_need_user(headers), b),
        ("GET", "/api/v1/biyo/kayitlar"): lambda: bio_liste(_need_user(headers), q),
        ("GET", "/api/v1/biyo/karsilastir"): lambda: bio_karsilastir(_need_user(headers), q),
        ("POST", "/api/v1/iz/parti"): lambda: iz_parti(_need_user(headers), b),
        ("POST", "/api/v1/iz/olay"): lambda: iz_olay(_need_user(headers), b),
        ("GET", "/api/v1/iz/dogrula"): lambda: _zincir_dogrula(_need_user(headers)["id"]),
        ("GET", "/api/v1/karar/ozet"): lambda: karar_ozet(_need_user(headers), _qv(q, "field_id"), _qv(q, "periyot") or "gunluk"),
    }
    if (method, path) in table:
        return table[(method, path)]()
    if any(p == path for (_, p) in table):
        raise ExtErr(405, "Bu uç nokta %s ile çağrılmalı." % ("POST" if method == "GET" else "GET"))
    if method == "GET" and path.startswith("/api/v1/iz/") and path.count("/") == 4:
        return iz_public(path[len("/api/v1/iz/"):])
    return None

def v5_route(method, path, q, b, headers):
    if not path.startswith(_V5_PREFIXES):
        return None
    if b is not None and not isinstance(b, dict):
        return 400, {"error": "JSON nesnesi bekleniyor."}
    try:
        res = _v5_dispatch(method, path, q or {}, b or {}, headers)
        return None if res is None else (200, res)
    except ExtErr as e:
        return e.code, {"error": e.msg}
    except ApiError as e:
        return e.code, {"error": e.msg}
    except HTTPError as e:
        return 502, {"error": "Dış servis hatası: " + _http_err_text(e)}
    except (URLError, TimeoutError, OSError) as e:
        return 502, {"error": "Dış servise ulaşılamadı: " + type(e).__name__}
    except sqlite3.Error as e:
        return 500, {"error": "Veritabanı hatası: " + type(e).__name__}
    except (ValueError, KeyError, TypeError) as e:
        return 400, {"error": "Geçersiz istek: " + str(e)[:150]}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    def log_message(self, *a): pass
    def send(self, body, ctype="application/json; charset=utf-8", extra=None, code=200):
        if isinstance(body, str): body = body.encode("utf-8")
        try:
            self.send_response(code); self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items(): self.send_header(k, v)
            self.end_headers(); self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
    def empty(self, code):
        try:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            if code >= 400:
                self.send_header("Connection", "close"); self.close_connection = True
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
    def local_request(self):
        host=self.headers.get("Host","").lower()
        origin=self.headers.get("Origin")
        allowed={f"{name}:{self.server.server_port}" for name in ("localhost","127.0.0.1")}
        if host not in allowed or (origin and origin != "http://"+host) or self.headers.get("Sec-Fetch-Site") in ("cross-site","same-site"):
            self.empty(403)
            return False
        return True

    def owner(self):
        u=_user_from_headers(self.headers)
        if not u:
            self.send(json.dumps({"error":"Giriş gerekli."}),code=401)
            return None
        return u["id"]

    def do_GET(self):
        if not self.local_request(): return
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            try: self.send(json.dumps({"error": str(e)[:200]}, ensure_ascii=False))
            except Exception: self.close_connection = True
    def _get(self):
        u = urlparse(self.path)
        if u.path in ("/api/state","/api/report"):
            uid=self.owner()
            if not uid: return
        acc = account_route("GET", u.path, None, self.headers)
        if acc is not None:
            self.send(json.dumps(acc[1], ensure_ascii=False), code=acc[0]); return
        v5 = v5_route("GET", u.path, parse_qs(u.query), None, self.headers)
        if v5 is not None:
            self.send(json.dumps(v5[1], ensure_ascii=False), code=v5[0]); return
        ext = extra_get(u.path, parse_qs(u.query))
        if ext is not None:
            self.send(json.dumps(ext[1], ensure_ascii=False), code=ext[0]); return
        if u.path == "/api/v1/katalog":
            self.send(json.dumps(katalog(), ensure_ascii=False))
        elif u.path == "/api/state":
            with conn() as c:
                stats = {r["k"]: r["v"] for r in c.execute("SELECT k,v FROM personal_stats WHERE user_id=?",(uid,))}
                recs = [dict(r) for r in c.execute("SELECT id,district,product,risk,advice,residue FROM recs WHERE user_id=? ORDER BY id DESC",(uid,))]
            self.send(json.dumps({"stats": stats, "recs": recs}))
        elif u.path == "/api/bg":
            p = bg_path()
            self.send(json.dumps({"ok": bool(p), "v": int(os.path.getmtime(p)) if p else 0,
                                  "credit": BG_CREDIT if p == CACHED else ""}))
        elif u.path == "/bg.jpg":
            p = bg_path()
            if p:
                with open(p, "rb") as f: self.send(f.read(), "image/jpeg", {"Cache-Control": "max-age=86400"})
            else:
                self.empty(404)
        elif u.path == "/api/soil":
            self.send(json.dumps(soil(parse_qs(u.query))))
        elif u.path == "/api/weather":
            try:
                lat, lon = valid_coords(parse_qs(u.query))
                key = ("wx", round(lat, 2), round(lon, 2))
                w = cache_get(key, 300)
                if w is None:
                    w = cache_put(key, open_meteo(lat, lon))
                self.send(json.dumps(w, ensure_ascii=False))
            except Exception as e:
                self.send(json.dumps({"error": str(e)}, ensure_ascii=False))
        elif u.path == "/api/nasa-power":
            try:
                q = parse_qs(u.query); lat, lon = valid_coords(q)
                self.send(json.dumps(nasa_power(lat, lon, q.get("start", [None])[0], q.get("end", [None])[0]), ensure_ascii=False))
            except Exception as e:
                self.send(json.dumps({"error": str(e)}, ensure_ascii=False))
        elif u.path == "/api/copernicus/search":
            try:
                self.send(json.dumps(copernicus_search(parse_qs(u.query)), ensure_ascii=False))
            except Exception as e:
                self.send(json.dumps({"error": str(e)}, ensure_ascii=False))
        elif u.path == "/api/copernicus/token":
            try:
                token = copernicus_token()
                # Do not expose the token to the browser; report only success and expiry.
                self.send(json.dumps({"ok": True, "expires_in": token.get("expires_in")}))
            except Exception as e:
                self.send(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        elif u.path == "/api/gee/status":
            self.send(json.dumps(google_earth_engine_status(), ensure_ascii=False))
        elif u.path == "/api/ocr/status":
            try:
                if not (importlib.util.find_spec("paddleocr") and importlib.util.find_spec("PIL")): raise ImportError
                self.send(json.dumps({"ok": True, "installed": True}))
            except Exception:
                self.send(json.dumps({"ok": False, "installed": False, "note": "PaddleOCR/Pillow kurulumu gerekli"}, ensure_ascii=False))
        elif u.path == "/api/disease/status":
            self.send(json.dumps(disease_model_status(), ensure_ascii=False))
        elif u.path == "/api/bku":
            with conn() as c:
                rows=[json.loads(r[0]) for r in c.execute("SELECT payload FROM bku_import ORDER BY id DESC LIMIT 500")]
            self.send(json.dumps({"count":len(rows), "rows":rows}, ensure_ascii=False))
        elif u.path == "/api/integrations":
            self.send(json.dumps(extended_integration_status(), ensure_ascii=False))
        elif u.path == "/api/report":
            o = io.StringIO(); w = csv.writer(o, delimiter=";")
            w.writerow(["İlçe/Havza", "Ürün", "Baskın Risk", "Bölgesel İlaç Tavsiyesi", "Hasat Kalıntı Durumu"])
            with conn() as c:
                for r in c.execute("SELECT id,district,product,risk,advice,residue FROM recs WHERE user_id=? ORDER BY id",(uid,)):
                    w.writerow([r["district"], r["product"], r["risk"], r["advice"], r["residue"]])
            self.send("\ufeff" + o.getvalue(), "text/csv; charset=utf-8", {"Content-Disposition": "attachment; filename=toplu-uyum-raporu.csv"})
        else:
            self.send(PAGE_B, "text/html; charset=utf-8")
    def do_POST(self):
        if not self.local_request(): return
        try:
            length = int(self.headers.get("Content-Length", 0))
            big = self.path.startswith(("/api/v1/", "/api/import/", "/api/disease/", "/api/ocr"))
            if length < 0 or length > (12_000_000 if big else 1_000_000):
                self.empty(413); return
            b = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/asistan/sohbet":
                try:
                    out, code = asistan_sohbet(b, self.client_address[0]), 200
                except ExtErr as e:
                    out, code = {"error": e.msg}, e.code
                except Exception:
                    out, code = {"error": "Asistan şu an yanıt veremiyor."}, 503
                self.send(json.dumps(out, ensure_ascii=False), code=code); return
            acc = account_route("POST",self.path,b,self.headers,self.client_address[0])
            if acc is not None:
                status,data=acc
                extra={}
                if status==200 and self.path in ("/api/account/login","/api/account/register","/api/account/logout"):
                    token=data.get("token","")
                    if self.headers.get("Origin") or self.headers.get("X-HM-Web")=="1" or self.headers.get("Cookie"):
                        data.pop("token",None)
                        extra["Set-Cookie"]=f"{_COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"+("" if token else "; Max-Age=0")
                self.send(json.dumps(data,ensure_ascii=False),extra=extra,code=status)
                return
            if self.path in ("/api/stat","/api/rec","/api/del"):
                uid=self.owner()
                if not uid: return
                if not isinstance(b,dict): self.empty(400); return
            v5 = v5_route("POST", self.path, None, b, self.headers)
            if v5 is not None:
                self.send(json.dumps(v5[1], ensure_ascii=False), code=v5[0]); return
            ext = extra_post(self.path, b)
            if ext is not None:
                self.send(json.dumps(ext[1], ensure_ascii=False), code=ext[0]); return
            if self.path.startswith("/api/v1/"):
                code, out = v1_post(self.path, b, self.client_address[0])
                self.send(json.dumps(out, ensure_ascii=False), code=code); return
            with conn() as c:
                if self.path == "/api/stat":
                    if not isinstance(b.get("k"), str) or len(b["k"]) > 80:
                        self.empty(400); return
                    c.execute("INSERT OR REPLACE INTO personal_stats(user_id,k,v) VALUES(?,?,?)",
                              (uid,b["k"], str(b.get("v", ""))[:500]))
                elif self.path == "/api/rec":
                    fields = [str(b.get(k, ""))[:500] for k in ("district","product","risk","advice","residue")]
                    if not fields[0] and not fields[1]:
                        self.empty(400); return
                    c.execute("INSERT INTO recs(user_id,district,product,risk,advice,residue) VALUES(?,?,?,?,?,?)", [uid]+fields)
                elif self.path == "/api/del":
                    rid = int(b.get("id"))
                    if not c.execute("DELETE FROM recs WHERE id=? AND user_id=?", (rid,uid)).rowcount:
                        self.empty(404); return
                elif self.path == "/api/ocr":
                    # base64 image payload, no persistence
                    result=paddle_ocr_image(str(b.get("image_base64", "")))
                    self.send(json.dumps(result, ensure_ascii=False)); return
                elif self.path == "/api/import/bku":
                    rows=b.get("rows")
                    if not isinstance(rows, list) or len(rows)>10000:
                        self.empty(400); return
                    for row in rows:
                        if isinstance(row, dict):
                            c.execute("INSERT INTO bku_import(payload,created_at) VALUES(?,?)", (json.dumps(row,ensure_ascii=False),datetime.now(timezone.utc).isoformat()))
                else:
                    self.empty(404); return
            self.send('{"ok":true}')
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            self.empty(400)
        except Exception:
            self.empty(500)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--set-plan":
        _email, _plan = sys.argv[2].strip().lower(), sys.argv[3]
        if _plan not in PLANS:
            print("Bilinmeyen plan. Seçenekler:", ", ".join(PLANS)); sys.exit(1)
        with conn() as _c:
            _n = _c.execute("UPDATE users SET plan = ? WHERE email = ?", (_plan, _email)).rowcount
        print("Güncellendi" if _n else "Kullanıcı bulunamadı"); sys.exit(0 if _n else 1)
    if len(sys.argv) >= 4 and sys.argv[1] == "--import":
        # python app.py --import tuik dosya.csv|dosya.xlsx   (mevcut kayıtların yerine yazar)
        _name, _file = sys.argv[2], sys.argv[3]
        try:
            if _file.lower().endswith((".xlsx", ".xlsm")):
                _pl = {"xlsx_base64": base64.b64encode(open(_file, "rb").read()).decode("ascii")}
            else:
                _raw = open(_file, "rb").read()
                try: _txt = _raw.decode("utf-8-sig")
                except UnicodeDecodeError: _txt = _raw.decode("cp1254", "replace")
                _pl = {"csv": _txt}
            _pl["replace"] = True
            print(json.dumps(import_dataset(_name, _pl), ensure_ascii=False))
        except ExtErr as _e:
            print("Hata:", _e.msg); sys.exit(1)
        sys.exit(0)
    try: sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception: pass
    mqtt_start()
    threading.Thread(target=fetch_bg, daemon=True).start()
    srv = None
    for p in range(PORT, PORT + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), H); PORT = p; break
        except OSError:
            continue
    if srv is None:
        print("Uygun port bulunamadı (8000-8019 dolu)."); sys.exit(1)
    srv.daemon_threads = True
    print(f"TarlaVizyon çalışıyor: http://localhost:{PORT}  (kapatmak için Ctrl+C)")
    threading.Timer(1, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    try: srv.serve_forever()
    except KeyboardInterrupt: print("Kapatıldı.")
    finally: srv.server_close()
