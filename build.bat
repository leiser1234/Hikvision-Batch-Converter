@echo off
setlocal
cd /d "%~dp0"
python -m venv .venv
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -m pip install -r requirements-build.txt
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onedir --console --name ConverterEngine --icon converter.ico --add-data "converter.ico;." --hidden-import psutil hikvision_converter.py
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed --name HikvisionConverter --icon converter.ico launcher.py
if errorlevel 1 goto fail
copy /y "dist\HikvisionConverter.exe" "dist\ConverterEngine\HikvisionConverter.exe" >nul
if errorlevel 1 goto fail
if not exist "dist\ConverterEngine\sdk" mkdir "dist\ConverterEngine\sdk"
if not exist "dist\ConverterEngine\tools" mkdir "dist\ConverterEngine\tools"
copy /y README.md "dist\ConverterEngine\README.md" >nul
copy /y THIRD_PARTY_NOTICES.md "dist\ConverterEngine\THIRD_PARTY_NOTICES.md" >nul
if exist LICENSE copy /y LICENSE "dist\ConverterEngine\LICENSE" >nul
echo.
echo Build complete: dist\ConverterEngine\HikvisionConverter.exe
echo SDK and FFmpeg are NOT copied automatically. See README.
pause
exit /b 0
:fail
echo Build failed. Review the messages above.
pause
exit /b 1
