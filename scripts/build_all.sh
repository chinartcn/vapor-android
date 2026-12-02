#!/usr/bin/env bash
# =============================================================================
# Vapor 一键构建：CPython 3.15.2 双架构 + Rust 双架构 + 两个 APK
# -----------------------------------------------------------------------------
# 前置：export ANDROID_HOME=/path/to/android-sdk
#       export ANDROID_NDK_HOME=/path/to/android-ndk-r27c
#       （SDK 需装 platform-tools, platforms;android-35, build-tools;35.0.0）
#       rustup target add aarch64-linux-android armv7-linux-androideabi
#       cargo install cargo-ndk
#
# 产物：
#   build/output/VaporRenderer.apk   纯渲染器（arm32+arm64 fat APK）
#   build/output/VaporPackager.apk   纯打包器（arm32+arm64 fat APK）
#   build/output/rust.Vapor.whl      内置 Python 包
#   build/pyext/<abi>/Vapor/*.so     Vapor._core / _ui / _sdk 原生扩展
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PYTHON_VERSION="3.15.2"
OUT="$ROOT/build/output"
BUILD="$ROOT/build"
mkdir -p "$OUT"

ANDROID_HOME="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
NDK="${ANDROID_NDK_HOME:-${ANDROID_NDK_ROOT:-}}"
BUILD_TOOLS="$ANDROID_HOME/build-tools/35.0.0"
PLATFORM="$ANDROID_HOME/platforms/android-35/android.jar"

echo "========== [1/7] 检查前置条件 =========="
[ -n "$ANDROID_HOME" ] || { echo "缺少 ANDROID_HOME" >&2; exit 1; }
[ -n "$NDK" ] || { echo "缺少 ANDROID_NDK_HOME" >&2; exit 1; }
[ -f "$PLATFORM" ] || { echo "缺少 $PLATFORM（sdkmanager \"platforms;android-35\"）" >&2; exit 1; }
[ -x "$BUILD_TOOLS/aapt2" ] || { echo "缺少 aapt2（sdkmanager \"build-tools;35.0.0\"）" >&2; exit 1; }
echo "SDK=$ANDROID_HOME"
echo "NDK=$NDK"

echo "========== [2/7] 构建 CPython $PYTHON_VERSION 双架构（版本严格一致） =========="
./scripts/build_cpython.sh all
python3 scripts/check_cpython_version.py

echo "========== [3/7] Rust 双架构交叉编译（cargo-ndk） =========="
rustup target add aarch64-linux-android armv7-linux-androideabi 2>/dev/null || true
command -v cargo-ndk >/dev/null || { echo "缺少 cargo-ndk（cargo install cargo-ndk）" >&2; exit 1; }
# 一次 cargo ndk 调用同时构建渲染器与打包器：两个 crate 共享同一份 vapor-core
# 编译产物，避免原先「两次调用各编一遍 vapor-core」（实测每架构重复编译 4 次 → 2 次）。
# 注意：新版 cargo-ndk 要求 -p 放在 build 之后（转发给 cargo）。
cargo ndk -t arm64-v8a -t armeabi-v7a -o "$BUILD/jniLibs/all" \
    build --release -p vapor-renderer -p vapor-packager
# 按 app 分发：渲染器只要 libvapor.so，打包器只要 libvapor_packager.so。
# （libpython 与共享库的补齐在第 4 步完成。）
for abi in arm64-v8a armeabi-v7a; do
  mkdir -p "$BUILD/jniLibs/renderer/$abi" "$BUILD/jniLibs/packager/$abi"
  cp -f "$BUILD/jniLibs/all/$abi/libvapor.so" "$BUILD/jniLibs/renderer/$abi/"
  cp -f "$BUILD/jniLibs/all/$abi/libvapor_packager.so" "$BUILD/jniLibs/packager/$abi/"
done

echo "========== [4/7] 把 CPython 运行库注入 jniLibs =========="
# 不同来源的 libpython 位置不同：
#   arm64 官方包: lib/libpython3.15.so（不是 prefix/lib）
#   arm32 源码构建: build/cpython/arm32（根目录）或 arm32/lib
#   仓库预置: lib/<abi>/libpython3.15.so
copy_libpython() {
  local arch="$1" jni="$2"; shift 2
  local dir found=""
  mkdir -p "$jni"
  for dir in "$@"; do
    if compgen -G "$dir/libpython*.so*" >/dev/null 2>&1; then
      cp -fL "$dir"/libpython*.so* "$jni/"
      found="$dir"
      break
    fi
  done
  if [ -z "$found" ]; then
    echo "[FATAL] 找不到 $arch 的 libpython3.15.so（检查 build/cpython 或 lib/）" >&2
    exit 1
  fi
  echo "[ok] $arch libpython <- $found"
}
STATIC_PY="${VAPOR_STATIC_PYTHON:-0}"
copy_libpython arm64 "$BUILD/jniLibs/renderer/arm64-v8a" \
  "$BUILD/cpython/arm64/lib" "$BUILD/cpython/arm64/prefix/lib" "$ROOT/lib/arm64-v8a"
if [ "$STATIC_PY" = "1" ]; then
  # D：arm32 的 libpython 已由 vapor-renderer/build.rs 静态链入 libvapor.so（无独立 .so）。
  # 打包器仍走 dlopen，需要独立的 arm32 libpython.so，单独注入。
  echo "[static] arm32 libpython 静态链入 libvapor.so，跳过渲染器注入"
  # 清掉上一轮（非静态构建）遗留的独立 libpython.so，避免被打进渲染器 APK。
  rm -f "$BUILD/jniLibs/renderer/armeabi-v7a"/libpython*.so*
  cp -r "$BUILD/jniLibs/renderer/." "$BUILD/jniLibs/packager/"
  copy_libpython arm32 "$BUILD/jniLibs/packager/armeabi-v7a" \
    "$BUILD/cpython/arm32/lib" "$BUILD/cpython/arm32" "$ROOT/lib/armeabi-v7a"
else
  copy_libpython arm32 "$BUILD/jniLibs/renderer/armeabi-v7a" \
    "$BUILD/cpython/arm32/lib" "$BUILD/cpython/arm32" "$ROOT/lib/armeabi-v7a"
  cp -r "$BUILD/jniLibs/renderer/." "$BUILD/jniLibs/packager/"
fi

echo "========== [5/7] 把 rust.Vapor 内置 Python 包 + 逻辑示例放进 assets =========="
# --no-build-isolation 依赖宿主已安装 setuptools/wheel；缺失时自动补装，
# 避免在干净环境（CI/精简镜像）里因 Cannot import 'setuptools.build_meta' 中断。
if ! python3 -c "import setuptools.build_meta, wheel" >/dev/null 2>&1; then
  echo "[info] 缺少 setuptools/wheel，安装构建依赖"
  python3 -m pip install -q --upgrade setuptools wheel
fi
python3 -m pip wheel ./python -w "$OUT" --no-deps --no-build-isolation
ASSETS="$ROOT/android/renderer/app/src/main/assets"
ASSETS_PY="$ASSETS/python"
mkdir -p "$ASSETS_PY"
rm -rf "$ASSETS_PY/rust" "$ASSETS_PY/site-packages"
cp -r python/rust "$ASSETS_PY/"
# 剔除仓库里可能残留的 __pycache__（含非 3.15 的 .pyc），避免打进 APK 且版本不符。
find "$ASSETS_PY/rust" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
rm -rf "$ASSETS/app"
mkdir -p "$ASSETS/app"
# 逻辑包选择：默认 Showcase；VAPOR_APP=vapor_os 则打包 Vapor OS 系统界面演示。
APP_NAME="${VAPOR_APP:-showcase}"
if [ "$APP_NAME" = "vapor_os" ]; then
  echo "[app] Vapor OS 演示（python/examples/vapor_os）"
  mkdir -p "$ASSETS/app/lib"
  rm -rf "$ASSETS/app/lib/vapor_os"
  cp -r python/examples/vapor_os "$ASSETS/app/lib/vapor_os"
  # 去掉可能存在的 __pycache__，避免把宿主字节码打进 APK。
  find "$ASSETS/app/lib/vapor_os" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
  cat > "$ASSETS/app/main.py" <<'PY'
"""Vapor OS 逻辑包入口（宿主通过 vapor_py_run_file 执行）。"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_LIB = os.path.join(_HERE, "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from vapor_os.app import build_app  # noqa: E402


def main() -> int:
    build_app().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
PY
else
  echo "[app] Showcase（protocol/showcase）"
  cp -r protocol/showcase/. "$ASSETS/app/"
fi

echo "========== [6/7] 打包 CPython 标准库（含 lib-dynload）+ PyO3 扩展 =========="
# 定位某架构产物中的标准库目录（lib/python3.15，含 os.py）。
find_stdlib_dir() {
  local root="$1" p
  for p in "$root/lib/python3.15" "$root/prefix/lib/python3.15"; do
    [ -f "$p/os.py" ] && { echo "$p"; return 0; }
  done
  find "$root" -maxdepth 5 -type f -path '*/python3.15/os.py' 2>/dev/null | head -1 | xargs -r dirname
}
ARM64_STD="$(find_stdlib_dir "$BUILD/cpython/arm64")"
ARM32_STD="$(find_stdlib_dir "$BUILD/cpython/arm32")"
[ -n "$ARM64_STD" ] || { echo "[FATAL] 缺少 arm64 标准库（先运行 scripts/build_cpython.sh）" >&2; exit 1; }
[ -n "$ARM32_STD" ] || { echo "[FATAL] 缺少 arm32 标准库（arm32 需源码交叉编译）" >&2; exit 1; }

# 清掉上一轮产物，避免残留旧 stdlib / 旧 .so。
rm -rf "$ASSETS_PY/stdlib"
mkdir -p "$ASSETS_PY/stdlib"
# 纯 Python 标准库打包成单 zip：APK 里只有一个文件，首次安装解压从 ~10s 降到 <1s。
# zipimport 约束：只放 .pyc、只认同级 legacy .pyc（compileall -b）、magic 必须同版本。
HOST_PY="$ROOT/build/host-python/install/bin/python3.15"
[ -x "$HOST_PY" ] || HOST_PY="$ROOT/build/cpython/arm64/bin/python3.15"
[ -x "$HOST_PY" ] || { echo "[FATAL] 找不到 3.15 宿主解释器（先运行 scripts/build_cpython.sh）" >&2; exit 1; }

# 标准库自带 test/ 里含刻意写坏语法的文件，compileall 会对其报错并返回非零；
# 这些文件不属于运行时必需，忽略其返回码，避免 set -e 中断构建。
"$HOST_PY" -m compileall -b -q -f "$ARM64_STD" -x 'lib-dynload|__pycache__' || true

( cd "$ARM64_STD" && \
  # zip -@ 从 stdin 按「换行」读文件名，不能与 find -print0 的 NUL 分隔混用。
  find . -name '*.pyc' ! -path '*lib-dynload*' -print | \
  zip -q -0 -@ "$ASSETS_PY/stdlib/stdlib.zip" )

# 不用 grep -q：它命中后提前退出会让 unzip 收到 SIGPIPE，在 pipefail 下被误判为失败。
unzip -l "$ASSETS_PY/stdlib/stdlib.zip" | grep -E 'os\.pyc' >/dev/null || {
  echo "[FATAL] stdlib.zip 缺少 os.pyc" >&2; exit 1; }
echo "[ok] stdlib.zip: $(du -sh "$ASSETS_PY/stdlib/stdlib.zip" | cut -f1)"

# 各自的 lib-dynload 按 ABI 分目录；Rust 按当前进程指针宽度选择（python.rs）。
if [ ! -d "$ARM64_STD/lib-dynload" ]; then
  echo "[FATAL] arm64 标准库缺少 lib-dynload（math 等模块不可用）" >&2; exit 1
fi
cp -r "$ARM64_STD/lib-dynload" "$ASSETS_PY/stdlib/lib-dynload_arm64"
if [ ! -d "$ARM32_STD/lib-dynload" ]; then
  echo "[FATAL] arm32 标准库缺少 lib-dynload；请用源码交叉编译生成（VAPOR_REBUILD_CPYTHON=1）" >&2
  exit 1
fi
cp -r "$ARM32_STD/lib-dynload" "$ASSETS_PY/stdlib/lib-dynload_arm32"

# 关键校验：真机报 ModuleNotFoundError: math 的根因就是这两处为空。
for abi in arm64 arm32; do
  if ! compgen -G "$ASSETS_PY/stdlib/lib-dynload_$abi/math.*.so" >/dev/null 2>&1; then
    echo "[FATAL] stdlib/lib-dynload_$abi 缺少 math 扩展模块，APK 会启动失败" >&2
    exit 1
  fi
done
echo "[ok] stdlib: $(du -sh "$ASSETS_PY/stdlib" | cut -f1)，lib-dynload arm64/arm32 均就绪"

# PyO3 扩展（Vapor._core / _ui / _sdk）
# CI 的 apk job 已通过 artifact 预置 build/pyext，此时设 VAPOR_SKIP_PYEXT=1 直接复用，
# 避免重复交叉编译三个 crate × 两架构。
# 但源码比 .so 新时必须重建：否则会出现「新 Python 包 + 旧原生扩展」的 ABI 错配
# （典型症状：Canvas.__new__() 参数个数不匹配 → 首帧黑屏）。
reuse_pyext=0
if [ "${VAPOR_SKIP_PYEXT:-0}" = "1" ] \
   && [ -f "build/pyext/arm64-v8a/Vapor/_core.so" ] \
   && [ -f "build/pyext/armeabi-v7a/Vapor/_core.so" ]; then
  reuse_pyext=1
  stale="$(find rust crates Cargo.toml Cargo.lock \
             -newer "build/pyext/armeabi-v7a/Vapor/_core.so" -print -quit 2>/dev/null || true)"
  if [ -n "$stale" ]; then
    echo "[warn] 原生扩展比源码旧（$stale），忽略 VAPOR_SKIP_PYEXT，强制重建"
    reuse_pyext=0
  fi
fi
if [ "$reuse_pyext" = "1" ]; then
  echo "[reuse] 复用已有 PyO3 扩展（VAPOR_SKIP_PYEXT=1，跳过交叉编译）"
else
  ./scripts/build_android_pyext.sh
fi
# 纯 Python 包放进 assets/python/site-packages；原生扩展按 ABI 分目录（Java 侧按机型拷贝）
mkdir -p "$ASSETS_PY/site-packages"
cp -r python/Vapor "$ASSETS_PY/site-packages/"
# 剔除仓库里可能残留的 __pycache__（含非 3.15 的 .pyc），避免打进 APK 且版本不符。
find "$ASSETS_PY/site-packages/Vapor" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
for abi in arm64-v8a armeabi-v7a; do
  rm -rf "$ASSETS_PY/pyext/$abi"
  mkdir -p "$ASSETS_PY/pyext/$abi"
  cp -r "build/pyext/$abi/." "$ASSETS_PY/pyext/$abi/"
done
# 同时装进本机 CPython 运行时树，便于本机/模拟器直接验证
for arch in arm64 arm32; do
  if [ -d "build/cpython/$arch" ]; then
    python3 scripts/install_to_cpython.py --home "build/cpython/$arch" --abi "$arch" || true
  fi
done

# D：静态模式下 arm32 没有独立 libpython.so，所有 arm32 扩展（CPython 自带 lib-dynload
# 与 PyO3 扩展）原本 DT_NEEDED 指向 libpython3.15.so，需改写为 libvapor.so（其导出了 Py*）。
if [ "${VAPOR_STATIC_PYTHON:-0}" = "1" ]; then
  echo "---------- [static] 改写 arm32 扩展 DT_NEEDED: libpython3.15.so -> libvapor.so ----------"
  # patchelf 必须真正在 PATH 上；pip 装到前缀/用户 bin 时常见不在 PATH，导致改写静默失败。
  # 统一收敛到持久前缀并加入 PATH，随后做硬校验，缺一不可。
  PATCHELF_PREFIX="${VAPOR_PATCHELF_PREFIX:-/workspace/.pytools}"
  if ! command -v patchelf >/dev/null 2>&1 && [ -x "$PATCHELF_PREFIX/bin/patchelf" ]; then
    export PATH="$PATCHELF_PREFIX/bin:$PATH"
  fi
  if ! command -v patchelf >/dev/null 2>&1; then
    echo "[info] 安装 patchelf（静态模式改写 DT_NEEDED 需要）"
    python3 -m pip install -q --prefix "$PATCHELF_PREFIX" patchelf \
      || { echo "[FATAL] 需要 patchelf" >&2; exit 1; }
    export PATH="$PATCHELF_PREFIX/bin:$PATH"
  fi
  command -v patchelf >/dev/null 2>&1 || { echo "[FATAL] patchelf 不可用" >&2; exit 1; }

  rewrite_needed() {
    local d="$1" n=0 f needed
    [ -d "$d" ] || return 0
    while IFS= read -r f; do
      # 不要用 `patchelf ... | grep -q`：grep -q 命中即退出会让 patchelf 收到 SIGPIPE，
      # 在 set -o pipefail 下整条管道返回非零，if 会误判为“无匹配”而跳过改写（时有时无）。
      needed="$(patchelf --print-needed "$f" 2>/dev/null || true)"
      case "$needed" in
        *libpython3.15.so*)
          patchelf --replace-needed libpython3.15.so libvapor.so "$f" && n=$((n + 1))
          ;;
      esac
    done < <(find "$d" -type f -name '*.so')
    echo "[static] $(basename "$d"): 改写 $n 个 .so"
  }
  rewrite_needed "$ASSETS_PY/stdlib/lib-dynload_arm32"
  rewrite_needed "$ASSETS_PY/pyext/armeabi-v7a"

  # 硬校验：arm32 两处扩展不得再依赖 libpython3.15.so，否则真机 dlopen 必失败。
  leftover="$(
    for d in "$ASSETS_PY/stdlib/lib-dynload_arm32" "$ASSETS_PY/pyext/armeabi-v7a"; do
      [ -d "$d" ] && find "$d" -type f -name '*.so' -exec patchelf --print-needed {} \; 2>/dev/null
    done | grep -c '^libpython3.15.so$' || true
  )"
  if [ "${leftover:-0}" -ne 0 ]; then
    echo "[FATAL] 静态模式下仍有 $leftover 个 arm32 扩展依赖 libpython3.15.so" >&2
    exit 1
  fi
  echo "[static] 校验通过：arm32 扩展均指向 libvapor.so"
fi

echo "========== [7/7] 组装两个 APK（aapt2 + javac + d8 + aapt + apksigner） =========="
./scripts/assemble_apk.sh renderer
./scripts/assemble_apk.sh packager

echo ""
echo "========== 构建完成 =========="
ls -lh "$OUT"/*.apk 2>/dev/null || true
echo "提示：APK 打包/签名细节见 scripts/assemble_apk.sh；真机 adb install 即可。"
