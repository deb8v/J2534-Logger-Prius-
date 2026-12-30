"""Scanmatik • PassThru 04.04. Fixed read-only NHW10 profiles."""
from __future__ import annotations

import ctypes as C
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time

U32=C.c_uint32
BITS=8*C.sizeof(C.c_void_p)


class Message(C.Structure):
    _fields_=[(name,U32) for name in ("ProtocolID","RxStatus","TxFlags","Timestamp",
                                       "DataSize","ExtraDataIndex")]+[("Data",C.c_ubyte*4128)]


@dataclass(frozen=True)
class Provider:
    ident: str
    name: str
    bits: int
    path: str


def bitness(path):
    with open(path,"rb") as f:
        if f.read(2)!=b"MZ":
            return 0
        f.seek(60)
        offset=struct.unpack("<I",f.read(4))[0]
        if offset>16*1024*1024:
            return 0
        f.seek(offset)
        if f.read(4)!=b"PE\0\0":
            return 0
        return {0x14c:32,0x8664:64}.get(struct.unpack("<H",f.read(2))[0],0)


def providers():
    if sys.platform!="win32":
        return []
    import winreg as reg
    out={}
    root=r"SOFTWARE\PassThruSupport.04.04"
    for view in (reg.KEY_WOW64_32KEY,reg.KEY_WOW64_64KEY):
        flags=reg.KEY_READ|view
        try:
            with reg.OpenKey(reg.HKEY_LOCAL_MACHINE,root,0,flags) as base:
                for i in range(reg.QueryInfoKey(base)[0]):
                    try:
                        key=reg.EnumKey(base,i)
                        with reg.OpenKey(base,key,0,flags) as sub:
                            try:
                                name=str(reg.QueryValueEx(sub,"Name")[0])[:100]
                            except OSError:
                                name=key[:100]
                            raw=reg.QueryValueEx(sub,"FunctionLibrary")[0]
                        if type(raw) is not str:
                            continue
                        file=Path(os.path.expandvars(raw.strip().strip('"')))
                        if not file.is_absolute() or file.drive.startswith("\\") or file.suffix.lower()!=".dll":
                            continue
                        size=bitness(file)
                        if not size:
                            continue
                        ident=hashlib.sha256(str(file).casefold().encode()).hexdigest()[:24]
                        out[ident]=Provider(ident,name,size,str(file))
                    except (OSError,ValueError,struct.error):
                        continue
        except OSError:
            continue
    return sorted(out.values(),key=lambda d:(not any(x in (d.name+d.path).lower()
                         for x in ("scanmatik","сканматик","smj2534")),d.bits!=BITS,d.name))


def bind(path):
    # FunctionLibrary comes only from the machine-wide 04.04 registry.
    lib=C.WinDLL(path)
    P=C.POINTER
    msg=P(Message)
    funcs={
        "Open":[C.c_void_p,P(U32)],
        "Close":[U32],
        "Connect":[U32,U32,U32,U32,P(U32)],
        "Disconnect":[U32],
        "StartMsgFilter":[U32,U32,msg,msg,msg,P(U32)],
        "StopMsgFilter":[U32,U32],
        "Ioctl":[U32,U32,C.c_void_p,C.c_void_p],
        "WriteMsgs":[U32,msg,P(U32),U32],
        "ReadMsgs":[U32,msg,P(U32),U32],
        "ReadVersion":[U32,C.c_char_p,C.c_char_p,C.c_char_p],
    }
    for key,args in funcs.items():
        name="PassThru"+key
        fn=getattr(lib,name,None)
        if fn is None and BITS==32:
            fn=getattr(lib,"_"+name+"@"+str(len(args)*4),None)
        if fn is None:
            raise ValueError(f"В DLL отсутствует {name}. Требуется API 04.04.")
        fn.argtypes=args
        fn.restype=C.c_int32
        setattr(lib,key,fn)
    return lib


def check(status,stage):
    if status:
        raise ValueError(f"J2534 · {stage} · код 0x{status & 0xffffffff:02X}. Проверьте драйвер, питание и другие программы.")



KWP=4
class Array(C.Structure):
    _fields_=[('size',U32),('data',C.POINTER(C.c_ubyte))]
class Config(C.Structure):
    _fields_=[('param',U32),('value',U32)]
class Configs(C.Structure):
    _fields_=[('size',U32),('data',C.POINTER(Config))]

# Minimum interval in ms per request. High-number IDs for HV and battery are exploratory.
PROFILES={
 'engine':(0x13,0xF1,{'010C':270,'010D':550,'0104':500,'010E':500,'0111':850,
     '0110':800,'0106':1250,'0107':6000,'0105':4000,'010F':7500,'0103':4000,
     '010B':1200,'0114':1300,'0124':1400,'0144':1900,'0142':7000,'2101':800}),
 'battery':(0xD5,0xF0,{'0191':550,'01A3':330,'01A4':2000,'01A5':2000,
     '01A6':2000,'01A7':2000,'01A8':2000,'01A9':2000,'01AA':2000,'01AB':2000,
     '01AC':2000,'01AD':2000,'01BC':5500,'2101':900}),
 'hybrid':(0x16,0xF0,{'01D1':500,'01D6':4000,'01D7':450,'010C':500,'010D':700,'2101':550})}
MASKS=('0100','0120','0140','0180','01A0','01C0')

def packet(b):
    x=Message()
    x.ProtocolID=KWP
    x.DataSize=len(b)
    x.Data[:len(b)]=b
    return x

def frame(profile,src,q):
    dst,_,requests=PROFILES[profile]
    if q not in requests and q not in MASKS or src not in (0xF0,0xF1):
        raise ValueError('Недопустимый запрос')
    return bytes((0x82,dst,src))+bytes.fromhex(q)

def decode(buf,tx):
    # Return only complete KWP data addressed to this tester. Never count local echo.
    if len(buf)<4 or buf==tx or buf[0]&0xC0 not in (0x80,0xC0) or buf[1:3]!=tx[2:0:-1]:
        return None
    n=buf[0]&63
    start=3 if n else 4
    if not n:n=buf[3]
    if n<3:return None
    end=start+n
    if len(buf)!=end and not (len(buf)==end+1 and sum(buf[:end])&255==buf[end]):
        return None
    p=buf[start:end]
    if p[:2]==bytes((tx[3]+64,tx[4])) or (len(p)==3 and p[:2]==bytes((127,tx[3]))):
        return p
    return None

def adapter():
    candidates=[d for d in providers() if any(k in (d.name+' '+d.path).lower()
                for k in ('scanmatik','сканматик','smj2534','sm3 ','sm3_','sm2 ','см3 '))]
    if not candidates:raise RuntimeError('Не найден Scanmatik J2534 04.04. Проверь установку драйвера SM3.')
    choices=[d for d in candidates if d.bits==BITS]
    if not choices:raise RuntimeError('Драйвер найден для Python '+str(candidates[0].bits)+' bit. Запусти через py -3-'+str(candidates[0].bits)+'.')
    choices.sort(key=lambda d: ('sm3 usb' not in d.name.lower(),'sm3' not in d.name.lower(),'usb' not in d.name.lower()))
    return choices[0]

class Session:
    def __init__(self,profile,stop,record):
        self.profile,self.stop,self.record=profile,stop,record
        self.device=self.channel=self.filter=None
        self.dll=None

    def open(self):
        driver=adapter()
        self.record('DRIVER',note=driver.name+' / '+str(driver.bits)+' bit')
        lib=self.dll=bind(driver.path)
        u=U32()
        check(lib.Open(None,C.byref(u)),'PassThruOpen')
        self.device=u.value

    def disconnect(self):
        if self.channel is not None:
            try:
                if self.filter is not None:self.dll.StopMsgFilter(self.channel,self.filter)
            finally:
                self.filter=None
                status=self.dll.Disconnect(self.channel)
                self.channel=None
                check(status,'Disconnect')

    def close(self):
        try:self.disconnect()
        finally:
            if self.device is not None:
                self.dll.Close(self.device)
                self.device=None

    def initialize(self,source):
        self.disconnect()
        self.src=source
        dest=PROFILES[self.profile][0]
        self.record('INIT',note=f'ISO14230 / slow / 9600 / {dest:02X} / tester {source:02X}')
        u=U32()
        # ISO9141_K_LINE_ONLY, checksums handled by J2534.
        status=self.dll.Connect(self.device,KWP,0x1000,9600,C.byref(u))
        if status in (0x06,0x01):
            status=self.dll.Connect(self.device,KWP,0,9600,C.byref(u))
        check(status,'Connect KWP 9600')
        ch=self.channel=u.value
        mask,pat=packet(b'\x00'),packet(b'\x00')
        check(self.dll.StartMsgFilter(ch,1,C.byref(mask),C.byref(pat),None,C.byref(u)),'Pass filter')
        self.filter=u.value
        # P4_MIN in 0.5 ms. If unavailable, keep adapter default.
        param=Config(0x0C,0 if source==0xf0 else 10)
        cfg=Configs(1,C.pointer(param))
        rc=self.dll.Ioctl(ch,2,C.byref(cfg),None)
        self.record('P4',note='default' if rc else str(param.value/2)+' ms')
        if self.stop.wait(.42):return False
        addr=(C.c_ubyte*1)(dest)
        keywords=(C.c_ubyte*64)()
        a,o=Array(1,addr),Array(64,keywords)
        rc=self.dll.Ioctl(ch,4,C.byref(a),C.byref(o))
        self.record('KEYS',buf=bytes(keywords[:min(64,o.size)]) if not rc else b'',note=f'rc={rc}')
        if rc:return False
        self.stop.wait(.085)
        return True

    def request(self,q):
        tx=frame(self.profile,self.src,q)
        msg=packet(tx)
        count=U32(1)
        self.record('TX',q,tx)
        check(self.dll.WriteMsgs(self.channel,C.byref(msg),C.byref(count),600),'WriteMsgs')
        if count.value!=1:raise IOError('Нет подтверждения передачи SM3')
        start=time.monotonic()
        limit=start+.6
        while not self.stop.is_set() and time.monotonic()<limit:
            rx=Message()
            count=U32(1)
            rc=self.dll.ReadMsgs(self.channel,C.byref(rx),C.byref(count),70)
            if rc not in (0,9,16):check(rc,'ReadMsgs')
            if count.value!=1 or not rx.DataSize:
                self.stop.wait(.003)
                continue
            data=bytes(rx.Data[:rx.DataSize])
            flag=rx.RxStatus
            p=decode(data,tx) if not flag & (1|2|8) and rx.ProtocolID==KWP else None
            self.record('RX' if p else 'OTHER',q,data,f'0x{flag:X}',rx.Timestamp)
            if p is None:continue
            if p[0]==127 and p[2]==0x78:
                limit=start+1.6
                continue
            return p
        return None

