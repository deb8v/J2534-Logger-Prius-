"""Axis NHW10 T01. One KWP target per trip. Python 3.9+, Windows."""
from __future__ import annotations
import argparse, csv, datetime, json, os, queue, secrets, struct, sys, threading
import time, webbrowser, zipfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from sm3 import Session,PROFILES,MASKS,BITS
ROOT=Path(__file__).resolve().parent
LABELS={'engine':'Двигатель','hybrid':'Гибрид · проба','battery':'ВВБ · проба'}
PARAMS={
 '010C':('RPM','об/мин',2,lambda a,b:(a*256+b)/4),
 '010D':('Скорость','км/ч',1,lambda a,b:a),
 '0104':('Нагрузка','%',1,lambda a,b:a*100/255),
 '010E':('УОЗ','°',1,lambda a,b:a/2-64),
 '0111':('Дроссель','%',1,lambda a,b:a*100/255),
 '0110':('MAF','г/с',2,lambda a,b:(a*256+b)/100),
 '0106':('STFT','%',1,lambda a,b:(a-128)*100/128),
 '0107':('LTFT','%',1,lambda a,b:(a-128)*100/128),
 '0105':('ОЖ','°C',1,lambda a,b:a-40),
 '010F':('Впуск','°C',1,lambda a,b:a-40),
 '0103':('Статус топлива','код',2,lambda a,b:a),
 '010B':('MAP','кПа',1,lambda a,b:a),
 '0114':('O₂ B1S1','В',2,lambda a,b:a/200),
 '0124':('A/F B1S1','отнош.',4,lambda a,b:(a*256+b)/32768),
 '0144':('Цель смеси','отнош.',2,lambda a,b:(a*256+b)/32768),
 '0142':('Питание','В',2,lambda a,b:(a*256+b)/1000)}
def physical(profile,q,payload):
    if profile!='engine' or q not in PARAMS:return None
    _,_,n,fn=PARAMS[q]
    if len(payload)!=n:return None
    return round(fn(payload[0],payload[1] if n>1 else 0),5)

def mask_has(bits,q):
    return bool(bits & (1<<(31-((int(q[2:],16)-1)%32))))

def hx(data):return data.hex(' ').upper()
def date():return datetime.datetime.now().astimezone().isoformat(timespec='milliseconds')

class Log:
    def __init__(self,profile,root=ROOT/'logs',demo=False):
        self.profile=profile
        self.demo=demo
        self.start=time.monotonic()
        self.dest=root/(('DEMO_' if demo else 'NHW10_')+profile+'_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        self.dest.mkdir(parents=True)
        self.files=[];self.seq=0
        self.stop=threading.Event()
        self.marks=queue.Queue(100)
        self.lock=threading.Lock()
        self.plan=PROFILES[profile][2]
        self.data=dict(profile=LABELS[profile],demo=demo,title=self.dest.name,phase='Подготовка',ok=0,
                       fail=0,last=None,ready=False,valid={},last_raw='',mark=0,source='',active=[])
        self.raw=self.csv('raw','t_ms utc_local seq event query bytes_hex note driver_us')
        self.samples=self.csv('samples','t_ms seq query payload_hex value unit delay_ms interval_ms')
        self.mfile=self.csv('markers','t_ms label')
        self.schedule=self.csv('schedule','query min_ms label unit')
        for q,p in self.plan.items():
            n,u,*_=PARAMS.get(q,('RAW','')) if profile=='engine' else ('RAW','')
            self.schedule.writerow([q,p,n,u])
        self.prev={}
        self.record('START',note=f'Axis T01 / {profile} / Python {BITS} / demo={demo}')
    def csv(self,name,fields):
        f=(self.dest/(name+'.csv')).open('w',encoding='utf-8-sig',newline='',buffering=1)
        self.files.append(f)
        w=csv.writer(f,delimiter=';');w.writerow(fields.split());return w
    def ms(self):return round((time.monotonic()-self.start)*1000)
    def record(self,event,q='',buf=b'',note='',stamp=''):
        self.raw.writerow([self.ms(),date(),self.seq,event,q,hx(buf),note,stamp])
        if event=='INIT':self.update(source=note)
    def update(self,**kw):
        with self.lock:self.data.update(kw)
    def phase(self,text):
        print(text,flush=True)
        self.update(phase=text);self.record('PHASE',note=text)
    def snapshot(self):
        with self.lock:return json.dumps(dict(self.data,now=self.ms()),ensure_ascii=False).encode()
    def mark(self,label):
        try:self.marks.put_nowait((self.ms(),label))
        except queue.Full:pass
    def controls(self):
        if sys.platform=='win32' and sys.stdin.isatty():
            import msvcrt
            if msvcrt.kbhit():
                k=msvcrt.getwch().lower()
                if k in ('q','й','\x1b'):self.stop.set()
                if k in '123456789':self.mark('M'+k)
        while True:
            try:ms,label=self.marks.get_nowait()
            except queue.Empty:break
            self.mfile.writerow([ms,label])
            with self.lock:self.data['mark']+=1
    def finish(self):
        self.controls()
        self.record('END')
        obj=json.loads(self.snapshot())
        (self.dest/'session.json').write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8')
        for f in self.files:f.close()
        zipname=self.dest.with_suffix('.zip')
        temp=self.dest.with_suffix('.part')
        with zipfile.ZipFile(temp,'w',zipfile.ZIP_DEFLATED) as z:
            for p in sorted(self.dest.iterdir()):
                if p.suffix in ('.csv','.json'):z.write(p,p.name)
        temp.replace(zipname)
        print('Saved:',zipname,flush=True)
        return zipname

class Demo:
    def __init__(self,profile,stop,record):
        self.stop,self.record=stop,record
    def open(self):pass
    def close(self):pass
    def initialize(self,source):
        self.record('INIT',note='ДЕМО · синтетические данные');return True
    def request(self,q):
        self.stop.wait(.04)
        self.record('SIM',q)
        if q in MASKS:return bytes.fromhex('41'+q[2:]+'FFFFFFFF')
        a=int(time.monotonic()*3)%38
        p={'010C':struct.pack('>H',(1200+a*10)*4),'0105':bytes([120]),'010D':bytes([35+a]),
           '0106':b'\x81','0107':b'\x82','010E':bytes([144+a]),'0110':b'\x02\x48',
           '0124':b'\x80\x00\x02\x00','0144':b'\x80\x00','0142':b'\x35\x20',
           '0103':b'\x02\x00','0114':b'\x7f\x80','2101':bytes(range(16))}.get(q,bytes([a+16]))
        return bytes.fromhex(('61' if q=='2101' else '41')+q[2:])+p

def detect(log,bus):
    profile=log.profile
    first=PROFILES[profile][1]
    # One physical target. Only two predefined tester identities, no address scanning.
    for src in (first,first^1):
        if log.stop.is_set():break
        log.phase('Инициализация K-Line · до 10 с')
        if not bus.initialize(src):
            log.record('INIT_FAILED')
            if log.stop.wait(2.7):break
            continue
        log.phase('Проверка ответов на стоянке')
        maps={}
        targets={'engine':['0100','0120','0140'],'hybrid':['01C0','0100'],'battery':['0180','01A0']}[profile]
        for q in targets:
            if log.stop.is_set():return []
            if profile=='engine' and q!='0100' and (not maps or not maps.get(int(q[2:],16)-32,0)&1):break
            data=ask(log,bus,q)
            if data is not None and len(data)==4:
                maps[int(q[2:],16)]=int.from_bytes(data,'big')
        live=[]
        order=list(log.plan)
        if not maps:
            order.remove('2101')
            order.insert(2,'2101')
        for q in order:
            if log.stop.is_set():return []
            pid=int(q[2:],16)
            mask=maps.get((pid-1)//32*32)
            if mask is not None and q!='2101' and not mask_has(mask,q) and not (profile=='engine' and q in ('010C','010D')):continue
            if q=='2101' and profile!='engine' and live:continue
            p=ask(log,bus,q)
            if p is not None:live.append(q)
        if live:return live
        if log.stop.wait(2.7):break
    return []

def ask(log,bus,q):
    log.controls()
    if log.stop.is_set():return None
    log.seq+=1
    start=log.ms()
    p=bus.request(q)
    now=log.ms()
    good=p and p[:2]==bytes((int(q[:2],16)+64,int(q[2:],16))) and len(p)>2
    if not good:
        log.record('NEGATIVE' if p else 'TIMEOUT',q,p or b'')
        with log.lock:log.data['fail']+=1
    elif q not in MASKS:
        raw=p[2:]
        val=physical(log.profile,q,raw)
        name,unit=PARAMS[q][:2] if val is not None else (q,'RAW')
        prev=log.prev.get(q)
        log.prev[q]=now
        log.samples.writerow([now,log.seq,q,hx(raw),val if val is not None else '',unit,now-start,now-prev if prev is not None else ''])
        with log.lock:
            st=log.data
            st['valid'][q]=[name,unit,val if val is not None else hx(raw),now,log.plan[q]]
            st['ok']+=1
            st['last']=now
            st['last_raw']=q+'   →   '+hx(p)
    log.stop.wait(.065)
    return p[2:] if good else None

def run(log,bus,seconds=0):
    bus.open()
    live=detect(log,bus)
    if log.stop.is_set():return
    if not live:raise RuntimeError('Нет данных. Поездку для записи не начинай. Сохрани ZIP со стоянки.')
    log.update(active=live.copy())
    log.phase('Проверяю устойчивость связи')
    due={q:0 for q in live};bad={q:0 for q in live}
    hits=0;bad_run=0;start=log.ms()
    while live and not log.stop.is_set():
        log.controls()
        if seconds and log.ms()-start>=seconds*1000:break
        q=min(live,key=due.get)
        if due[q]>log.ms():
            log.stop.wait(.025);continue
        issued=log.ms()
        data=ask(log,bus,q)
        if log.stop.is_set():break
        due[q]=issued+log.plan[q]
        if data is None:
            bad_run+=1;bad[q]+=1
            if bad[q]>=3:
                log.record('DISABLED',q)
                live.remove(q);log.update(active=live.copy())
            if bad_run>=5:raise RuntimeError('Связь потеряна. Повторный запуск только на стоянке.')
        else:
            hits+=1;bad[q]=bad_run=0
            if hits==3:
                message='ЗАПИСЬ · есть ответы'
                if all(log.data['valid'][k][1]=='RAW' for k in live):
                    message='ЗАПИСЬ · только RAW'
                log.update(ready=True);log.phase(message)
        if log.ms()-start>3000:
            print(f"\r{log.ms()/1000:.0f} s   OK {log.data['ok']}   {log.data['last_raw'][:50]:52}    Q = stop",end='',flush=True)
    if not live and not log.stop.is_set():raise RuntimeError('Поток остановился. Сохрани ZIP.')

def panel(log):
    html=(ROOT/'live.html').read_bytes()
    token='/'+secrets.token_urlsafe(18)+'/'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def send(self,b,typ):
            self.send_response(200);self.send_header('Content-Type',typ+'; charset=utf-8')
            self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(b)))
            self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Frame-Options','DENY')
            self.end_headers()
            try:self.wfile.write(b)
            except OSError:pass
        def do_GET(self):
            if self.path==token:self.send(html,'text/html')
            elif self.path==token+'live':self.send(log.snapshot(),'application/json')
            else:self.send_error(404)
        def do_POST(self):
            if self.headers.get('Origin')!=base or self.headers.get('X-Axis')!='local':
                return self.send_error(403)
            if self.path==token+'stop':log.stop.set()
            elif self.path.startswith(token+'M') and self.path[len(token):] in ('M1','M2','M3','M4'):
                log.mark(self.path[len(token):])
            else:return self.send_error(404)
            self.send(b'ok','text/plain')
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    base='http://127.0.0.1:'+str(server.server_port)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    print('Панель',base+token,flush=True)
    threading.Thread(target=webbrowser.open,args=(base+token,),daemon=True).start()
    return server

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('profile',choices=PROFILES)
    parser.add_argument('--demo',action='store_true')
    parser.add_argument('--no-ui',action='store_true')
    parser.add_argument('--seconds',type=int,default=0)
    a=parser.parse_args()
    log=Log(a.profile,demo=a.demo)
    server=None;status=0
    bus=(Demo if a.demo else Session)(a.profile,log.stop,log.record)
    try:
        if not a.no_ui:
            try:server=panel(log)
            except Exception as e:log.record('PANEL',note=str(e));print('Панель недоступна. Остановка по Q.')
        run(log,bus,a.seconds)
    except KeyboardInterrupt:log.stop.set()
    except Exception as e:
        status=1;log.phase('Ошибка · '+str(e))
    finally:
        try:bus.close()
        except Exception as e:log.record('CLOSE',note=str(e))
        if not status:log.phase('Завершено')
        if server:server.shutdown();server.server_close()
        log.finish()
    return status
if __name__=='__main__':sys.exit(main())

