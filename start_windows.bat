@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_CMD="
where py >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3"
if not defined PYTHON_CMD (
  where python >nul 2>nul
  if not errorlevel 1 set "PYTHON_CMD=python"
)
if not defined PYTHON_CMD (
  echo Python 3.10 ou superior nao foi encontrado. Instale Python e marque "Add Python to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" %PYTHON_CMD% -m venv .venv
if errorlevel 1 goto failed

".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed

echo Servidor Equilibra iniciado. Abra http://127.0.0.1:8000 no navegador.
".venv\Scripts\python.exe" -m uvicorn server:app --host 127.0.0.1 --port 8000
goto end

:failed
echo Nao foi possivel preparar o Equilibra. Confira a conexao e a instalacao do Python.
pause
:end
endlocal
