@echo off
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creando entorno virtual independiente en backend\.venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo Error: no se encontro Python en el PATH.
        pause
        exit /b 1
    )
    echo Instalando dependencias del backend...
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
)

echo.
echo ============================================================
echo   Sonora AD - Servidor local (Capa gratuita + TTS Android)
echo ============================================================
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /i "IPv4"') do (
    echo   Posible URL en tu Wi-Fi: http://%%a:8000
)
echo   (Quita espacios antes de la IP al escribirla en Ajustes de la app)
echo ============================================================
echo.

echo Liberando puerto 8000 si habia una instancia anterior...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8000 " ^| findstr "LISTENING"') do (
    taskkill /F /PID %%p >nul 2>&1
)

.\.venv\Scripts\python.exe -m uvicorn server:app --host 0.0.0.0 --port 8000
pause
