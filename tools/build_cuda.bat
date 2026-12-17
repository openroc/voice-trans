@echo off
call "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
set PATH=C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12.6\bin;%PATH%
cd /d H:\code\voice-trans\tools\crispasr-src
cmake -G Ninja -B build-cuda ^
  -DCMAKE_BUILD_TYPE=Release ^
  -DGGML_CUDA=ON ^
  -DCRISPASR_PORTABLE_CPU=ON ^
  -DCMAKE_CUDA_ARCHITECTURES=61 ^
  -DGGML_NATIVE=OFF ^
  -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_FMA=OFF -DGGML_F16C=OFF -DGGML_BMI2=OFF -DGGML_SSE42=OFF ^
  -DCRISPASR_WASM=OFF ^
  -DCRISPASR_BUILD_TESTS=OFF -DCRISPASR_BUILD_EXAMPLES=ON
if errorlevel 1 exit /b 1
cmake --build build-cuda --target crispasr-cli -j 8
if errorlevel 1 exit /b 1
echo BUILD_OK
