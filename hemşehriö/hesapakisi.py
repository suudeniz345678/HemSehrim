import sys, json, urllib.request, os
sys.argv=["app.py"]
os.environ["TARLA_DB"]="/tmp/t.db"
import importlib.util
spec=importlib.util.spec_from_file_location("app","/home/claude/tv/app.py"); app=importlib.util.module_from_spec(spec); spec.loader.exec_module(app)
from http.server import ThreadingHTTPServer
import threading
srv=ThreadingHTTPServer(("127.0.0.1",8765),app.H)
threading.Thread(target=srv.serve_forever,daemon=True).start()
def call(m,p,body=None,tok=None):
    h={"Content-Type":"application/json"}
    if tok: h["Authorization"]="Bearer "+tok
    req=urllib.request.Request("http://127.0.0.1:8765"+p,data=None if body is None else json.dumps(body).encode(),headers=h,method=m)
    try:
        with urllib.request.urlopen(req,timeout=10) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
print("kvkk yok  :", call("POST","/api/account/register",{"email":"a@b.com","password":"12345678"}))
print("kisa parola:", call("POST","/api/account/register",{"email":"a@b.com","password":"123","kvkk":True}))
s,r=call("POST","/api/account/register",{"email":"Ciftci@Ornek.com","password":"guvenli123","kvkk":True}); print("kayit     :", s, r.get("user"))
tok=r["token"]
print("tekrar    :", call("POST","/api/account/register",{"email":"ciftci@ornek.com","password":"guvenli123","kvkk":True})[0])
print("yanlis giris:", call("POST","/api/account/login",{"email":"ciftci@ornek.com","password":"yanlis"})[0])
print("giris     :", call("POST","/api/account/login",{"email":"ciftci@ornek.com","password":"guvenli123"})[0])
print("me        :", call("GET","/api/account/me",tok=tok)[1])
print("token yok :", call("GET","/api/fields")[0])
print("tarla 1   :", call("POST","/api/fields",{"name":"Kuzey","lat":36.9,"lon":30.7,"crop":"domates","stage":"orta"},tok))
print("tarla 2 (limit):", call("POST","/api/fields",{"name":"Güney","lat":36.8,"lon":30.6},tok))
print("bilinmeyen ürün:", call("POST","/api/fields",{"name":"X","lat":36,"lon":30,"crop":"kaktus"},tok)[0])
print("liste     :", call("GET","/api/fields",tok=tok)[1])
print("hatırlatma (ücretsiz):", call("GET","/api/reminders",tok=tok))
print("geri bildirim anonim:", call("POST","/api/feedback",{"target":"sulama-1","useful":True,"note":"iyi"})[1])
print("geri bildirim boş:", call("POST","/api/feedback",{"useful":True})[0])
print("çıkış     :", call("POST","/api/account/logout",tok=tok)[1], call("GET","/api/account/me",tok=tok)[0])
print("eski uç nokta bozulmadı:", call("GET","/api/ping")[0], call("GET","/api/state")[0])
srv.shutdown()