src=open(".github/probe/test_spot.py").read().split('R="me/Drift"')[0]
exec(src)
R,S="me/Drift","me/Cam"
rel(R,"v1",{"drift.asi":v("a1"),"drift.luau":v("s1"),"drift.ini":b"k=1"}); rel(S,"v1",{"cam.dll":v("c1")})
e,g=fresh("a"); e.add(R); e.add(S); install(e,R); install(e,S); P=g/"plugins"; C=g/"scripts"
ok(e.check(R) is None and e.status(R)==("ok","Up to date"),"all there")
(P/"drift.ini").unlink(); e.check(R); ok(e.status(R)[0]=="ok","deleted settings file alone is fine")
(C/"drift.luau").unlink(); ok(e.touched(R),"noticed on focus"); m=e.check(R); ok(e.status(R)==("gone","Some files deleted"),m); ok(not e.touched(R),"noticed once")
(P/"drift.asi").unlink(); m=e.check(R); ok(e.status(R)==("gone","Files deleted"),m); ok(e.status(S)==("ok","Up to date"),"other mod fine")
ok(Engine(e.data).status(R)[0]=="gone","saved")
G["fetch_releases"]=lambda r:(_ for _ in ()).throw(A["AppError"]("offline")); e.check(R); ok(e.status(R)==("gone","Files deleted"),"offline too"); G["fetch_releases"]=fr
rel(R,"v2",{"drift.asi":v("a2"),"drift.luau":v("s2")}); e.check(R); ok(e.status(R)==("gone","Files deleted"),"not in Update all")
install(e,R); ok(e.status(R)==("ok","Up to date") and (P/"drift.asi").is_file() and e.mods[R]["previous"] is None,"reinstalled, no empty rollback")
e.set_enabled(R,False); e.check(R); ok(e.status(R)==("off","Disabled"),"disabled isn't deleted"); (P/"drift.asi.disabled").unlink(); e.check(R); ok(e.status(R)[1]=="Some files deleted (disabled)",e.status(R)[1])
e.mark_installed(R); e.check(R); ok(e.status(R)[0]=="off","keep it as it is"); 
os.rename(g,str(g)+"x"); e.check(S); ok(e.status(S)==("ok","Up to date"),"unplugged drive"); os.rename(str(g)+"x",g)
# moved by hand
(P/"sub").mkdir(); os.rename(g/"mods/cam.dll",P/"sub/cam.dll"); m=e.check(S); ok(e.status(S)==("ok","Up to date") and e.owner_of(P/"sub/cam.dll")==S,m)
(P/"sub/cam.dll").unlink(); e.check(S); ok(e.status(S)[0]=="gone","deleted after move"); print(e.uninstall(S,True)); ok(S not in e.mods,"taken off")
# newer version put in by hand that drops a file
T2="me/Two"; rel(T2,"v1",{"two.asi":v("t1"),"old.asi":v("o")}); e.add(T2); install(e,T2); rel(T2,"v2",{"two.asi":v("t2")}); put(P/"two.asi",v("t2")); (P/"old.asi").unlink(); m=e.check(T2); ok(e.status(T2)==("ok","Up to date"),(m,e.status(T2)))
print(n,"checks",len(FAILS),"failed",FAILS)
