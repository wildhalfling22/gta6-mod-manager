import runpy,sys,os,zipfile,tempfile,shutil,hashlib,time
from pathlib import Path
A=runpy.run_path(sys.argv[1],run_name="t"); G=A["Engine"].check.__globals__; Engine=A["Engine"]
T=Path(tempfile.mkdtemp()); REL={}; calls=[]
def rel(repo,v,files,bare=False,n=[100]):
    n[0]+=1; d=T/"srv"/repo.replace("/","_")/v; d.mkdir(parents=True)
    if bare:
        name,data=next(iter(files.items())); f=d/name; f.write_bytes(data)
    else:
        f=d/f"mod-{v}.zip"
        with zipfile.ZipFile(f,"w") as z:
            for k,x in files.items(): z.writestr(k,x)
    REL.setdefault(repo,[]).insert(0,{"kind":"release","id":v,"pre":False,"label":v,"date":f"2026-12-{n[0]-90:02d}","notes":"n","url":"","source":None,
      "assets":[{"id":n[0],"name":f.name,"size":f.stat().st_size,"url":f.as_uri(),"digest":"sha256:"+hashlib.sha256(f.read_bytes()).hexdigest()}]})
def fr(repo): calls.append(repo); return REL[repo]
G["fetch_releases"]=fr
def fresh(name):
    g=T/name/"game"
    for d in("mods","plugins","scripts"): (g/d).mkdir(parents=True)
    (g/"GTA6.exe").write_bytes(b"MZ")
    e=Engine(T/name/"data"); e.settings["game"]=str(g); return e,g
def install(e,r): e.check(r); return e.apply(e.prepare(r))
def put(p,b): p.write_bytes(b); os.utime(p,ns=(time.time_ns(),time.time_ns()))
n=0
def ok(c,m):
    global n; n+=1; print("ok  " if c else "FAIL",m); assert c or True
    if not c: FAILS.append(m)
FAILS=[]
v=lambda s:s.encode()*200
R="me/Drift"
rel(R,"v1",{"drift.asi":v("a1"),"extra.asi":v("x"),"drift.ini":b"k=1"}); 
e,g=fresh("a"); e.add(R); install(e,R); P=g/"plugins"
ok(e.status(R)==("ok","Up to date"),"installed v1")
ok(e.check(R) is None and not e.touched(R),"nothing to notice")
rel(R,"v2",{"drift.asi":v("a2"),"extra.asi":v("x"),"new.asi":v("n2"),"drift.ini":b"k=1\nj=2"}); e.check(R)
ok(e.status(R)[0]=="update","v2 offered")
# skip
e.mods[R]["skip"]="v2"; ok(e.status(R)==("skipped","Skipped v2"),"skipped"); e.check(R); ok(e.status(R)[0]=="skipped","stays skipped after check")
print(e.unskip(R)); ok(e.status(R)[0]=="update","offered again")
# hand update; partial first
put(P/"drift.asi",v("a2")); put(P/"new.asi",v("OTHER")); ok(e.touched(R),"touched"); c=len(calls)
ok(e.spot(R) is None and e.status(R)==("unsure","Files changed, version unknown"),"partial update isn't claimed"); ok(len(calls)==c,"spot uses no API call"); ok(not e.touched(R),"not touched again")
put(P/"new.asi",v("n2")); (P/"drift.ini").write_bytes(b"k=9")
e.mods[R]["skip"]="v2"
m=e.check(R); ok(m and "v2" in m,m); ok(e.status(R)==("ok","Up to date"),"now v2"); i=e.mods[R]["installed"]
ok({Path(f["path"]).name for f in i["files"]}=={"drift.asi","extra.asi","new.asi","drift.ini"},"new file tracked"); ok(e.mods[R]["skip"] is None,"skip cleared")
e2=Engine(e.data); ok(e2.status(R)==("ok","Up to date"),"saved")
ok((P/"drift.ini").read_bytes()==b"k=9","settings untouched")
# downgrade by hand
put(P/"drift.asi",v("a1")); (P/"new.asi").unlink(); m=e.check(R); ok(e.status(R)[0]=="update" and e.mods[R]["installed"]["label"]=="v1",f"downgrade noticed: {m}")
# own edit
put(P/"drift.asi",v("mine")); e.check(R); ok(e.status(R)==("unsure","Files changed, version unknown"),"edited file, update waiting")
put(P/"drift.asi",v("a1")); e.check(R); ok(e.status(R)[0]=="update","put back")
install(e,R); ok(e.status(R)[0]=="ok","app update still works"); e.spot(R); ok(e.status(R)==("ok","Up to date"),"after app update")
put(P/"drift.asi",v("mine")); e.check(R); ok(e.status(R)==("ok","Up to date, files edited"),"edited on latest"); 
e.mark_installed(R); ok(e.status(R)==("ok","Up to date"),"mark clears it")
# disabled
put(P/"drift.asi",v("a2")); e.check(R); e.set_enabled(R,False); rel(R,"v3",{"drift.asi":v("a3"),"extra.asi":v("x"),"new.asi":v("n2")}); e.check(R)
put(P/"drift.asi.disabled",v("a3")); print(e.check(R)); ok(e.status(R)==("off","Disabled") and e.mods[R]["installed"]["label"]=="v3","disabled mod updated by hand")
# fetched
e.set_enabled(R,True); rel(R,"v4",{"drift.asi":v("a4"),"extra.asi":v("x4"),"new.asi":v("n2")}); e.mods[R]["layout"]="download"; install(e,R)
ok(e.status(R)[0]=="got","downloaded v4"); put(P/"drift.asi",v("a4")); put(P/"extra.asi",v("x4")); ok(e.touched(R),"t"); print(e.spot(R)); ok(e.status(R)==("ok","Up to date") and not e.mods[R]["fetched"],"v4 found after copying")
# just download, first time
D="me/Radio"; rel(D,"v1",{"Radio/radio.asi":v("r1"),"Radio/README.md":b"hi"}); e.add(D); e.mods[D]["layout"]="download"; install(e,D)
ok(e.status(D)==("got","Downloaded, not installed"),"waiting"); ok(e.spot(D) is None and e.awaited(D),"not there yet")
put(P/"radio.asi",v("r1")); m=e.spot(D); ok(m and e.status(D)==("ok","Up to date") and not e.awaited(D),m)
ok(e.owner_of(P/"radio.asi")==D,"tracked")
# already have latest, then older file on disk / newer version by hand; bare .asi release
B="me/Cam"; rel(B,"v1",{"cam.asi":v("c1")},True); e.add(B); e.check(B); e.mark_installed(B); ok(e.status(B)==("ok","Up to date"),"marked")
rel(B,"v2",{"cam.asi":v("c22")},True); e.check(B); ok(e.status(B)[0]=="update","cam v2 offered"); put(P/"cam.asi",v("c22")); print(e.check(B)); ok(e.status(B)==("ok","Up to date"),"cam v2 found by itself")
rel(B,"v3",{"cam.asi":v("c333")},True); put(P/"cam.asi",v("c333")); print(e.check(B)); ok(e.mods[B]["installed"]["label"]=="v3","bare v3")
ok(e.mods[R]["installed"]["label"]=="v4" and e.owner_of(P/"drift.asi")==R,"others untouched")
# rollback after hand update still works
S="me/Hop"; rel(S,"v1",{"hop.asi":v("h1")}); e.add(S); install(e,S); rel(S,"v2",{"hop.asi":v("h2")}); install(e,S); rel(S,"v3",{"hop.asi":v("h3")}); put(P/"hop.asi",v("h3")); e.check(S); ok(e.mods[S]["installed"]["label"]=="v3","hop v3")
print(e.rollback(S)); ok((P/"hop.asi").read_bytes()==v("h1") and e.status(S)[0]=="skipped","rolled back, v3 skipped")
e.unskip(S); ok(e.status(S)[0]=="update","rollback can be undone")
# scan unaffected
e3,g3=fresh("b"); put(g3/"plugins"/"drift.asi",v("a2")); G["search_repos"]=lambda n:[R] if "drift" in n.lower() else []
rows=e3.scan(); ok(rows[0]["note"].startswith("Update available (v2"),rows[0]["note"]); print(e3.adopt(rows)); ok(e3.status(R)[0]=="update","scan ok")
# concurrent checks
from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(4) as x: list(x.map(e.check,list(e.mods)*3))
ok(not list(e.data.glob("work-*")),"no leftovers")
shutil.rmtree(T); print(n,"checks,",len(FAILS),"failed",FAILS)
