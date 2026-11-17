@echo off
chcp 65001 >nul
REM ============================================================
REM  启动 Qwen3-ASR 本地推理服务 (llama.cpp llama-server)
REM
REM  为什么不用 LM Studio 的本地服务器:
REM    LM Studio 0.4.x 的 OpenAI 兼容 API 尚未实现
REM    /v1/audio/transcriptions (官方 feature request #1715 仍开放),
REM    界面里能转写是因为它内部走 worker, 不走 HTTP 接口。
REM    因此用 llama.cpp llama-server 直接加载同一个 GGUF 模型。
REM
REM  后端 server.py 默认请求 http://127.0.0.1:8080/v1
REM  (可通过环境变量 LMSTUDIO_BASE_URL 覆盖)
REM ============================================================
setlocal

set "LLAMA_DIR=%~dp0llama"
set "MODEL_DIR=%USERPROFILE%\.lmstudio\models\ggml-org\Qwen3-ASR-1.7B-GGUF"
set "MODEL=%MODEL_DIR%\Qwen3-ASR-1.7B-Q8_0.gguf"
set "MMPROJ=%MODEL_DIR%\mmproj-Qwen3-ASR-1.7B-bf16.gguf"
set "PORT=8080"

if not exist "%LLAMA_DIR%\bin\llama-server.exe" (
    echo [错误] 未找到 %LLAMA_DIR%\bin\llama-server.exe
    echo.
    echo 请先下载 llama.cpp Windows CUDA 版并解压到 %LLAMA_DIR%\bin:
    echo   1. 打开 https://github.com/ggml-org/llama.cpp/releases
    echo   2. 下载最新 llama-bXXXX-bin-win-cuda-12.4-x64.zip
    echo   3. 解压后把 llama-server.exe 放入 %LLAMA_DIR%\bin
    pause
    exit /b 1
)

if not exist "%MODEL%" (
    echo [错误] 未找到模型 %MODEL%
    echo 请先在 LM Studio 中下载 Qwen3-ASR-1.7B 模型
    pause
    exit /b 1
)
if not exist "%MMPROJ%" (
    echo [错误] 未找到音频编码器 %MMPROJ%
    pause
    exit /b 1
)

echo 启动 Qwen3-ASR 服务 (端口 %PORT%)...
echo   模型  : %MODEL%
echo   编码器: %MMPROJ%
echo 启动后请保持此窗口开启, 访问 http://127.0.0.1:%PORT%/v1/models 可确认就绪
echo.

"%LLAMA_DIR%\bin\llama-server.exe" ^
    -m "%MODEL%" ^
    --mmproj "%MMPROJ%" ^
    --alias qwen3-asr-1.7b ^
    -ngl 99 ^
    -c 8192 ^
    --host 127.0.0.1 ^
    --port %PORT%

endlocal
