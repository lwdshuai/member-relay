"""腾讯 superplayer 8.5 cKey 纯 Python 生成器 (逆向自 superplayer-txv-light.js 1.80.0 iB)
- AES-128-CBC/Pkcs7, key/iv 硬编码 (逆向所得)
- 输出 "--01"+hex大写, 服务端 proxyhttp/getinfo 接受 (实测 em=0)
- 无任何外部依赖 (自带 AES)
"""
import json as _json, hashlib as _hashlib, time as _time, random as _random

_ck_key = bytes.fromhex("2a5aa60178aa6c8da662e443773a6c4e")
_ck_iv  = bytes.fromhex("cfac216faa2d396013575d4055c63350")
_ck_prefix = "--01"
_ck_chars = "ABCEFGHIJKLNOPQRSTVWXYZabcefgijklmnpqrsuvwxz0124679"

# ---- AES-128-CBC (pure python) ----
def _buildS():
    S=[0]*256; p=1;q=1; S[0]=0x63
    while True:
        p=p^((p<<1)&0xFF)^(0x1B if p&0x80 else 0); p&=0xFF
        q^=((q<<1)&0xFF); q&=0xFF; q^=((q<<2)&0xFF); q&=0xFF; q^=((q<<4)&0xFF); q&=0xFF
        if q&0x80: q^=0x09
        x=q^(((q<<1)|(q>>7))&0xFF)^(((q<<2)|(q>>6))&0xFF)^(((q<<3)|(q>>5))&0xFF)^(((q<<4)|(q>>4))&0xFF)
        S[p]=x^0x63
        if p==1: break
    return S
_S=_buildS()
def _xt(a): return ((a<<1)^0x1B)&0xFF if a&0x80 else (a<<1)&0xFF
def _gm(a,b):
    r=0
    for _ in range(8):
        if b&1:r^=a
        a=_xt(a);b>>=1
    return r
def _expand(key):
    w=[list(key[i:i+4]) for i in range(0,16,4)]
    rcon=[1,2,4,8,0x10,0x20,0x40,0x80,0x1B,0x36]
    for i in range(4,44):
        t=list(w[i-1])
        if i%4==0:
            t=t[1:]+t[:1]; t=[_S[b] for b in t]; t[0]^=rcon[i//4-1]
        w.append([w[i-4][j]^t[j] for j in range(4)])
    return [bytes(sum([w[r*4+c] for c in range(4)],[])) for r in range(11)]
def _enc(rk,blk):
    st=[blk[i]^rk[0][i] for i in range(16)]
    for rnd in range(1,11):
        st=[_S[b] for b in st]
        t=st[:]
        for r in range(1,4):
            row=[t[4*c+r] for c in range(4)]; row=row[r:]+row[:r]
            for c in range(4): st[4*c+r]=row[c]
        if rnd!=10:
            for c in range(4):
                a=st[4*c:4*c+4]
                st[4*c]=_gm(a[0],2)^_gm(a[1],3)^a[2]^a[3]
                st[4*c+1]=a[0]^_gm(a[1],2)^_gm(a[2],3)^a[3]
                st[4*c+2]=a[0]^a[1]^_gm(a[2],2)^_gm(a[3],3)
                st[4*c+3]=_gm(a[0],3)^a[1]^a[2]^_gm(a[3],2)
        st=[st[i]^rk[rnd][i] for i in range(16)]
    return bytes(st)
def _aes_cbc(key,iv,data):
    rk=_expand(key)
    if len(data)%16:
        p=16-len(data)%16; data+=bytes([p])*p
    out=bytearray();prev=iv
    for i in range(0,len(data),16):
        b=bytes(data[i+j]^prev[j] for j in range(16)); e=_enc(rk,b); out+=e; prev=e
    return bytes(out)

def gen_ckey(vid, guid, appver="1.80.0", platform="10201", ts=None, h38="", sj="", bj=""):
    """生成 8.5 cKey ("--01"+hex大写)。返回 (cKey, plaintext_dict)。"""
    ts=str(ts or int(_time.time()))
    r11="".join(_random.choice(_ck_chars) for _ in range(11))
    m8=_hashlib.md5((r11+"1234").encode()).hexdigest()[:8]
    E={"vid":vid,"sdkVer":"1.0.1","nonce":r11,"rand":m8,"appVer":appver,
       "guid":guid,"platform":platform,"ts":ts,"h38":h38,"sj":sj,"bj":bj,"os":"{}"}
    js=_json.dumps(E,separators=(",",":"),ensure_ascii=False).encode()
    ct=_aes_cbc(_ck_key,_ck_iv,js)
    return _ck_prefix+ct.hex().upper(), E

if __name__=="__main__":
    import urllib.request,urllib.parse,re
    print("SELF-TEST gen:", gen_ckey("f4102veedj5","a427fd0c96051acf")[0][:60],"...")
    ck,E=gen_ckey("f4102veedj5","a427fd0c96051acf")
    vp={"vid":"f4102veedj5","cKey":ck,"guid":"a427fd0c96051acf","platform":"10201","sdtfrom":"v1010","appVer":"1.80.0","encryptVer":"8.5","dtype":"3","defn":"","clip":"4","charge":"0","defnpayver":"3","host":"v.qq.com","refer":"https://v.qq.com/","sphttps":"1","sphls":"6"}
    q=dict(vp);q["otype"]="xml";q["tm"]=str(int(__import__("time").time()));q["flowid"]="%032x"%__import__("random").getrandbits(128)
    body=_json.dumps({"buid":"onlyvinfo","vinfoparam":urllib.parse.urlencode(q)}).encode()
    hdr={"Content-Type":"application/json","Referer":"https://v.qq.com/","Origin":"https://v.qq.com","User-Agent":"Mozilla/5.0"}
    r=urllib.request.urlopen(urllib.request.Request("https://vd6.l.qq.com/proxyhttp",data=body,headers=hdr),timeout=15).read().decode("utf-8","replace")
    v=_json.loads(r).get("vinfo","")
    em=re.search(r'<em>(-?\d+)</em>',v if isinstance(v,str) else "")
    print("server em =", em and em.group(1), " urls:", len(re.findall(r'<url>',v if isinstance(v,str) else "")))
