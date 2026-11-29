//! JNI 桥接 crate：函数表布局 + 通用 JNI 调用。
//!
//! * [`table`] —— JNINativeInterface_ / JNIInvokeInterface_ 的 repr(C) 镜像，
//!   由编译器按目标指针宽度自动算偏移，arm32/arm64 通用。
//! * [`jni`] —— JavaVM* 注入、句柄化对象、JSON 协议调用任意 JNI。

pub mod table;
pub mod jni;
