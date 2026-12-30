"""Offline test with simulated J2534 responses. Does not open an adapter."""
from sm3 import Session,frame,decode,PROFILES,KWP
from logger import Log,physical,mask_has,run
from pathlib import Path
import tempfile,zipfile,json,unittest,threading

class FakeJ2534:
    def __init__(self):self.queue=[]
    def Connect(self,d,k,flags,baud,out):
        assert k==KWP and baud==9600
        out._obj.value=77
        return 0
    def StartMsgFilter(self,*args):return 0
    def StopMsgFilter(self,*args):return 0
    def Disconnect(self,*args):return 0
    def Close(self,*args):return 0
    def Ioctl(self,ch,code,inp,out):
        if code==4:
            assert inp._obj.data[0] in (0x13,0xD5,0x16)
            out._obj.size=2
        else:assert code==2
        return 0
    def WriteMsgs(self,ch,m,n,timeout):
        a=m._obj
        tx=bytes(a.Data[:a.DataSize])
        assert len(tx)==5 and tx[3] in (1,33)
        q=tx[3:].hex().upper()
        p={'0100':'410000180000','010C':'410C1770','010D':'410D25','2101':'610101020304',
           '0180':'418000008000','01A0':'41A000000000','0191':'41917C',
           '01C0':'41C000008000','01D1':'41D1AA'}.get(q,'7F'+q[:2]+'12')
        p=bytes.fromhex(p)
        self.queue=[tx,bytes([128+len(p),tx[2],tx[1]])+p]
        return 0
    def ReadMsgs(self,ch,m,n,timeout):
        a=m._obj
        p=self.queue.pop(0)
        a.ProtocolID=4;a.DataSize=len(p);a.Data[:len(p)]=p
        return 0

class SimSession(Session):
    def open(self):
        self.dll=FakeJ2534()
        self.device=123

class Test(unittest.TestCase):
    def test_packets(self):
        t=frame('engine',0xf1,'010C')
        self.assertEqual(t.hex(),'8213f1010c')
        for s in ('84f113410c1770','80f11304410c1770'):
            a=bytes.fromhex(s)
            self.assertEqual(decode(a,t),bytes.fromhex('410c1770'))
            self.assertEqual(decode(a+bytes([sum(a)&255]),t),bytes.fromhex('410c1770'))
            self.assertIsNone(decode(a[:-1],t))
        self.assertIsNone(decode(t,t))
        self.assertIsNone(decode(bytes.fromhex('84f116410c1770'),t))
        self.assertIsNone(decode(bytes.fromhex('84f113410d1770'),t))
        with self.assertRaises(ValueError):frame('engine',0xf1,'0400')
        self.assertTrue(mask_has(0x00100000,'010C'))
        self.assertEqual(physical('engine','010C',bytes.fromhex('1770')),1500)
        self.assertIsNone(physical('battery','0191',b'\x40'))
        self.assertIsNone(physical('engine','010C',b'\x40'))

    def test_logs(self):
        with tempfile.TemporaryDirectory() as root:
            for profile in PROFILES:
                l=Log(profile,Path(root),True)
                l.mark('M1')
                bus=SimSession(profile,l.stop,l.record)
                try:run(l,bus,2)
                finally:bus.close()
                with zipfile.ZipFile(l.finish()) as z:
                    state=json.loads(z.read('session.json'))
                    self.assertTrue(state['ready'])
                    self.assertEqual(state['mark'],1)
                    self.assertIn(b'OTHER',z.read('raw.csv'))
                    self.assertIn(b'RX',z.read('raw.csv'))
                    self.assertIn(b'M1',z.read('markers.csv'))
                    if profile=='engine':self.assertIn(b'1500',z.read('samples.csv'))
if __name__=='__main__':unittest.main()
