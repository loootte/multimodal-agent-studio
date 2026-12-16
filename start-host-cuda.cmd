@echo off
REM Start the local host with the CUDA runtime directory on PATH, so tela.exe can load cudart and cublas.
cd /d "D:\comfyui\multimodal-agent-studio"
set "PATH=D:\workspace\cuda-toolkit-12.9\Library\bin;%PATH%"
"D:\ProgramData\miniconda3\python.exe" apps\web\server.py
