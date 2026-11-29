import argparse, ctypes as C, csv, math, os, pathlib, statistics, time
ROOT = ''
DLL = ''

def main():
    p=argparse.ArgumentParser(); p.add_argument('--root',required=True); p.add_argument('--dll',required=True); p.add_argument('--samples',type=int,default=4); a=p.parse_args()
    if os.name!='nt': raise SystemExit('Windows required')
    if a.samples<1: p.error('--samples must be positive')
    root=pathlib.Path(a.root).resolve(strict=True); dll=pathlib.Path(a.dll).resolve(strict=True)
    with os.add_dll_directory(str(dll.parent)):
        lib=C.WinDLL(str(dll)); L=C.c_long; D=C.c_uint32
        def bind(name,args,result=C.c_int):
            f=getattr(lib,'PlayM4_'+name); f.argtypes=args; f.restype=result; return f
        getport=bind('GetPort',[C.POINTER(L)]); op=bind('OpenFile',[L,C.c_char_p]); close=bind('CloseFile',[L]); free=bind('FreePort',[L]); err=bind('GetLastError',[L],D); frames=bind('GetFileTotalFrames',[L],D); duration=bind('GetFileTime',[L],D)
        files=sorted([(f.stat().st_size,f) for f in root.rglob('*') if f.is_file() and f.suffix.lower() in ('.mp4','.dav','.264','.h264') and not f.stem.lower().endswith(('_converted','_sdk_test','.partial'))],key=lambda x:(x[0],str(x[1])))
        rows=[]; start=time.perf_counter()
        for size,f in files:
            t=time.perf_counter(); port=L(-1); opened=False; acquired=False; n=None; sec=None; error=''
            try:
                if not getport(C.byref(port)): raise RuntimeError('GetPort failed')
                acquired=True
                if not op(port,str(f).encode('mbcs')): raise RuntimeError(f'OpenFile SDK error {err(port)}')
                opened=True; n=int(frames(port)); sec=int(duration(port))
                if n in (0,0xffffffff): raise RuntimeError('No valid frame count')
                if sec==0xffffffff: sec=None
            except Exception as e: error=str(e); n=None
            finally:
                if opened: close(port)
                if acquired: free(port)
            elapsed=time.perf_counter()-t
            rows.append(dict(file=str(f.relative_to(root)),bytes=size,frames=n,duration_s=sec,scan_s=round(elapsed,5),bytes_per_frame=round(size/n,3) if n else None,error=error))
            print(f'{f.name}: {size:,} bytes | {n if n else error} frames | {elapsed:.3f}s',flush=True)
        total_time=time.perf_counter()-start
    good=[r for r in rows if r['frames'] and r['bytes']>0]; sample=good[:a.samples]; holdout=good[a.samples:]
    print(f'\nScanned {len(rows)} files in {total_time:.3f}s; {len(good)} usable; {len(rows)-len(good)} failed/empty.')
    if sample:
        ratio=sum(r['frames'] for r in sample)/sum(r['bytes'] for r in sample)
        for r in rows:
            r['sample']=r in sample; r['estimated_frames']=round(r['bytes']*ratio); r['error_pct']=round(100*(r['estimated_frames']-r['frames'])/r['frames'],2) if r['frames'] else None
        print(f'Sample: {len(sample)} smallest readable files; SDK scan time {sum(r["scan_s"] for r in sample):.3f}s; attempts through last sample {sum(r["scan_s"] for r in rows[:rows.index(sample[-1])+1]):.3f}s')
        print(f'Sample weighted bytes/frame: {1/ratio:,.2f}')
        if holdout:
            actual=sum(r['frames'] for r in holdout); estimated=sum(r['estimated_frames'] for r in holdout)
            print(f'Holdout ({len(holdout)} files): actual {actual:,}, estimated {estimated:,}, aggregate error {(estimated/actual-1)*100:+.2f}%')
            print(f'Mean absolute per-file error: {statistics.mean(abs(r["error_pct"]) for r in holdout):.2f}%')
        else: print('Not enough files for independent validation.')
        print(f'All readable files: actual {sum(r["frames"] for r in good):,}, estimated {sum(r["estimated_frames"] for r in good):,}')
    path=pathlib.Path(__file__).resolve().parent/'hikvision_frame_size_results.csv'
    fields=['file','bytes','frames','duration_s','scan_s','bytes_per_frame','sample','estimated_frames','error_pct','error']
    with path.open('w',newline='',encoding='utf-8-sig') as out:
        w=csv.DictWriter(out,fieldnames=fields); w.writeheader(); w.writerows(rows)
    print(f'CSV: {path}')
if __name__=='__main__': main()
