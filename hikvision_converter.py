import sqlite3, datetime, re, uuid, tempfile, math, statistics
import argparse, ctypes as C, os, pathlib, shutil, subprocess, sys, time, queue, threading, json, traceback
ROOT = ''
DLL = ''
VERSION = '1.0.0'

def app_directory():
    return pathlib.Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent

def media_tool(name):
    filename = name + '.exe' if os.name == 'nt' else name
    for folder in (app_directory() / 'tools', app_directory()):
        candidate = folder / filename
        if candidate.is_file(): return str(candidate)
    return shutil.which(filename) or shutil.which(name)

def require_media_tool(name):
    found = media_tool(name)
    if not found: raise RuntimeError(f'{name} not found. Put {name}.exe in the tools folder beside the application or add it to PATH.')
    return found


# Resource protection: psutil is required, rather than silently running unmonitored.
PROFILES = {'Conservative': (4, 3), 'Balanced': (8, 4), 'Maximum performance': (32, 4)}

def browse_start(*candidates):
    """Use the selected directory itself, or the nearest existing parent."""
    for candidate in candidates:
        if not candidate or not str(candidate).strip():
            continue
        try:
            folder=pathlib.Path(str(candidate).strip()).expanduser().resolve()
            for directory in (folder, *folder.parents):
                if directory.is_dir():
                    return os.path.normpath(str(directory))
        except (OSError, ValueError):
            continue
    return os.path.normpath(str(pathlib.Path.home()))

def atomic_json(path, data):
    path=pathlib.Path(path)
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_text(json.dumps(data),encoding='utf-8')
        for attempt in range(8):
            try:
                os.replace(tmp,path)
                return
            except OSError as e:
                if not (isinstance(e,PermissionError) or getattr(e,'winerror',None) in (5,32,33)) or attempt==7:
                    raise
                time.sleep(min(.02*2**attempt,.15))
    finally:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass

def resource_action(m):
    if m['ram_free'] < max(2*1024**3, .08*m['ram_total']) or m['commit_pct'] >= 95 or m.get('vram_pct',0)>=95:
        return 'critical'
    if m['cpu'] >= 85 or m['ram_free'] < max(4*1024**3,.20*m['ram_total']) or m['commit_pct']>=85 or m.get('vram_pct',0)>=75 or m.get('encoder_pct',0)>=95:
        return 'hold'
    return 'ok'

def pressure_reasons(m):
    reasons=[]
    if m['cpu']>=85: reasons.append('CPU >= 85%')
    if m['ram_free']<max(4*1024**3,.20*m['ram_total']): reasons.append('RAM reserve low')
    if m['commit_pct']>=85: reasons.append('commit >= 85%')
    if m.get('vram_pct',0)>=75: reasons.append('VRAM >= 75%')
    if m.get('encoder_pct',0)>=95: reasons.append('NVENC >= 95%')
    if m.get('gpu_error'): reasons.append('GPU telemetry unavailable')
    return reasons

# Shared pressure blocks both encoders; GPU-only pressure blocks NVENC only.
def launch_pressure(m):
    shared = (m['cpu'] >= 85 or m['ram_free'] < max(4*1024**3,.20*m['ram_total']) or m['commit_pct'] >= 85)
    gpu = bool(m.get('gpu_error') or m.get('vram_pct',0)>=75 or m.get('encoder_pct',0)>=95)
    if m.get('action')=='critical' or m.get('gpu_error'):
        return True, True
    return shared, gpu

def pick_worker_job(pending, used, g, c, total_cap):
    if sum(used.values()) >= total_cap: return None
    caps={'nvenc':g,'cpu':c}
    # Fill each allocation proportionally; ties favor GPU, not GPU monopolization.
    order=sorted((e for e in caps if used[e]<caps[e]),key=lambda e: used[e]/caps[e])
    for enc in order:
        for job in pending:
            if job[1]==enc: return job,enc
        for job in pending:
            if job[1] is None: return job,enc
    return None

def windows_commit():
    # GetPerformanceInfo returns page counts, including the actual system commit limit.
    class Perf(C.Structure):
        _fields_=[('cb',C.c_ulong)]+[(n,C.c_size_t) for n in ('CommitTotal','CommitLimit','CommitPeak','PhysicalTotal','PhysicalAvailable','SystemCache','KernelTotal','KernelPaged','KernelNonpaged','PageSize')]+[(n,C.c_ulong) for n in ('HandleCount','ProcessCount','ThreadCount')]
    p=Perf(); p.cb=C.sizeof(p)
    if not C.WinDLL('psapi').GetPerformanceInfo(C.byref(p),p.cb) or not p.CommitLimit: raise RuntimeError('Cannot read Windows commit counters')
    return 100*p.CommitTotal/p.CommitLimit

def watchdog(folder, parent):
    import psutil
    folder=pathlib.Path(folder); state=folder/'state.json'; report=folder/'metrics.json'; emergency=folder/'emergency.json'
    owner=psutil.Process(parent); owner_created=owner.create_time(); psutil.cpu_percent(None)
    gpu_tool=shutil.which('nvidia-smi'); last={}; high=0; gpu_fail=0
    def terminate_workers(info):
        for item in info.get('workers',[]):
            try:
                proc=psutil.Process(item['pid'])
                if abs(proc.create_time()-item['created'])>.1: continue
                children=proc.children(recursive=True)
                # Stop the producer first, then its existing children.
                proc.kill()
                for child in reversed(children):
                    try: child.kill()
                    except psutil.Error: pass
            except psutil.Error: pass
    with (folder/'resources.jsonl').open('a',encoding='utf-8',buffering=1) as log:
        while not (folder/'done').exists():
            try: last=json.loads(state.read_text(encoding='utf-8'))
            except (OSError,ValueError): pass
            try: alive=owner.is_running() and owner.create_time()==owner_created
            except psutil.Error: alive=False
            if not alive: terminate_workers(last); return
            reason=None
            try:
                vm=psutil.virtual_memory(); m=dict(stamp=now(),time=time.time(),cpu=psutil.cpu_percent(None),ram_free=vm.available,ram_total=vm.total,commit_pct=windows_commit(),workers=len(last.get('workers',[])))
                if last.get('gpu'):
                    try:
                        if not gpu_tool: raise RuntimeError('nvidia-smi not found')
                        r=subprocess.run([gpu_tool,'--query-gpu=index,memory.used,memory.total,utilization.gpu,utilization.encoder,temperature.gpu','--format=csv,noheader,nounits','-i','0'],capture_output=True,text=True,timeout=2,creationflags=0x08000000)
                        if r.returncode: raise RuntimeError(r.stderr.strip())
                        _,used,total,util,enc,temp=[float(x.strip()) for x in r.stdout.strip().split(',')]; m.update(vram_pct=100*used/total,gpu_pct=util,encoder_pct=enc,gpu_temp=temp); gpu_fail=0
                    except Exception as e: gpu_fail+=1; m['gpu_error']=str(e)
                m['action']=resource_action(m)
                if gpu_fail: m['action']='hold' if m['action']!='critical' else 'critical'
                high=high+1 if m['action']=='critical' else 0
                if high>=2: reason='Critical resource pressure'
                if gpu_fail>=3: reason='GPU telemetry unavailable or stalled'
                if last.get('workers') and time.time()-last.get('heartbeat',0)>30: reason='Converter heartbeat stalled'
                if any(time.time()-w.get('last_progress',time.time())>120 for w in last.get('workers',[])): reason='Worker produced no progress for 120 seconds'
                if m.get('gpu_temp',0)>=90: reason='GPU temperature reached emergency threshold'
                if reason: m['action']='critical'; m['reason']=reason
                log.write(json.dumps(m)+'\n'); log.flush(); os.fsync(log.fileno()); atomic_json(report,m)
            except Exception as e:
                reason='Resource monitor error: '+str(e)
            if reason:
                try: atomic_json(emergency,dict(reason=reason,time=time.time()))
                finally: terminate_workers(last)
                return
            time.sleep(1)


def convert(src, dst, dll, encoder, speed=0, threshold=97):
    search = os.add_dll_directory(str(dll.parent))
    lib = C.WinDLL(str(dll),winmode=0x1100); L=C.c_long; D=C.c_uint32
    class Frame(C.Structure):
        _fields_=[(n,L) for n in ('width','height','stamp','kind','rate')]+[('number',D)]
    CB=C.WINFUNCTYPE(None,L,C.c_void_p,L,C.POINTER(Frame),L,L)
    def bind(name,args,result=C.c_int):
        f=getattr(lib,'PlayM4_'+name); f.argtypes=args; f.restype=result; return f
    getport=bind('GetPort',[C.POINTER(L)]); err=bind('GetLastError',[L],D)
    op=bind('OpenFile',[L,C.c_char_p]); close=bind('CloseFile',[L]); free=bind('FreePort',[L])
    setcb=bind('SetDecCallBack',[L,CB]); play=bind('Play',[L,C.c_void_p]); stop=bind('Stop',[L])
    total=bind('GetFileTotalFrames',[L],D); duration=bind('GetFileTime',[L],D)
    port=L(-1)
    if not getport(C.byref(port)): raise RuntimeError('GetPort failed')
    def check(ok,name):
        if not ok: raise RuntimeError(f'{name}: SDK error {err(port)}')
    q=queue.Queue(maxsize=8); cancel=threading.Event(); opened=playing=False; proc=None; count=0; shape=None
    @CB
    def cb(n,ptr,size,info,r1,r2):
        if cancel.is_set() or not ptr or not info: return
        try:
            f=info.contents
            if f.kind!=3: return
            w,h,r=int(f.width),int(f.height),int(f.rate)
            if not (0<w<=8192 and 0<h<=8192 and w%2==0 and h%2==0 and 1<=r<=120 and size==w*h*3//2): raise ValueError('Invalid frame metadata')
            # Bound queued bytes as well as frame count (approximately 32 MiB).
            while q.qsize() >= max(1,min(8,32*1024**2//size)) and not cancel.wait(.005): pass
            if cancel.is_set(): return
            item=((w,h,r),C.string_at(ptr,size))
            while not cancel.is_set():
                try: q.put(item,timeout=.2); break
                except queue.Full: pass
        except Exception as e:
            try: q.put_nowait(e)
            except queue.Full: pass
    try:
        check(op(port,str(src).encode('mbcs')),'OpenFile'); opened=True
        expected=int(total(port)); seconds=int(duration(port))
        print(f'SDK: {expected} frames, {seconds} seconds',flush=True)
        check(setcb(port,cb),'SetDecCallBack'); check(play(port,None),'Play'); playing=True
        if speed:
            fast=bind('Fast',[L])
            for i in range(speed):
                if not fast(port): raise RuntimeError(f'Decoder acceleration rejected: Fast call {i+1}/{speed}, SDK error {err(port)}')
        print(f'Decoder speed accepted: {2**speed}× ({speed}/{speed} Fast calls)',flush=True)
        while True:
            try: item=q.get(timeout=3 if expected and count>=expected else 20)
            except queue.Empty:
                if count and expected and count*100 >= expected*threshold and (threshold != 100 or count == expected): break
                raise RuntimeError(f'Decoder stopped at {count}/{expected} frames')
            if isinstance(item,Exception): raise item
            fmt,data=item
            if proc is None:
                shape=fmt; w,h,r=fmt
                print(f'Decoding {w}x{h} at {r} fps',flush=True)
                proc=subprocess.Popen([require_media_tool('ffmpeg'),'-nostdin','-y','-hide_banner','-loglevel','error','-f','rawvideo','-pixel_format','yuv420p','-video_size',f'{w}x{h}','-framerate',str(r),'-i','pipe:0','-an','-c:v',*( ['h264_nvenc','-preset','p5','-rc','vbr','-cq','18','-b:v','0'] if encoder=='nvenc' else ['libx264','-preset','fast','-crf','18'] ),'-movflags','+faststart',str(dst)],stdin=subprocess.PIPE,creationflags=0x08000000)
            if fmt!=shape: raise RuntimeError('Frame format changed')
            y=w*h; uv=y//4
            proc.stdin.write(data[:y]+data[y+uv:]+data[y:y+uv]); count+=1
            if count%30==0: print(f'  {count}/{expected} frames',flush=True)
        if not expected or expected==0xffffffff: raise RuntimeError("Invalid SDK frame count")
        if not count: raise RuntimeError('No decoded video')
        if expected and (count*100 < expected*threshold or (threshold == 100 and count != expected)): raise RuntimeError(f'Frame count mismatch: {count}/{expected}')
    finally:
        cancel.set()
        if playing: stop(port)
        if opened: close(port)
        free(port)
        if proc:
            try: proc.stdin.close()
            finally:
                try: rc=proc.wait(timeout=60)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait(); raise
            if rc: raise RuntimeError(f'FFmpeg exit {rc}')
    probe=json.loads(subprocess.check_output([require_media_tool('ffprobe'),'-v','error','-select_streams','v:0','-show_entries','stream=nb_frames,codec_name','-of','json',str(dst)],creationflags=0x08000000))
    s=probe['streams'][0]
    if int(s['nb_frames'])!=count or s['codec_name']!='h264': raise RuntimeError('Output verification failed')
    print(f'Verified {count} frames',flush=True)
    if expected and count != expected:
        print(f'RECOVERED: {count}/{expected} frames; {count/expected*100:.2f}% of SDK count',flush=True)


def gpu_capacity_error(detail):
    text=detail.lower()
    return any(x in text for x in ('openencodesessionex failed', 'openencodesession failed', 'too many concurrent sessions', 'maximum number of concurrent sessions', 'no free encode sessions', 'session limit', 'incompatible client key'))

def gpu_encoder_error(detail):
    text=detail.lower()
    return gpu_capacity_error(text) or any(x in text for x in ('no capable devices found', 'cannot load nvcuda', 'cannot load nvencodeapi', 'driver does not support the required nvenc', 'nvenc initialization failed', 'initializeencoder failed', 'unsupported device'))

def next_gpu_limit(current, launched_limit):
    # Failures from the same earlier concurrency wave must not cause repeated cuts.
    return max(1,current//2) if launched_limit == current else current

def now(): return datetime.datetime.now().astimezone().isoformat(timespec='seconds')
def signature(p):
    st=p.stat(); return f'{st.st_size}:{st.st_mtime_ns}'
def metadata(files,dll):
    result={}
    with os.add_dll_directory(str(dll.parent)):
        lib=C.WinDLL(str(dll),winmode=0x1100); L=C.c_long; D=C.c_uint32
        def bind(name,args,rest=C.c_int):
            f=getattr(lib,'PlayM4_'+name); f.argtypes=args; f.restype=rest; return f
        get=bind('GetPort',[C.POINTER(L)]); op=bind('OpenFile',[L,C.c_char_p]); close=bind('CloseFile',[L]); free=bind('FreePort',[L]); frames=bind('GetFileTotalFrames',[L],D); dur=bind('GetFileTime',[L],D)
        for f in files:
            port=L(-1); acquired=opened=False
            try:
                acquired=bool(get(C.byref(port)))
                if not acquired: raise RuntimeError('GetPort failed')
                opened=bool(op(port,str(f).encode('mbcs')))
                if not opened: raise RuntimeError('OpenFile failed')
                n=int(frames(port)); d=int(dur(port))
                if n in (0,0xffffffff): raise RuntimeError('Invalid frame count')
                result[str(f)]=(n,d if d!=0xffffffff else 0,'')
            except Exception as e: result[str(f)]=(0,0,str(e))
            finally:
                if opened: close(port)
                if acquired: free(port)
    return result

def probe(path,decode=False):
    args=[require_media_tool('ffprobe'),'-v','error','-select_streams','v:0']
    if decode: args+=['-count_frames']
    args+=['-show_entries','stream=codec_name,nb_frames,nb_read_frames,width,height','-of','json',str(path)]
    r=subprocess.run(args,capture_output=True,text=True,timeout=120,creationflags=0x08000000)
    if r.returncode or r.stderr.strip(): raise RuntimeError(r.stderr.strip() or 'Probe failed')
    v=json.loads(r.stdout)['streams'][0]; n=int(v['nb_read_frames' if decode else 'nb_frames'])
    if n<=0 or v['codec_name']!='h264': raise RuntimeError('Not a usable H.264 output')
    return n


def child_command(*args):
    exe=pathlib.Path(sys.executable)
    if getattr(sys,'frozen',False): return [str(exe),*map(str,args)]
    if exe.name.lower()=='pythonw.exe': exe=exe.with_name('python.exe')
    return [str(exe),'-u',str(pathlib.Path(__file__).resolve()),*map(str,args)]

def sdk_inventory(folder):
    return tuple(sorted((p.name.lower(),p.stat().st_size,p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file() and p.suffix.lower() in ('.dll','.manifest')))

def sdk_check_worker(request, response):
    req=json.loads(pathlib.Path(request).read_text(encoding='utf-8')); dll=pathlib.Path(req['dll']); files=[pathlib.Path(f) for f in req['files']]
    with os.add_dll_directory(str(dll.parent)):
        lib=C.WinDLL(str(dll),winmode=0x1100)
        for name in ('GetPort','FreePort','OpenFile','CloseFile','GetFileTotalFrames','GetFileTime','GetLastError','SetDecCallBack','Play','Stop','Fast'):
            getattr(lib,'PlayM4_'+name)
        result=metadata(files,dll) if files else {}
        usable=[p for p in files if result[str(p)][0]>0]
        sample=None
        if files:
            if not usable: raise RuntimeError('SDK loaded but none of the selected recordings could be opened.')
            p=min(usable,key=lambda p:result[str(p)][0]); sample=check_first_frame(p,dll)
        pathlib.Path(response).write_text(json.dumps({'metadata':result,'sample':sample}),encoding='utf-8')

def isolated_sdk_check(dll, files):
    with tempfile.TemporaryDirectory(prefix='hik_sdk_') as td:
        req=pathlib.Path(td)/'request.json'; res=pathlib.Path(td)/'response.json'
        req.write_text(json.dumps({'dll':str(dll),'files':[str(f) for f in files]}),encoding='utf-8')
        p=subprocess.run(child_command('--sdk-check',req,res),cwd=str(dll.parent),capture_output=True,encoding='utf-8',errors='replace',timeout=90,creationflags=0x08000000,env={**os.environ,'PYTHONIOENCODING':'utf-8'})
        if p.returncode or not res.is_file(): raise RuntimeError((p.stderr or p.stdout or f'SDK worker exited {p.returncode}').strip())
        return json.loads(res.read_text(encoding='utf-8'))

def check_first_frame(src, dll):
    speed=0
    search = os.add_dll_directory(str(dll.parent))
    print("Loading: "+str(dll), flush=True)
    lib=C.WinDLL(str(dll), winmode=0x1100); L=C.c_long; D=C.c_uint32
    print("DLL loaded successfully", flush=True)
    modules=set()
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
    q=queue.Queue(8); cancel=threading.Event(); rows=[]; opened=playing=False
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
        print(f"Metadata: {expected} frames, {seconds} seconds", flush=True)
        if expected in (0,0xffffffff): raise RuntimeError("Invalid frame count")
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
            rows.append([number,stamp,w,h,r,len(data)])
            if len(rows)==1:
                print(f"First frame: {w}x{h}, {r} fps", flush=True)
                pass
            if rows: break
            if len(rows)%300==0: print(f'  {len(rows)}/{expected}',file=sys.stderr,flush=True)
        if not rows: raise RuntimeError('No decoded frames')
        pass
        return {'file':str(src),'expected':expected,'width':rows[0][2],'height':rows[0][3],'fps':rows[0][4]}
    finally:
        cancel.set()
        if playing: stop(port)
        if opened: close(port)
        free(port); search.close()

def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    from collections import Counter
    root=tk.Tk(); root.title('Hikvision Converter ' + VERSION); root.geometry('1450x820'); root.minsize(1000,650)
    try: root.iconbitmap(str(pathlib.Path(getattr(sys,'_MEIPASS',app_directory()))/'converter.ico'))
    except (OSError,tk.TclError): pass
    local=pathlib.Path(os.getenv('LOCALAPPDATA',str(pathlib.Path.home())))/'HikvisionBatchConverter'; local.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(local/'history.sqlite3'); db.execute('CREATE TABLE IF NOT EXISTS history (src TEXT, dst TEXT, ss TEXT, ds TEXT, expected INTEGER, actual INTEGER, verified TEXT, status TEXT, detail TEXT, PRIMARY KEY(src,dst))'); db.execute('CREATE TABLE IF NOT EXISTS attempts (stamp TEXT, src TEXT, encoder TEXT, speed INTEGER, workers TEXT, seconds REAL, frames INTEGER, result TEXT, detail TEXT)'); db.execute('CREATE TABLE IF NOT EXISTS rates (config TEXT, fps REAL, stamp TEXT)'); db.commit()
    statefile=local/'session.json'
    try: saved=json.loads(statefile.read_text(encoding='utf-8'))
    except Exception: saved={}
    source=tk.StringVar(value=saved.get('source',ROOT)); dllpath=tk.StringVar(value=saved.get('sdk_folder',str(app_directory()/'sdk') if (app_directory()/'sdk'/'PlayCtrl.dll').is_file() else '')); gpu=tk.IntVar(value=saved.get('gpu',4)); cpu=tk.IntVar(value=saved.get('cpu',0)); speed=tk.StringVar(value=saved.get('speed','8×')); threshold=tk.IntVar(value=saved.get('threshold',97)); fallback=tk.BooleanVar(value=saved.get('fallback',True)); filt=tk.StringVar(value='All'); status=tk.StringVar(value='Ready'); eta=tk.StringVar(value=''); records={}; selected_files=[]; active={}; pending=[]; events=queue.Queue(); running=False; paused=False; closing=False; stopping=False; busy=False; config=None; scanned_settings=None; started=0; completed_frames=0; batch_total=0; benchmark=False; benchdir=None; session_lock=None; sort_reverse={}
    monitor_text=tk.StringVar(value='Resource protection ready'); protection_state=tk.StringVar(value='IDLE | Monitoring begins when conversion starts'); watch=None; watchfolder=None
    def publish():
        if watchfolder is not None:
            atomic_json(watchfolder/'state.json',dict(heartbeat=time.time(),gpu=bool(config and config['g']),workers=[dict(pid=a['p'].pid,created=a['created'],last_progress=a['last_progress']) for a in active.values()]))
    def finish_watch():
        nonlocal watch,watchfolder
        if watchfolder is not None: (watchfolder/'done').touch()
        watch=None; watchfolder=None
    sdk_status=tk.StringVar(value='SDK: not validated'); validated_inventory=None
    def selected_dll():
        if not dllpath.get().strip(): raise ValueError('Select the Hikvision SDK folder first.')
        folder=pathlib.Path(dllpath.get()).resolve(strict=True)
        dll=folder/'PlayCtrl.dll'
        if not dll.is_file(): raise FileNotFoundError('PlayCtrl.dll is missing from '+str(folder))
        return dll
    def invalidate_sdk(*_):
        nonlocal validated_inventory,scanned_settings
        validated_inventory=None; scanned_settings=None; sdk_status.set('SDK: not validated')
    dllpath.trace_add('write',invalidate_sdk)
    def validate_sdk_folder():
        nonlocal busy,validated_inventory,scanned_settings
        if busy or running: return
        if not dllpath.get().strip():
            sdk_status.set('SDK: choose a folder to validate'); return
        invalidate_sdk(); busy=True; controls(); sdk_status.set('SDK: checking DLL loading and exports…'); root.update_idletasks()
        try:
            dll=selected_dll(); isolated_sdk_check(dll,[]); sdk_status.set('SDK: load and API check passed — scan source to test decoding'); save()
        except Exception as e:
            sdk_status.set('SDK: FAILED'); messagebox.showerror('SDK validation',str(e))
        finally: busy=False; controls()
    def choose_sdk():
        p=filedialog.askdirectory(initialdir=browse_start(dllpath.get(), app_directory() / "sdk", app_directory()))
        if p:
            dllpath.set(p); save()
    output=tk.StringVar(value=saved.get("output", ""))
    def save():
        data=dict(output=output.get(),source=source.get(),sdk_folder=dllpath.get(),gpu=gpu.get(),cpu=cpu.get(),speed=speed.get(),threshold=threshold.get(),fallback=fallback.get(),queue=[str(records[k]['src']) for k in dict.fromkeys([*active,*[x[0] for x in pending]]) if k in records] if running and not benchmark else saved.get('queue',[]),selected=[str(x) for x in selected_files]); tmp=statefile.with_suffix('.tmp'); tmp.write_text(json.dumps(data),encoding='utf-8'); tmp.replace(statefile); saved.update(data)
    def base_out():
        if not source.get().strip(): raise ValueError('Choose a source folder first.')
        b=pathlib.Path(source.get()).resolve();
        if not b.is_dir() or b==b.parent: raise ValueError('Choose a source subfolder, not a drive root.') 
        out=pathlib.Path(output.get().strip()).resolve() if output.get().strip() else b.with_name(b.name+' - Converted')
        if out.is_relative_to(b) or b.is_relative_to(out): raise ValueError('Output must be outside the source archive and not an ancestor of it.')
        return b,out
    def log(msg):
        logbox.configure(state='normal'); logbox.insert('end',msg+'\n'); logbox.see('end'); logbox.configure(state='disabled')
        if config and running and not benchmark:
            try:
                with (config['out']/'conversion_log.txt').open('a',encoding='utf-8') as f: f.write(now()+' '+msg+'\n')
            except OSError: pass
    def row(k):
        r=records[k]; vals=(r['rel'],r['status'],r['frames'] or '—',r['duration'] or '—',r.get('progress',''),r.get('verified',''),r.get('detail',''))
        if filt.get()=='All' or filt.get()==r['status']:
            if tree.exists(k): tree.item(k,values=vals)
            else: tree.insert('','end',iid=k,values=vals)
        elif tree.exists(k): tree.delete(k)
    def settings():
        g,c=int(gpu.get()),int(cpu.get()); sp=['1×','2×','4×','8×','16×'].index(speed.get()); t=int(threshold.get())
        if not (0<=g<=16 and 0<=c<=32 and 1<=g+c<=32 and 1<=t<=100): raise ValueError('Choose 1–32 total workers, at most 16 GPU, and recovery 1–100%.')
        return g,c,sp,t
    def ratekey(g,c,sp): return f'{g}:{c}:{sp}'
    def estimate(keys):
        try: g,c,sp,t=settings()
        except Exception: return 'Invalid settings'
        rs=[records[k] for k in keys]; frames=sum(r['frames'] for r in rs); dur=sum(r['duration'] or r['frames']/15 for r in rs); n=g+c
        samples=[x[0] for x in db.execute('SELECT fps FROM rates WHERE config=? ORDER BY rowid DESC LIMIT 5',(ratekey(g,c,sp),)) if x[0]>0]
        if samples: sec=frames/statistics.median(samples); basis='measured history'
        else: sec=max(dur/(n*2**sp),max((r['duration'] or r['frames']/15 for r in rs),default=0)/2**sp)+len(rs)*3/n; basis='ideal decoder + estimated overhead'
        unknown=sum(not r['frames'] for r in rs)
        return f'{frames:,} expected frames | ETA ~{sec/60:.1f} min ({basis})'+(f' | {unknown} unknown' if unknown else '')
    def summary():
        counts=Counter(r['status'] for r in records.values()); done=sum(counts[x] for x in ('Verified','Recovered','Existing')); status.set(f'{len(records)} files | {done} outputs | {counts["Running"]} running | {counts["Pending"]} pending | {counts["Failed"]} failed'+(' | PAUSED (queue)' if paused else '')); progress.configure(maximum=max(1,len(records)),value=done)
        if running:
            used=Counter(a['enc'] for a in active.values()); status.set(status.get()+f' | GPU {used["nvenc"]}/{min(config["effective_g"],config["resource_g"])} (requested {config["g"]}) | CPU {used["cpu"]}/{config["c"]}')
            elapsed=max(.01,time.monotonic()-started); current=completed_frames+sum(records[k].get('count',0) for k in active); rate=current/elapsed; remaining=max(0,batch_total-current); eta.set(f'{rate:.1f} aggregate FPS | elapsed {elapsed:.1f}s | ETA {remaining/rate/60:.1f} min' if rate else 'Measuring throughput…')
        else: eta.set(estimate([k for k,r in records.items() if r['status'] in ('Pending','Failed')]))
    def historical(out):
        hist={}; path=out/'conversion_log.txt'
        if path.exists():
            for line in path.read_text(encoding='utf-8',errors='replace').splitlines():
                m=re.search(r'(?:^|\] )(?:OK: |OK |Converted: |Recovered: )(.+?\.mp4)(?:\s*\||$)',line,re.I)
                if m: hist[os.path.normcase(m[1])]=line
        return hist
    def scan():
        nonlocal busy,scanned_settings,validated_inventory
        if running or busy: return
        if not source.get().strip() or not dllpath.get().strip():
            invalidate_sdk(); status.set('Choose source and SDK folders, then click Scan folder.'); return
        invalidate_sdk()
        try:
            b,out=base_out(); p=pathlib.Path(source.get()).resolve(strict=True); dll=selected_dll()
            files=sorted({f.resolve() for f in (selected_files or list(p.rglob('*'))) if f.is_file() and f.suffix.lower() in ('.mp4','.dav','.264','.h264') and not f.stem.lower().endswith(('_sdk_test','_converted','.partial')) and f.resolve().is_relative_to(b)})
            busy=True; controls(); status.set('Reading source metadata…'); root.update_idletasks(); t=time.monotonic(); sdk_status.set('SDK: testing decoding in isolated process…'); root.update_idletasks(); result=isolated_sdk_check(dll,files); meta=result['metadata']; sample=result['sample']; hist=historical(out); records.clear(); tree.delete(*tree.get_children())
            for f in files:
                dst=out/f.relative_to(b); dst=dst.with_suffix('.mp4') if f.suffix.lower()=='.mp4' else dst.with_name(dst.name+'.mp4'); n,d,e=meta[str(f)]; k=str(len(records)); r=dict(src=f,dst=dst,rel=str(f.relative_to(b)),frames=n,duration=d,status='Pending',detail=e,ss=signature(f),verified=''); records[k]=r
                if dst.exists():
                    old=db.execute('SELECT ss,ds,expected,actual,verified,status,detail FROM history WHERE src=? AND dst=?',(str(f),str(dst))).fetchone()
                    if old and old[0]==r['ss'] and old[1]==signature(dst): r.update(status=old[5],verified=old[4],detail=old[6])
                    elif old: r.update(status='Needs review',detail='Source or output changed; protected')
                    elif os.path.normcase(str(f)) in hist: r.update(status='Existing',verified='Historical / unknown',detail='Historical success; reverify for current count')
                    else: r.update(status='Existing',detail='Output exists; not verified')
                row(k)
            validated_inventory=sdk_inventory(dll.parent) if sample else None; sdk_status.set(f'SDK: PASS — first frame decoded ({sample["width"]}×{sample["height"]}, {sample["fps"]} fps)' if sample else 'SDK: loaded; no recordings to test'); scanned_settings=(source.get(),dllpath.get(),output.get()); log(f'Scanned {len(files)} files in {time.monotonic()-t:.3f}s'); summary(); save()
        except Exception as e: sdk_status.set('SDK/source validation failed — conversions blocked'); messagebox.showerror('Scan',str(e))
        finally: busy=False; controls()
    def choose_dir():
        p=filedialog.askdirectory(initialdir=browse_start(source.get()))
        if p: source.set(p); selected_files.clear(); save()
    def choose_output():
        p=filedialog.askdirectory(initialdir=browse_start(output.get(), source.get()))
        if p: output.set(p); save()
    def choose_files():
        fs=filedialog.askopenfilenames(initialdir=browse_start(source.get()),filetypes=[('Recordings','*.mp4 *.dav *.264 *.h264'),('All','*.*')])
        if fs:
            chosen=[pathlib.Path(f).resolve() for f in fs]
            try: source.set(os.path.commonpath([str(f.parent) for f in chosen]))
            except ValueError: selected_files.clear(); messagebox.showerror('Choose files','Choose files from the same drive.'); return
            selected_files[:]=chosen; save()
            if dllpath.get().strip(): scan()
    def paths_changed(*_, clear_selection=False):
        if clear_selection: selected_files.clear()
        invalidate_sdk(); records.clear(); tree.delete(*tree.get_children()); progress.configure(value=0); eta.set(''); status.set('Choose source and SDK folders, then click Scan folder.')
    def verify():
        nonlocal busy
        if running or busy: return
        if scanned_settings!=(source.get(),dllpath.get(),output.get()):
            messagebox.showinfo('Verify','Scan the selected source, output and DLL first.'); return
        keys=list(tree.selection()) or list(records); keys=[k for k in keys if records[k]['dst'].exists()];
        if not keys: return
        deep=messagebox.askyesnocancel('Verify','Decode every output frame? Yes = full decode; No = fast metadata check; Cancel = abort.')
        if deep is None: return
        busy=True; controls()
        def work():
            for k in keys:
                try: n=probe(records[k]['dst'],deep); events.put(('verify',k,n,''))
                except Exception as e: events.put(('verify',k,0,str(e)))
            events.put(('verify_done',))
        threading.Thread(target=work,daemon=True).start(); root.after(100,verify_poll)
    def persist(r,n,st,detail):
        stamp=now(); db.execute('INSERT OR REPLACE INTO history VALUES (?,?,?,?,?,?,?,?,?)',(str(r['src']),str(r['dst']),r['ss'],signature(r['dst']),r['frames'],n,stamp,st,detail)); db.commit(); r.update(status=st,verified=stamp,detail=detail)
    def verify_poll():
        nonlocal busy
        while True:
            try: item=events.get_nowait()
            except queue.Empty: break
            if item[0]=='verify_done': busy=False; controls(); summary(); return
            _,k,n,e=item; r=records[k]; expected=r['frames']; pct=100*n/expected if expected else 0; st='Verified' if n==expected and n else 'Recovered' if n and expected and pct>=threshold.get() else 'Needs review'; detail=e or f'{n}/{expected} frames ({pct:.2f}%)'; persist(r,n,st,detail); row(k); status.set('Verifying '+r['rel'])
        root.after(100,verify_poll)
    def controls():
        for b in idlebuttons: b.configure(state='disabled' if running or busy else 'normal')
        for w in settingwidgets: w.configure(state='disabled' if running or busy else ('readonly' if isinstance(w,ttk.Combobox) else 'normal'))
        fallback_widget.configure(state='disabled' if running or busy or cpu.get()==0 else 'normal')
        if cpu.get()==0: fallback.set(False)
        pausebtn.configure(state='normal' if running and not stopping else 'disabled',text='Resume queue' if paused else 'Pause queue'); stopbtn.configure(state='normal' if running and not stopping else 'disabled')
    def start(mode='all'):
        nonlocal running,paused,stopping,config,pending,started,completed_frames,batch_total,benchmark,benchdir,session_lock,watch,watchfolder
        if running or busy: return
        try:
            if scanned_settings!=(source.get(),dllpath.get(),output.get()): raise RuntimeError('Scan the selected source, output and DLL first')
            g,c,sp,t=settings(); b,out=base_out(); dll=selected_dll()
            if validated_inventory is None or sdk_inventory(dll.parent)!=validated_inventory: raise RuntimeError('SDK validation missing or files changed. Scan again before converting.')
            for tool in ('ffmpeg','ffprobe'): require_media_tool(tool)
            keys=list(tree.selection()) if mode=='selected' else list(records)
            if mode=='resume': keys=[k for k,r in records.items() if str(r['src']) in saved.get('queue',[])]
            benchmark=mode=='bench'
            if benchmark:
                candidates=[k for k,r in records.items() if r['frames'] and r['duration']>0]; keys=sorted(candidates,key=lambda k:records[k]['duration'])[:g+c]
            else: keys=[k for k in keys if not records[k]['dst'].exists()]
            if not keys: messagebox.showinfo('Conversion','No eligible recordings. Existing outputs are protected.'); return
            import psutil
            if g and not shutil.which('nvidia-smi'): raise RuntimeError('nvidia-smi is required for monitored GPU conversion')
            if not messagebox.askyesno('Pre-conversion check',f'{len(keys)} files to {"benchmark" if benchmark else "convert"}; existing outputs protected.\n{estimate(keys)}\nGPU {g}, CPU {c}, speed {2**sp}×, recovery {t}%\nProceed?'): return
            out.mkdir(parents=True,exist_ok=True)
            import msvcrt
            session_lock=(out/'.converter.lock').open('a+b'); session_lock.seek(0); session_lock.write(b'0'); session_lock.flush(); session_lock.seek(0)
            try: msvcrt.locking(session_lock.fileno(),msvcrt.LK_NBLCK,1)
            except OSError: session_lock.close(); session_lock=None; raise RuntimeError('Another v4 instance is using this output folder')
            if benchmark: benchdir=tempfile.TemporaryDirectory(prefix='hikvision_bench_')
            config=dict(g=g,c=c,sp=sp,t=t,dll=dll,out=out,fallback=bool(c and fallback.get()),effective_g=g, ramp=g+c, next_ramp=time.monotonic(), last_sample=0, launch_sample=0, sample_launches=0, healthy_since=None, gpu_healthy_since=None, gpu_holds=0, resource_g=g, protection_reason="Starting at requested target", last_launch=0, last_rate=None, rate_frames=0, rate_time=time.monotonic(), plateau=False, holds=0, mixed=True); pending=[(k,None,sp,0) for k in keys]; running=True; paused=stopping=False; started=time.monotonic(); completed_frames=0; batch_total=sum(records[k]['frames'] for k in keys); controls(); save()
            watchfolder=local/'diagnostics'/ (datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:6]); watchfolder.mkdir(parents=True)
            publish(); watch=subprocess.Popen(child_command('--watchdog',watchfolder,os.getpid()),creationflags=0x08000000,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            log('Resource log: '+str(watchfolder/'resources.jsonl')); pump()
        except Exception as e:
            running=False; finish_watch()
            if session_lock: session_lock.close(); session_lock=None
            if benchdir: benchdir.cleanup(); benchdir=None
            controls(); messagebox.showerror('Cannot start',str(e))
    def reader(k,p):
        try:
            for line in p.stdout: events.put(('line',k,line.rstrip()))
        finally: events.put(('end',k,p.wait()))
    def launch(k,enc,sp,retry):
        if enc=='cpu' and config['c']==0: raise RuntimeError('CPU encoding prohibited by worker settings')
        r=records[k]; dst=pathlib.Path(benchdir.name)/f'{k}.mp4' if benchmark else r['dst']; dst.parent.mkdir(parents=True,exist_ok=True); temp=dst.with_name(dst.stem+'.'+uuid.uuid4().hex+'.partial.mp4'); exe=pathlib.Path(sys.executable); exe=exe.with_name('python.exe') if exe.name.lower()=='pythonw.exe' else exe
        p=subprocess.Popen(child_command('--worker',r['src'],temp,'--dll',config['dll'],'--encoder',enc,'--speed',sp,'--threshold',config['t']),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',env={**os.environ,'PYTHONIOENCODING':'utf-8'},creationflags=0x08000000|0x00004000)
        import psutil
        active[k]=dict(created=psutil.Process(p.pid).create_time(),p=p,last_progress=time.time(),temp=temp,dst=dst,enc=enc,sp=sp,retry=retry,gpu_limit=config['effective_g'],t=time.monotonic(),lines=[]); r.update(status='Running',count=0,progress='Starting',detail=f'{enc} | requested {2**sp}×'); row(k); threading.Thread(target=reader,args=(k,p),daemon=True).start(); log(f'START {r["rel"]} | {enc} {2**sp}×'); publish()
    def pump():
        nonlocal running,completed_frames,session_lock,benchdir,paused,stopping
        try: publish()
        except OSError as e:
            if not stopping:
                reason='Cannot publish watchdog heartbeat: '+str(e)
                log('PROTECTION STOP: '+reason); protection_state.set('STOPPED | '+reason)
                stop()
        emergency=watchfolder/'emergency.json'; metrics=watchfolder/'metrics.json'; m={}
        if not stopping and (emergency.exists() or watch.poll() is not None):
            try: reason=json.loads(emergency.read_text())['reason'] if emergency.exists() else 'Watchdog exited unexpectedly'
            except (OSError,ValueError,KeyError): reason='Watchdog emergency signal; details unavailable'
            log('PROTECTION STOP: '+reason); monitor_text.set('Protection stopped batch: '+reason); protection_state.set('STOPPED | '+reason); stop()
        try: m=json.loads(metrics.read_text())
        except (OSError,ValueError): pass
        fresh=bool(m and time.time()-m['time']<6)
        if not stopping and not fresh and time.monotonic()-started>15 and (not m or time.time()-m['time']>15):
            log('PROTECTION STOP: stale resource telemetry'); protection_state.set('STOPPED | stale resource telemetry'); stop()
        if fresh and not stopping:
            monitor_text.set(f"CPU {m['cpu']:.0f}% | RAM free {m['ram_free']/1024**3:.1f} GB | commit {m['commit_pct']:.0f}% | VRAM {m.get('vram_pct',float('nan')):.0f}% | NVENC {m.get('encoder_pct',float('nan')):.0f}% | GPU temp {m.get('gpu_temp',float('nan')):.0f}°C | {m['action']}")
        while True:
            try: item=events.get_nowait()
            except queue.Empty: break
            typ,k,value=item
            if k not in active: continue
            a=active[k]; r=records[k]
            if typ=='line':
                a['lines'].append(value)
                if value.startswith('Decoder speed accepted:'): r['detail']=f'{a["enc"]} | {2**a["sp"]}× accepted'
                log(f'{r["rel"]}: {value}'); match=re.search(r'(\d+)/(\d+) frames',value); v=re.search(r'^Verified (\d+) frames',value)
                if match: r.update(count=int(match[1]),progress=f'{match[1]}/{match[2]}'); a['last_progress']=time.time()
                if v: r['count']=int(v[1]); a['last_progress']=time.time()
                row(k); continue
            active.pop(k); elapsed=time.monotonic()-a['t']; detail='\n'.join(a['lines']); result='Failed'; n=r.get('count',0)
            try:
                if value or not a['temp'].exists(): raise RuntimeError('Worker failed: '+(a['lines'][-1] if a['lines'] else str(value)))
                n=probe(a['temp']); expected=r['frames']; st='Verified' if n==expected else 'Recovered'; msg=f'{n}/{expected} frames; {elapsed:.2f}s'
                if not expected or n*100<expected*config['t'] or (config['t']==100 and n!=expected): raise RuntimeError('Recovery below threshold')
                if a['dst'].exists(): raise RuntimeError('Destination exists; protected')
                a['temp'].rename(a['dst']); result=st; completed_frames+=n
                if not benchmark: persist(r,n,st,msg)
                else: r.update(status=st,detail='Benchmark '+msg)
                r['progress']='Complete'
            except Exception as e:
                msg=str(e); encoder_lines=[line.strip() for line in a['lines'] if 'nvenc' in line.lower() or gpu_capacity_error(line)]; msg=encoder_lines[-1] if a['enc']=='nvenc' and encoder_lines else msg; r.update(status='Pending' if stopping else 'Failed',detail=msg,progress='');
                if not stopping:
                    config['mixed']=True
                    if a['enc']=='nvenc' and gpu_capacity_error(detail):
                        old=config['effective_g']; new=next_gpu_limit(old,a['gpu_limit'])
                        if new<old:
                            config['effective_g']=new
                            log(f'GPU capacity failure: reducing effective GPU workers {old} -> {new}; keeping decoder speed')
                        if old==1 and a['gpu_limit']==1:
                            if config['c']>0 and config['fallback']:
                                pending.append((k,'cpu',a['sp'],a['retry'])); r['status']='Pending'
                            else:
                                pending.insert(0,(k,'nvenc',a['sp'],a['retry'])); r['status']='Pending'; paused=True; controls()
                                log('GPU unavailable at one worker. Queue paused; CPU fallback prohibited or disabled. Resume to retry, or Stop now.')
                        else:
                            pending.insert(0,(k,'nvenc',a['sp'],a['retry'])); r['status']='Pending'
                    elif a['enc']=='nvenc' and gpu_encoder_error(detail):
                        if config['c']>0 and config['fallback']:
                            pending.append((k,'cpu',a['sp'],a['retry'])); r['status']='Pending'
                        else:
                            pending.insert(0,(k,'nvenc',a['sp'],a['retry'])); r['status']='Pending'; paused=True; controls()
                            log('GPU encoder unavailable. Queue paused; CPU fallback prohibited or disabled.')
                    elif not benchmark and a['sp']>0 and ('decoder stopped' in detail.lower() or 'frame count mismatch' in detail.lower() or 'recovery below threshold' in msg.lower() or 'decoder acceleration rejected' in detail.lower()):
                        lower=a['sp']-1
                        pending.append((k,a['enc'],lower,a['retry']+1)); r['status']='Pending'
                        log(f'Decoder retry: {2**a["sp"]}× -> {2**lower}×; retaining {a["enc"]} encoding')
                try: a['temp'].unlink(missing_ok=True)
                except OSError as e: log(str(e))
            db.execute('INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?)',(now(),str(r['src']),a['enc'],a['sp'],f'{a["gpu_limit"]}:{config["c"]}',elapsed,n,result,detail)); db.commit(); row(k); log(f'{result}: {r["rel"]} | {msg}');
            if not stopping and not benchmark: save()
        tick=time.monotonic()
        if not paused and not stopping and fresh and m['time']>config['last_sample']:
            config['last_sample']=m['time']
            reasons=pressure_reasons(m)
            shared_hold,gpu_hold=launch_pressure(m)
            if shared_hold:
                config['healthy_since']=None
                config['holds']+=1
                if config['holds']>=2 and tick>=config['next_ramp']:
                    old=config['ramp']; config['ramp']=max(1,min(old-1,max(1,len(active)-1)))
                    config['next_ramp']=tick+3
                    if config['ramp']<old: log(f'Shared resource pressure: target {old} -> {config["ramp"]}; active jobs will drain')
            else:
                config['holds']=0
                if config['healthy_since'] is None: config['healthy_since']=tick
                if tick-config['healthy_since']>=15 and config['ramp']<config['g']+config['c']:
                    config['ramp']+=1; config['healthy_since']=tick
                    log(f'Shared capacity recovered: target {config["ramp"]}')
            if gpu_hold:
                config['gpu_healthy_since']=None; config['gpu_holds']+=1
                if config['gpu_holds']>=2 and config['gpu_holds']%3==2 and config['resource_g']>0:
                    old=config['resource_g']; config['resource_g']=max(1,min(old-1,max(1,sum(a['enc']=='nvenc' for a in active.values())-1)))
                    if old!=config['resource_g']: log(f'GPU resource pressure: temporary GPU limit {old} -> {config["resource_g"]}')
            else:
                config['gpu_holds']=0
                if config['gpu_healthy_since'] is None: config['gpu_healthy_since']=tick
                if tick-config['gpu_healthy_since']>=15 and config['resource_g']<config['effective_g']:
                    config['resource_g']+=1; config['gpu_healthy_since']=tick
                    log(f'GPU resource capacity recovered: {config["resource_g"]}')
            config['protection_reason']='Holding: '+', '.join(reasons) if reasons else 'Resources OK'
        if not stopping:
            used=Counter(a['enc'] for a in active.values())
            g=min(config['effective_g'],config['resource_g']); c=config['c']; cap=min(config['ramp'],g+c)
            shared_hold,gpu_hold=launch_pressure(m) if fresh else (True,True)
            allowed_g=used['nvenc'] if gpu_hold else g
            candidate=pick_worker_job(pending,used,allowed_g,c,cap) if not shared_hold else None
            if m.get('time')!=config['launch_sample']:
                config['launch_sample']=m.get('time'); config['sample_launches']=0
            if paused: why='Queue paused'
            elif not fresh: why='Waiting for fresh telemetry'
            elif shared_hold: why=config['protection_reason']
            elif not pending: why='No queued jobs'
            elif len(active)>=cap: why='Effective worker limit reached'
            elif candidate is None: why='GPU pressure; waiting for eligible CPU jobs' if gpu_hold else 'Waiting for eligible worker slot'
            elif config['sample_launches']>=3: why='Waiting for next telemetry sample (3 launches/sample)'
            elif tick-config['last_launch']<.2: why='Staggering worker startup'
            else: why='Launching toward target'
            state='PAUSED' if paused else 'WAITING' if not fresh else 'CRITICAL' if m['action']=='critical' else 'THROTTLED' if shared_hold or gpu_hold or cap<config['g']+config['c'] else 'MONITORING'
            protection_state.set(f'{state} | {why} | Active {len(active)} / target {cap} / requested {config["g"]+config["c"]} | GPU {used["nvenc"]}/{g} CPU {used["cpu"]}/{c}')
            if not paused and candidate is not None and config['sample_launches']<3 and tick-config['last_launch']>=.2:
                job,enc=candidate; k,_,sp,retry=job
                pending.remove(job)
                try:
                    launch(k,enc,sp,retry); config['last_launch']=time.monotonic(); config['sample_launches']+=1
                except Exception as e:
                    if k in active:
                        log('PROTECTION STOP: worker startup or heartbeat failed: '+str(e)); protection_state.set('STOPPED | worker startup or heartbeat failed'); stop()
                    else: records[k].update(status='Failed',detail=str(e)); row(k); log(str(e))
        summary()
        if active or (pending and not stopping): root.after(100,pump); return
        elapsed=max(.01,time.monotonic()-started)
        if not stopping and completed_frames and completed_frames>=batch_total*.97 and not config.get('mixed',False): db.execute('INSERT INTO rates VALUES (?,?,?)',(ratekey(config['g'],config['c'],config['sp']),completed_frames/elapsed,now())); db.commit()
        running=False
        if not stopping: protection_state.set('COMPLETE | Monitoring ended')
        elif not protection_state.get().startswith('STOPPED'): protection_state.set('STOPPED | Monitoring ended')
        finish_watch()
        if session_lock: session_lock.close(); session_lock=None
        if benchdir: benchdir.cleanup(); benchdir=None
        controls(); log(f'Batch ended: {completed_frames:,} output frames in {elapsed:.1f}s ({completed_frames/elapsed:.1f} FPS)')
        if closing: root.destroy(); return
        if not stopping and not benchmark: saved['queue']=[]; save()
        scan() if benchmark else summary()
    def pause():
        nonlocal paused
        paused=not paused; controls(); summary(); save()
    def stop():
        nonlocal stopping,paused
        if not running: return
        stopping=True; paused=False; controls()
        try: save()
        except OSError as e: log('Could not save session: '+str(e))
        for a in list(active.values()):
            # Terminate only this worker's process tree, including its FFmpeg child.
            subprocess.Popen(['taskkill','/PID',str(a['p'].pid),'/T','/F'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=0x08000000)
    def close():
        nonlocal closing,paused,stopping
        if busy: messagebox.showinfo('Busy','Verification or scan is active.'); return
        if not running: save(); root.destroy(); return
        w=tk.Toplevel(root); w.title('Conversions in progress'); w.transient(root); w.grab_set(); ttk.Label(w,text='Choose how to close or pause',padding=16).pack()
        def finish():
            nonlocal closing,stopping,paused
            save(); closing=True; stopping=True; paused=False; controls(); w.destroy()
        def abort():
            nonlocal closing
            closing=True; w.destroy(); stop()
        for text,fn in [('Finish active files and exit',finish),('Stop active files and exit',abort),('Pause queue and stay open',lambda:(w.destroy(),pause() if not paused else None)),('Continue converting',w.destroy)]: ttk.Button(w,text=text,command=fn).pack(fill='x',padx=16,pady=5)
    top=ttk.Frame(root,padding=10); top.pack(fill='x'); ttk.Label(top,text='Hikvision archive converter  •  v'+VERSION,font=('Segoe UI',19,'bold')).grid(row=0,column=0,columnspan=3,sticky='w')
    idlebuttons=[]; settingwidgets=[]
    for i,(label,var,fn) in enumerate([('Source',source,choose_dir),('Output (blank = automatic)',output,choose_output),('SDK folder',dllpath,choose_sdk)],1):
        ttk.Label(top,text=label).grid(row=i,column=0,sticky='w'); e=ttk.Entry(top,textvariable=var); e.grid(row=i,column=1,sticky='ew',padx=8,pady=3); settingwidgets.append(e); b=ttk.Button(top,text='Browse',command=fn); b.grid(row=i,column=2); idlebuttons.append(b)
    ttk.Label(top,textvariable=sdk_status).grid(row=4,column=1,sticky='w'); b=ttk.Button(top,text='Validate SDK',command=validate_sdk_folder); b.grid(row=4,column=2); idlebuttons.append(b)
    ttk.Label(top,text='Tools: '+ ' | '.join(x+(' ready' if media_tool(x) else ' missing') for x in ('ffmpeg','ffprobe'))).grid(row=5,column=1,sticky='w')
    ttk.Button(top,text='About',command=lambda:messagebox.showinfo('About','Hikvision Legacy Video Batch Converter '+VERSION+'\nIndependent, unofficial utility.\nUses Hikvision Playback SDK, FFmpeg, Python and psutil.\nOriginal recordings should always be retained.')).grid(row=5,column=2)
    top.columnconfigure(1,weight=1); f=ttk.Frame(root,padding=10); f.pack(fill='x')
    for label,var,values in [('GPU workers',gpu,list(range(17))),('CPU workers',cpu,list(range(33))),('Decoder speed',speed,['1×','2×','4×','8×','16×']),('Recovery %',threshold,[95,97,99,100])]:
        ttk.Label(f,text=label).pack(side='left'); w=ttk.Combobox(f,textvariable=var,values=values,width=6,state='readonly'); w.pack(side='left',padx=(5,15)); settingwidgets.append(w); var.trace_add('write',lambda *_:summary())
    fallback_widget=ttk.Checkbutton(f,text='CPU fallback',variable=fallback); fallback_widget.pack(side='left'); settingwidgets.append(fallback_widget); cpu.trace_add('write',lambda *_:controls())
    bar=ttk.Frame(root,padding=10); bar.pack(fill='x')
    for text,fn in [('Scan folder',lambda:(selected_files.clear(),scan())),('Choose files',choose_files),('Verify',verify),('Convert missing',lambda:start()),('Convert selected',lambda:start('selected')),('Test speed',lambda:start('bench')),('Resume saved',lambda:start('resume'))]:
        b=ttk.Button(bar,text=text,command=fn); b.pack(side='left',padx=3); idlebuttons.append(b)
    pausebtn=ttk.Button(bar,text='Pause queue',command=pause); pausebtn.pack(side='left',padx=3); stopbtn=ttk.Button(bar,text='Stop now',command=stop); stopbtn.pack(side='left',padx=3)
    ttk.Combobox(bar,textvariable=filt,values=['All','Verified','Recovered','Existing','Pending','Failed','Running','Needs review'],state='readonly',width=14).pack(side='right')
    body=ttk.Frame(root,padding=10); body.pack(fill='both',expand=True); cols=('file','status','frames','duration','progress','verified','detail'); tree=ttk.Treeview(body,columns=cols,show='headings',selectmode='extended')
    def sort(col):
        rev=not sort_reverse.get(col,False); sort_reverse[col]=rev
        def key(k):
            v=tree.set(k,col)
            if col in ('frames','duration'):
                try:return int(v)
                except ValueError:return -1
            return v.lower()
        for i,k in enumerate(sorted(tree.get_children(),key=key,reverse=rev)): tree.move(k,'',i)
    for col,title,width in zip(cols,['Recording','Status','Frames','Seconds','Progress','Verified at','Details'],[380,110,80,80,105,190,320]): tree.heading(col,text=title,command=lambda c=col:sort(c)); tree.column(col,width=width,stretch=col in ('file','detail'))
    scroll=ttk.Scrollbar(body,command=tree.yview); scroll.pack(side='right',fill='y'); tree.configure(yscrollcommand=scroll.set); tree.pack(fill='both',expand=True); filt.trace_add('write',lambda *_:[row(k) for k in records]); tree.bind('<Double-1>',lambda e:os.startfile(str(records[tree.selection()[0]]['dst'])) if tree.selection() and records[tree.selection()[0]]['dst'].exists() else None)
    bottom=ttk.Frame(root,padding=10); bottom.pack(fill='x'); progress=ttk.Progressbar(bottom); progress.pack(fill='x'); ttk.Label(bottom,textvariable=status).pack(anchor='w'); ttk.Label(bottom,textvariable=eta).pack(anchor='w'); ttk.Label(bottom,textvariable=protection_state,font=('Segoe UI',11,'bold')).pack(anchor='w'); ttk.Label(bottom,textvariable=monitor_text).pack(anchor='w'); logbox=tk.Text(bottom,height=8,state='disabled',font=('Consolas',9)); logbox.pack(fill='x'); root.protocol('WM_DELETE_WINDOW',close); controls(); selected_files[:]=[pathlib.Path(x) for x in saved.get('selected',[])]; source.trace_add('write',lambda *_:paths_changed(clear_selection=True)); output.trace_add('write',paths_changed); dllpath.trace_add('write',paths_changed); status.set('Choose source and SDK folders, then click Scan folder.'); root.mainloop(); db.close()

if __name__=='__main__':
    if '--sdk-check' in sys.argv:
        try: sdk_check_worker(sys.argv[2],sys.argv[3])
        except Exception: traceback.print_exc(); sys.exit(1)
    elif '--watchdog' in sys.argv:
        watchdog(sys.argv[2],int(sys.argv[3]))
    elif '--worker' in sys.argv:
        p=argparse.ArgumentParser(); p.add_argument('--worker',nargs=2,required=True); p.add_argument('--dll',required=True); p.add_argument('--encoder',choices=['cpu','nvenc'],default='cpu'); p.add_argument('--speed',type=int,choices=range(5),default=0); p.add_argument('--threshold',type=int,choices=range(1,101),default=97); a=p.parse_args()
        try: convert(pathlib.Path(a.worker[0]),pathlib.Path(a.worker[1]),pathlib.Path(a.dll),a.encoder,a.speed,a.threshold)
        except Exception: traceback.print_exc(); sys.exit(1)
    else: gui()
