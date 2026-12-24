src=open(".github/probe/test_spot.py").read().split('R="me/Drift"')[0]
exec(src); import random
e,g=fresh("s"); AppError=A["AppError"]
def raises(f,t=""):
    try: f()
    except AppError as x: return t in str(x) or print(x)
    return False
M=[f"me/M{i}" for i in range(9)]
for r in M: rel(r,"v1",{r[-2:]+".asi":v(r),r[-2:]+".ini":b"k"}); e.add(r); install(e,r)
P=g/"plugins"; onset=lambda: sorted(p.name[:2] for p in P.glob("*.asi"))
e.set_enabled(M[8],False); (P/"M0.asi.x").write_bytes(b"")
ok(e.pause()=={} and onset()==[],"all off"); ok(len(e.paused())==8 and M[8] not in e.paused(),"remembers 8")
e=Engine(e.data); ok(len(e.paused())==8,"after restart"); 
rel(M[0],"v2",{"M0.asi":v("new"),"M0.ini":b"k"}); e.check(M[0]); e.apply(e.prepare(M[0])); ok(M[0] in e.paused() and onset()==[],"update while off")
e.set_enabled(M[1],True); e.set_enabled(M[1],False); ok(M[1] not in e.paused(),"own choice wins")
e.uninstall(M[2],True)
ok(e.resume()=={} and onset()==["M0","M3","M4","M5","M6","M7"],onset()); ok("paused" not in e.settings,"cleared")
ok((P/"M0.asi").read_bytes()==v("new"),"v2 on")
# interrupted pause: half done
real=e._set_enabled; c=[0]
def boom(r,o):
    c[0]+=1
    if c[0]==3: raise KeyboardInterrupt
    return real(r,o)
e._set_enabled=boom
try: e.pause()
except KeyboardInterrupt: pass
e=Engine(e.data); ok(len(e.active())==4 and len(e.paused())==2,"interrupted"); e.resume(); ok(len(e.active())==6,"recovered")
# problem: blocked file
(P/"M3.asi.disabled").write_bytes(b"other"); pr=e.pause(); ok(list(pr)==[M[3]] and onset()==["M3"],pr); (P/"M3.asi.disabled").unlink(); ok(e.pause()=={} and len(e.paused())==6,"retry keeps all"); e.resume(); ok(len(e.active())==6,"all back")
# profiles
ok(raises(lambda:e.save_profile("  "),"name"),"needs a name"); e.save_profile("Realistic"); e.set_enabled(M[3],False); e.set_enabled(M[4],False); e.set_enabled(M[8],True); e.save_profile("Chaos")
ok(e.current_profile()=="Chaos","current"); ok(e.use_profile("realistic".title())=={} and onset()==["M0","M3","M4","M5","M6","M7"] and e.current_profile()=="Realistic","switch")
e.pause(); ok(e.current_profile() is None and raises(lambda:e.save_profile("x"),"No mods"),"paused has no profile"); 
(P/"M8.asi").write_bytes(b"block"); pr=e.use_profile("Chaos"); ok(list(pr)==[M[8]],pr); e=Engine(e.data); ok(e.settings["switching"]["name"]=="Chaos","kept over restart")
ok(e.undo_profile()=={} and onset()==["M8"] and len(e.paused())==6 and "switching" not in e.settings,"undone to all off"); (P/"M8.asi").unlink()
ok(e.use_profile("Chaos")=={} and e.paused()==[] and "paused" not in e.settings,"profile clears pause"); e.save_profile("chaos"); ok(list(e.profiles())==["Realistic","Chaos"],"same name"); e.delete_profile("Chaos"); ok(list(e.profiles())==["Realistic"],"deleted")
e.use_profile("Realistic")
# hunt by simulation
def hunt(crash,keep=()):
    e.hunt_start(keep); t=0; est=e.hunt_left()
    while e.settings["hunt"]["step"] in("none","half","rest"):
        assert e.hunt_apply()=={}; t+=1
        assert t<40
        if t==2: globals()["e"]=Engine(e.data)
        e.hunt_answer(crash(set(e.active())))
    h=e.settings["hunt"]; return h["found"],h["step"],t,est
on=e.active(); before=onset()
for bad in on:
    f,s,t,est=hunt(lambda a:bad in a); ok((f,s)==([bad],"done") and t<=est,(bad,f,t,est)); e.hunt_apply(); ok(e.hunt_end()=={} and onset()==before and "hunt" not in e.settings,"put back")
f,s,t,_=hunt(lambda a:on[1] in a and on[4] in a); ok(f==[on[4]],("pair",f))
ok(e.hunt_end(True)=={} and on[4] not in e.active() and len(e.active())==5,"kept off"); e.set_enabled(on[4],True)
f,s,t,_=hunt(lambda a:on[1] in a or on[4] in a); ok(sorted(f)==[on[1],on[4]] and s=="done",("two",f,t)); e.hunt_end()
f,s,t,_=hunt(lambda a:True); ok((f,s,t)==([],"kept",1),"not a mod"); e.hunt_end()
f,s,t,_=hunt(lambda a:on[0] in a,keep=[on[0]]); ok(s=="kept","kept one is to blame"); e.hunt_end(); ok(onset()==before,"same as before")
e.hunt_start([]); e.hunt_apply(); e.hunt_answer(False); a=e.hunt_wanted(); e.hunt_answer(True); e.hunt_back(); ok(e.hunt_wanted()==a,"take back"); ok(raises(e.pause) and raises(lambda:e.use_profile("Realistic")),"blocked"); e.hunt_end()
ok(raises(lambda:e.hunt_start(on),"Leave"),"needs one")
rel("x/Loader","v1",{"dinput8.dll":v("d")}); e.add("x/Loader"); install(e,"x/Loader"); ok(e.is_loader("x/Loader") and not e.is_loader(on[0]),"loader known")
for n_ in (1,2,3,7,20,33):   # pure logic, random crash sets
    for _ in range(60):
        order=[f"a/{i}" for i in range(n_)]; e.settings["hunt"]=dict(on=order,order=order[:],found=[],step="none",good=0,bad=n_,past=[]); need=[set(random.sample(order,random.randint(1,min(3,n_)))) for _ in range(random.randint(1,2))]
        t=0
        while e.settings["hunt"]["step"] in("none","half","rest"): e.hunt_answer(any(x<=set(e.hunt_wanted()) for x in need)); t+=1; assert t<60
        w=set(e.hunt_wanted()); assert e.settings["hunt"]["step"]=="done" and not any(x<=w for x in need) and all(any(f in x for x in need) for f in e.settings["hunt"]["found"])
e.settings.pop("hunt"); ok(True,"random hunts")
# sharing
G["is_public"]=lambda r: r!="me/Secret"; rel("me/Secret","v1",{"s.asi":v("s")}); e.add("me/Secret"); install(e,"me/Secret"); d=T/"My Mod"; d.mkdir(); (d/"q.asi").write_bytes(v("q")); e.apply(e.prepare_local([d]))
e.mods[M[3]].update(pattern="mod-*.zip",prerelease=True); e.mods[M[4]]["rules"]={"x":"path:/home/kris/x"}
pub,left=e.shareable(); ok("me/Secret" in left and "This PC/My Mod" in left and "me/Secret" not in pub,left)
f=T/"list.json"; e.write_list(f,pub); txt=f.read_text(); ok(not any(x in txt for x in("Secret","kris",str(T),"This PC","My Mod")),"nothing private")
L=A["read_list"](f); ok([x["repo"] for x in L]==pub and next(x for x in L if x["repo"]==M[3])=={"repo":M[3],"file":"mod-*.zip","prerelease":True},"reads back")
e2,g2=fresh("t"); rel("me/Ask","v1",{"odd.xyz":b"1"}); L+=[{"repo":"me/Ask","file":"","prerelease":False},{"repo":"me/Gone","file":"","prerelease":False}]
def fr2(r):
    if r=="me/Gone": raise AppError("not found")
    return REL[r]
G["fetch_releases"]=fr2; good,bad=e2.install_list(L); ok(good==pub and set(bad)=={"me/Ask","me/Gone"},(bad)); ok((g2/"plugins/M3.asi").is_file(),"installed")
import json
for bad in ('[]','{"a":1}','nope','{"app":"GTA 6 Mod Manager","format":1,"mods":[{"repo":"../x"},5,{"repo":"This PC/x"},{"repo":7}]}','{"app":"GTA 6 Mod Manager","format":2,"mods":[]}','['*99999):
    f.write_text(bad); ok(raises(lambda:A["read_list"](f)),"refused "+bad[:30])
# launcher
r=T/"L"; r.mkdir(); e2.settings["game"]=str(r)
for n_ in ("larp-launcher.exe","unins000.exe","tool.exe"): (r/n_).write_bytes(b"MZ")
ok(A["find_launcher"](e2)==str(r/"larp-launcher.exe"),"launcher found"); (r/"larp-launcher.exe").unlink(); (r/"b.exe").write_bytes(b"x"); ok(A["find_launcher"](e2) is None,"unclear"); ok(raises(lambda:A["start_launcher"](str(r/"no.exe")),"isn't there"),"missing")
if os.name!="nt":
    q=r/"go.sh"; q.write_text("#!/bin/sh\npwd > ran\n"); q.chmod(0o755); A["start_launcher"](str(q)); time.sleep(.5); ok((r/"ran").read_text().strip()==str(r),"started in its folder")
print(n,"checks",len(FAILS),"failed",FAILS)
