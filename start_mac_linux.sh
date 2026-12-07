#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3.10 ou superior não foi encontrado."
  exit 1
fi
if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
echo "Servidor Equilibra iniciado. Abra http://127.0.0.1:8000 no navegador."
.venv/bin/python -m uvicorn server:app --host 127.0.0.1 --port 8000
