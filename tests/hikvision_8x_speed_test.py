import argparse, ctypes as C, hashlib, json, os, pathlib, queue, subprocess, sys, threading, time
from collections import Counter
DLL = ''
DEFAULT = ''

def decode(src, dll, speed):
    search = os.add_dll_directory(str(dll.parent))
    lib=C.WinDLL(str(dll)); L=C.c_long; D=C.c_uint32
    class Frame(C.Structure):
        _fields_=[(n,L) for n in ('width','height','stamp','kind','rate')]+[('number',D)]
    CB=C.WINFUNCTYPE(None,L,C.c_void_p,L,C.POINTER(Frame),L,L)
    def bind(name,args,result=C.c_int):
        f=getattr(lib,'PlayM4_'+name); f.argtypes=args; f.restype=result; return f
    get=bind('GetPort',[C.POINTER(L)]); err=bind('GetLastError',[L],D)
    op=bind('OpenFile',[L,C.c_char_p]); close=bind('CloseFile',[L]); free=bind('FreePort',[L]); stop=bind('Stop',[L]); play=bind('Play',[L,C.c_void_p]); setcb=bind('SetDecCallBack',[L,CB]); total=bind('GetFileTotalFrames',[L],D); duration=bind('GetFileTime',[L],D)
    port=L(-1)
    if not get(C.byref(port)): raise RuntimeError('GetPort failed')
    def check(ok,name):
        if not ok: raise RuntimeError(f'{name}: SDK error {err(port)}')
    q=queue.Queue(120); cancel=threading.Event(); rows=[]; opened=playing=False
    @CB
    def cb(n,ptr,size,info,r1,r2):
        if cancel.is_set() or not ptr or not info: return
        try:
            f=info.contents
            if f.kind!=3: return
            w,h,r=int(f.width),int(f.height),int(f.rate)
            if not (0<w<=8192 and 0<h<=8192 and w%2==0 and h%2==0 and 1<=r<=120 and size==w*h*3//2): raise ValueError('Invalid frame metadata')
            item=(int(f.number),int(f.stamp),w,h,r,C.string_at(ptr,size),time.perf_counter())
            while not cancel.is_set():
                try: q.put(item,timeout=.2); break
                except queue.Full: pass
        except Exception as e:
            try: q.put_nowait(e)
            except queue.Full: pass
    try:
        check(op(port,str(src).encode('mbcs')),'OpenFile'); opened=True
        expected=int(total(port)); seconds=int(duration(port))
        check(setcb(port,cb),'SetDecCallBack'); start=time.perf_counter(); check(play(port,None),'Play'); playing=True
        accepted=0; fast_error=None
        if speed:
            fast=bind('Fast',[L])
            for attempt in range(speed):
                if not fast(port):
                    fast_error=int(err(port))
                    print(f'  Fast call {attempt+1} rejected: SDK error {fast_error}',file=sys.stderr,flush=True)
                    break
                accepted+=1
        last=start
        while True:
            try: item=q.get(timeout=3 if expected and len(rows)>=expected else 20)
            except queue.Empty: break
            if isinstance(item,Exception): raise item
            number,stamp,w,h,r,data,last=item
            rows.append([number,stamp,w,h,r,hashlib.sha256(data).hexdigest()])
            if len(rows)%300==0: print(f'  {len(rows)}/{expected}',file=sys.stderr,flush=True)
        if not rows: raise RuntimeError('No decoded frames')
        return {'speed':speed,'accepted_fast_calls':accepted,'fast_error':fast_error,'expected':expected,'duration':seconds,'processing_seconds':max(0,last-start),'frames':rows,'end_condition':'callback idle timeout'}
    finally:
        cancel.set()
        if playing: stop(port)
        if opened: close(port)
        free(port); search.close()

def main():
    p=argparse.ArgumentParser(); p.add_argument('--file',required=True); p.add_argument('--dll',required=True); p.add_argument('--worker',type=int,choices=range(7)); p.add_argument('--timeout',type=float,default=300); a=p.parse_args()
    src=pathlib.Path(a.file).resolve(strict=True); dll=pathlib.Path(a.dll).resolve(strict=True)
    if a.worker is not None:
        print(json.dumps(decode(src,dll,a.worker))); return
    report={'source':str(src),'baseline_speed':8,'runs':[]}; base=None
    for speed in range(3,7):
        label='Normal' if not speed else f'Fast +{speed} (requested {2**speed}x)'
        print(f'\n{label}: testing {src.name}',flush=True)
        try:
            result=subprocess.run([sys.executable,'-u',__file__,'--file',str(src),'--dll',str(dll),'--worker',str(speed)],stdout=subprocess.PIPE,text=True,timeout=a.timeout,check=True)
            run=json.loads(result.stdout); rows=run['frames']; count=len(rows); expected=run['expected']; elapsed=run['processing_seconds']; hashes=[r[5] for r in rows]
            print(f'  Decoded {count}/{expected}; {elapsed:.2f}s to last frame; {count/max(elapsed,.001):.1f} FPS')
            print(f"  Accepted Fast calls: {run['accepted_fast_calls']}/{speed}; SDK error: {run['fast_error']}")
            if speed==3: base=rows
            elif base is not None:
                bh=[r[5] for r in base]; bc=Counter(bh); hc=Counter(hashes)
                comparison={'identical_pixels_in_order':bh==hashes,'identical_numbers_and_timestamps_in_order':[r[:2] for r in base]==[r[:2] for r in rows],'missing_pixel_hash_occurrences':sum((bc-hc).values()),'extra_pixel_hash_occurrences':sum((hc-bc).values())}
                run['comparison']=comparison
                print('  '+json.dumps(comparison))
            report['runs'].append(run)
        except (subprocess.SubprocessError,ValueError) as e:
            print(f'  TEST FAILED: {e}'); report['runs'].append({'speed':speed,'error':str(e)})
    out=pathlib.Path(__file__).resolve().with_name('hikvision_8x_baseline_results.json'); out.write_text(json.dumps(report,indent=2),encoding='utf-8'); print(f'\nReport: {out}')
if __name__=='__main__': main()
