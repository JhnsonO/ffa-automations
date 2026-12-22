# Prototype for oev#18: drop ball detections that stay in one spot, then replay camera C. Local paths; not used by any workflow.
import json,math,subprocess,csv,os
from concurrent.futures import ThreadPoolExecutor
F=60000/1001;B='/home/claude/vs-target/release/examples/director_replay';ROI='/home/claude/ffa-automations/oev/abc/venues/stmargarets_roi.json'
ans={'s02':{1:'B2 B1 B0 A1 A0',2:'B2 B1 B0 A1 A0',3:'C',4:'C',5:'C B2 B1',7:'',8:'C',9:'',10:'C',11:'B1 B0 A0',12:''},'s03':{1:'C',3:'',5:'C B0 A1 B2 B1',6:'B1 B0 A0',7:'C B0 A1 B1 B2',8:'',9:'B2',10:'C',12:'C'}}
jm=json.load(open('/home/claude/ffa-automations/oev/abc/results/judged_moments_ball_detection.json'))
own=['--players','owned','--ownership-roi',ROI];r=['--roi',ROI]
ARM={'A0':r,'A1':r+['--ball-gate','--ownership-roi',ROI],'B0':r+['--ball-weight','0'],'B1':r+['--ball-weight','0','--players','tracked'],'B2':['--ball-weight','0']+own,'C':own+['--ball-gate','--director','hybrid']}
def run(ev,n,a):subprocess.run([B,'--events',ev,'--worlds','tracker','--panner-preset','v4_micro_damping','--active-ball','--trace',n+'.csv','--report',n+'.json','--label',n,*a],check=True,stdout=-3,stderr=-3)
def still(ev,out,T,mem=0):
    spots=[];op=[];D={}
    L=open(ev).read().split('\n')
    for l in L:
        if not l.startswith('{"kind":"detections_raw"'):continue
        j=json.loads(l);f=j['frame_index'];op=[s for s in op if f-s['l']<=2*F]
        for i,d in enumerate(j['detections']):
            if d['class_id']!=32 or not d.get('position'):continue
            y,p=d['position']['yaw'],d['position']['pitch'];m=min(((math.hypot(y-s['y'],p-s['p']),k) for k,s in enumerate(op)),default=(9,0))
            if m[0]<.012:
                s=op[m[1]];s['l']=f;s['h'].append((f,i));s['y']+=(y-s['y'])*.05;s['p']+=(p-s['p'])*.05
            else:s=dict(y=y,p=p,a=f,l=f,h=[(f,i)]);op.append(s);spots.append(s)
    big=[s for s in spots if s['l']-s['a']>=T*F and len({f for f,_ in s['h']})/(s['l']-s['a']+1)>=.2]
    if mem:
        core=list(big);big+=[s for s in spots if s not in core and s['l']-s['a']>=3*F and any(math.hypot(s['y']-c['y'],s['p']-c['p'])<.035 for c in core)]
    drop={}
    for s in big:
        for f,i in s['h']:drop.setdefault(f,set()).add(i)
    with open(out,'w') as o:
        for l in L:
            if l.startswith('{"kind":"detections_raw"'):
                j=json.loads(l)
                if j['frame_index'] in drop:j['detections']=[d for i,d in enumerate(j['detections']) if i not in drop[j['frame_index']]];l=json.dumps(j,separators=(',',':'))
            if l:o.write(l+'\n')
    return big

S=lambda n:list(csv.DictReader(open(n+'.csv')))
ans['s01']={1:'A0 A1 B0 B1',2:'C',3:'C',4:'C',5:'C',6:'B1 B2',7:'C',8:'A0 B0 B1 B2',10:'B2',12:'C'}
BALL={'s01':{108:None},'s02':{},'s03':{}}
for w,ev in(('s01','ev.jsonl'),('s02','/home/claude/still2/events.jsonl'),('s03','/home/claude/still3/events.jsonl')):
    if w=='s01':
        for a in('A0','B0','B1','B2'):subprocess.run(['cp',a+'.csv','s01_'+a+'.csv']);
        subprocess.run(['cp','A0.csv','s01_A1.csv']);subprocess.run(['cp','base.csv','s01_C.csv']);subprocess.run(['cp','s20.csv','s01_C20.csv']);bigs=still(ev,'/dev/null',20)
    else:bigs=still(ev,'/dev/null',20)
    m=still(ev,f'ev_{w}_m.jsonl',20,1);print(w,'extra spots',[(round((x['l']-x['a'])/F,1),round(x['a']/F),round(x['y'],2),round(x['p'],2)) for x in m if x['l']-x['a']<20*F])
    run(f'ev_{w}_m.jsonl',f'{w}_Cm',ARM['C'])
    t={a:S(f'{w}_{a}') for a in list(ARM)+['C20','Cm']};N=len(t['C']);g=lambda a,k,c:float(t[a][k][c])
    K={x['q']:round(x['t']*F) for x in jm if x['win']=='d'+w[1:]}
    for a in('C','C20','Cm'):
        on=sum(1 for i,x in enumerate(t[a]) if x['ball_yaw'] and x['ball_state']=='tracking' and any(math.hypot(float(x['ball_yaw'])-s['y'],float(x['ball_pitch'])-s['p'])<.015 and s['a']<=i<=s['l'] for s in m))/F
        print(w,'%-4s'%a,'on still %.0fs'%on,' '.join(('%d%s %.0f'%(q,'*' if 'C' in A.split() else '',min(math.degrees(math.hypot(g(a,k,'yaw')-g(b,k,'yaw'),g(a,k,'pitch')-g(b,k,'pitch'))) for b in A.split()))) if A else '(%d %.2f)'%(q,g(a,k,'yaw')) for q,A in ans[w].items() for k in[K[q]]))
