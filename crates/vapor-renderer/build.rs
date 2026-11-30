// 启动性能 D：把 arm32 libpython 静态链入 libvapor.so。
//
// 背景：默认方案是 libvapor.so 运行期 dlopen 独立的 libpython3.15.so；D 改为把
// libpython3.15.a 整体（--whole-archive）链进 libvapor.so，去掉独立的 libpython.so，
// 减少一次 .so 加载与重定位。
//
// 关键：Rust cdylib 会附带一个匿名 version script（`local: *`）隐藏非公开符号，
// 导致静态链入的 Py* 也不导出，PyO3/标准库扩展就解析不到。lld 对多个匿名
// version script 取「并集」：再追加一个只 `global: Py*; _Py*` 的脚本，即可在保留
// Rust 导出面的同时把 libpython 的 C API 放出来。
//
// 仅当 VAPOR_STATIC_PYTHON=1 且目标为 arm32(arm) 时生效；arm64 仍用官方 .so。
fn main() {
    println!("cargo:rerun-if-env-changed=VAPOR_STATIC_PYTHON");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("android") {
        return;
    }
    if std::env::var("VAPOR_STATIC_PYTHON").ok().as_deref() != Some("1") {
        return;
    }
    if std::env::var("CARGO_CFG_TARGET_ARCH").unwrap_or_default() != "arm" {
        return;
    }
    let manifest = match std::env::var("CARGO_MANIFEST_DIR") {
        Ok(m) => m,
        Err(_) => return,
    };
    let root = std::path::Path::new(&manifest).join("../..");
    let candidates = [
        root.join("build/cpython/arm32/lib"),
        root.join("build/cpython/arm32"),
        root.join("lib/armeabi-v7a"),
    ];
    let dir = candidates
        .iter()
        .find(|d| d.join("libpython3.15.a").exists());
    let dir = match dir {
        Some(d) => d.clone(),
        None => {
            println!("cargo:warning=VAPOR_STATIC_PYTHON=1 但未找到 arm32 libpython3.15.a，跳过静态链接");
            return;
        }
    };
    let archive = dir.join("libpython3.15.a");
    let out = std::path::PathBuf::from(std::env::var("OUT_DIR").unwrap_or_default());
    let ver = out.join("vapor_py_export.ver");
    std::fs::write(&ver, "{ global: Py*; _Py*; PyInit_*; };\n").ok();

    println!("cargo:rerun-if-changed={}", archive.display());
    println!("cargo:rustc-link-arg=-Wl,--whole-archive");
    println!("cargo:rustc-link-arg={}", archive.display());
    println!("cargo:rustc-link-arg=-Wl,--no-whole-archive");
    println!("cargo:rustc-link-arg=-Wl,--version-script={}", ver.display());
    // libpython 依赖系统 zlib（zipimport 等）；其余 libc/libm/libdl/liblog 由 NDK 提供。
    println!("cargo:rustc-link-lib=dylib=z");
    println!("cargo:warning=已静态链接 {} 进 libvapor.so", archive.display());
}
