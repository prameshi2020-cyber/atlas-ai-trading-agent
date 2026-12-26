@echo off
cd /d E:\ATLAS
if not exist "E:\ATLAS\tmp\pycache" mkdir "E:\ATLAS\tmp\pycache"
set "TEMP=E:\ATLAS\tmp"
set "TMP=E:\ATLAS\tmp"
set "TMPDIR=E:\ATLAS\tmp"
set "PYTHONPYCACHEPREFIX=E:\ATLAS\tmp\pycache"
set "PYTHONPATH=E:\ATLAS"
"E:\ATLAS\.venv\Scripts\python.exe" -c "from app.market.feed_service import main; main()" >> "E:\ATLAS\logs\market_feed.log" 2>&1
