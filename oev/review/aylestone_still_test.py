# Prototype for oev#18. Local paths; not used by any workflow.
import re
src=open('gen2.py').read();src=src[:src.index("S=lambda n:")].replace('stmargarets_roi','aylestone_roi')
exec(src)
S=lambda n:list(csv.DictReader(open(n+'.csv')))
# keep only the lines the replay reads
import collections
for d in(1,2,3):
    ev=f'/home/claude/ay{d}/events.jsonl';w=f'a{d}'
    if d==1:
        k=collections.Counter();b=collections.Counter()
        for l in open(ev):
            q=l[9:l.index('"',9)];k[q]+=1;b[q]+=len(l)
        print(dict(k),{a:x//10**6 for a,x in b.items()})
    lite=f'/home/claude/ay{d}/lite.jsonl'
    with open(lite,'w') as o:
        for l in open(ev):
            if l[9:l.index('"',9)]=='detections_raw':
                j=json.loads(l);j['detections']=[x for x in j['detections'] if x['class_id'] in(0,32)];l=json.dumps(j,separators=(',',':'))+'\n'
            o.write(l)
    core=still(lite,f'ev_{w}_20.jsonl',20);m=still(lite,f'ev_{w}_m.jsonl',20,1)
    ex=[x for x in m if x['l']-x['a']<20*F]
    off=[x for x in ex if min(math.hypot(x['y']-c['y'],x['p']-c['p']) for c in core)>=.012]
    print(w,'core',len(core),'extra',len(ex),'extra off-spot',[(round((x['l']-x['a'])/F,1),round(x['a']/F),round(x['y'],2),round(x['p'],2)) for x in off])
    for n,e in((f'{w}_C',lite),(f'{w}_C20',f'ev_{w}_20.jsonl'),(f'{w}_Cm',f'ev_{w}_m.jsonl')):run(e,n,ARM['C'])
    t={a:S(f'{w}_{a}') for a in('C','C20','Cm')};N=len(t['C'])
    allspots=[c for c in core]
    def st(x):return x['ball_yaw'] and x['ball_state']=='tracking' and any(math.hypot(float(x['ball_yaw'])-c['y'],float(x['ball_pitch'])-c['p'])<.015 for c in allspots)
    for a in t:
        g=lambda i,c:float(t[a][i][c])
        v=[math.degrees(abs(g(i+1,'yaw')-g(i,'yaw'))*F) for i in range(N-1)]
        print(w,'%-3s'%a,'on still %.0fs'%(sum(map(bool,map(st,t[a])))/F),'tracking %.0fs'%(sum(x['ball_state']=='tracking' for x in t[a])/F),'differs>10deg %.0fs'%(sum(abs(g(i,'yaw')-float(t['C'][i]['yaw']))>.175 for i in range(N))/F),'fast pan %.1fs'%(sum(x>40 for x in v)/F))
