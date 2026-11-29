import ctypes as C, hashlib, os, pathlib, queue, subprocess, sys, threading, time, traceback

DEFAULT = ''
SDK = ''

def loaded_modules():
    from ctypes import wintypes as W
    k=C.WinDLL('kernel32',use_last_error=True); ps=C.WinDLL('psapi',use_last_error=True)
    k.GetCurrentProcess.restype=W.HANDLE
    ps.EnumProcessModules.argtypes=[W.HANDLE,C.POINTER(W.HMODULE),W.DWORD,C.POINTER(W.DWORD)]; ps.EnumProcessModules.restype=W.BOOL
    ps.GetModuleFileNameExW.argtypes=[W.HANDLE,W.HMODULE,W.LPWSTR,W.DWORD]; ps.GetModuleFileNameExW.restype=W.DWORD
    h=k.GetCurrentProcess(); a=(W.HMODULE*2048)(); needed=W.DWORD()
    if not ps.EnumProcessModules(h,a,C.sizeof(a),C.byref(needed)): raise C.WinError(C.get_last_error())
    result=[]
    for m in a[:min(len(a),needed.value//C.sizeof(W.HMODULE))]:
        b=C.create_unicode_buffer(32768)
        if ps.GetModuleFileNameExW(h,m,b,len(b)): result.append(b.value)
    return result

def decode(src, dll, speed):
    search = os.add_dll_directory(str(dll.parent))
    print("Loading: "+str(dll), flush=True)
    lib=C.WinDLL(str(dll), winmode=0x1100); L=C.c_long; D=C.c_uint32
    print("DLL loaded successfully", flush=True)
    modules=set(loaded_modules())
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
            rows.append([number,stamp,w,h,r,hashlib.sha256(data).hexdigest()])
            if len(rows)==1:
                print(f"First frame: {w}x{h}, {r} fps", flush=True)
                modules.update(loaded_modules())
            if len(rows)%300==0: print(f'  {len(rows)}/{expected}',file=sys.stderr,flush=True)
        if not rows: raise RuntimeError('No decoded frames')
        modules.update(loaded_modules())
        return {'modules':sorted(modules), 'speed':speed,'accepted_fast_calls':accepted,'fast_error':fast_error,'expected':expected,'duration':seconds,'processing_seconds':max(0,last-start),'frames':rows,'end_condition':'callback idle timeout'}
    finally:
        cancel.set()
        if playing: stop(port)
        if opened: close(port)
        free(port); search.close()

def worker(folder, source):
    dll=pathlib.Path(folder).resolve(strict=True)/'PlayCtrl.dll'; src=pathlib.Path(source).resolve(strict=True)
    if not dll.is_file(): raise FileNotFoundError(dll)
    before=set(loaded_modules())
    run=decode(src,dll,0)
    print("\nNewly observed loaded modules (full paths):",flush=True)
    for m in sorted(set(run['modules'])-before): print('  '+m,flush=True)
    print(f"\nDecoded {len(run['frames'])}/{run['expected']} frames",flush=True)
    if len(run['frames'])!=run['expected']: raise RuntimeError('Frame count mismatch')
    print('PASS: full frame count recovered.',flush=True)

def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    root=tk.Tk(); root.title('Hikvision SDK dependency test'); root.geometry('920x560')
    frame=ttk.Frame(root,padding=12); frame.pack(fill='both',expand=True); frame.columnconfigure(1,weight=1); frame.rowconfigure(4,weight=1)
    folder=tk.StringVar(value=SDK); source=tk.StringVar(value=DEFAULT); status=tk.StringVar(value='Ready'); events=queue.Queue()
    def choose_dir():
        v=filedialog.askdirectory(initialdir=folder.get() if pathlib.Path(folder.get()).is_dir() else None)
        if v: folder.set(v)
    def choose_file():
        v=filedialog.askopenfilename(filetypes=[('Recordings','*.mp4 *.dav *.264'),('All files','*.*')])
        if v: source.set(v)
    for i,(label,var,fn) in enumerate([('SDK folder',folder,choose_dir),('Original recording',source,choose_file)]):
        ttk.Label(frame,text=label).grid(row=i,column=0,sticky='w',pady=4); ttk.Entry(frame,textvariable=var).grid(row=i,column=1,sticky='ew',padx=6); ttk.Button(frame,text='Browse',command=fn).grid(row=i,column=2)
    ttk.Label(frame,text='One isolated worker, normal speed, no GPU encoding or output video. Use a short original recording.').grid(row=2,column=0,columnspan=3,sticky='w',pady=8)
    log=tk.Text(frame,wrap='word'); log.grid(row=4,column=0,columnspan=3,sticky='nsew'); ttk.Label(frame,textvariable=status).grid(row=5,column=0,columnspan=3,sticky='w')
    def start():
        f=pathlib.Path(folder.get()); s=pathlib.Path(source.get())
        if not (f/'PlayCtrl.dll').is_file() or not s.is_file(): messagebox.showerror('Missing file','Choose a folder containing PlayCtrl.dll and an original recording.'); return
        f=f.resolve(); s=s.resolve(); log.delete('1.0','end'); button.config(state='disabled'); status.set('Testing...')
        def task():
            try:
                r=subprocess.run([sys.executable,'-u',str(pathlib.Path(__file__).resolve()),'--worker',str(f),str(s)],cwd=str(f),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=180,encoding='utf-8',errors='replace',env={**os.environ,'PYTHONIOENCODING':'utf-8'})
                events.put((r.stdout,'PASS' if r.returncode==0 else f'FAIL: exit {r.returncode}'))
            except subprocess.TimeoutExpired as e: events.put(((e.stdout or b'').decode('utf-8',errors='replace') if isinstance(e.stdout,bytes) else e.stdout or '', 'FAIL: worker timed out (180 seconds)'))
            except Exception as e: events.put((str(e),'FAIL'))
        threading.Thread(target=task,daemon=True).start()
    def poll():
        try:
            while True:
                msg,state=events.get_nowait(); log.insert('end',msg); status.set(state); button.config(state='normal')
        except queue.Empty: pass
        root.after(100,poll)
    button=ttk.Button(frame,text='Run dependency test',command=start); button.grid(row=3,column=0,columnspan=3,sticky='w',pady=6)
    root.after(100,poll); root.mainloop()

if __name__=='__main__':
    if len(sys.argv)==4 and sys.argv[1]=='--worker':
        try: worker(sys.argv[2],sys.argv[3])
        except Exception: traceback.print_exc(); sys.exit(1)
    else: gui()
