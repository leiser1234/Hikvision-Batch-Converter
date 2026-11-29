"""Windowed launcher for the console-capable engine and its child workers."""
import os, sys, subprocess, pathlib, ctypes

def main():
    base = pathlib.Path(sys.executable).resolve().parent
    engine = base / 'ConverterEngine.exe'
    try:
        if not engine.is_file(): raise FileNotFoundError(str(engine))
        local = pathlib.Path(os.environ.get('LOCALAPPDATA', str(pathlib.Path.home()))) / 'HikvisionBatchConverter'
        local.mkdir(parents=True, exist_ok=True)
        with (local / 'launcher.log').open('ab') as log:
            subprocess.Popen([str(engine)], cwd=str(base), stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=0x08000000, env={**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT':'1'})
    except Exception as e:
        ctypes.windll.user32.MessageBoxW(None, str(e), 'Hikvision Converter startup error', 0x10)
if __name__ == '__main__': main()
