package com.vapor;

import android.content.Context;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/**
 * 纯 Java 的崩溃看护：不依赖 Rust / Python，二者崩了之后本类仍可用。
 *
 * 职责：
 *  1. 不阻塞的守护线程（daemon）低频轮询 native 心跳（vapor_heartbeat_age_ms），
 *     超过阈值即判 native 卡死/崩溃；
 *  2. 主动上报入口：native 通过 vapor_report_crash 写入崩溃信息，守护线程读走；
 *  3. 抓 logcat（-d -t）作为日志主体，附加 Java 未捕获异常栈；
 *  4. 触发时启动 {@link LogActivity} 全屏日志页，用户可一键复制。
 *
 * 所有 native 调用都用 ctypes 等价的 JNI：System.loadLibrary 已由 RendererActivity
 * 完成，这里通过 {@code native} 声明绑定 same library。
 */
public final class VaporCrash {
    private static final String TAG = "vapor.crash";

    // 心跳超时阈值：连续这么久没有新帧就判崩溃。低端机/后台可能偶发长帧，取 8s 保守值。
    private static final long HEARTBEAT_TIMEOUT_MS = 8000L;
    private static final long POLL_PERIOD_MS = 1000L;

    private static volatile boolean installed = false;
    private static volatile boolean popped = false;   // 避免重复弹窗
    private static Context appContext = null;
    private static final StringBuilder EXTRA = new StringBuilder();
    private static ScheduledExecutorService guard = null;

    static {
        System.loadLibrary("vapor");
    }

    // ---- native：标准 JNI 命名，对应 Rust 的 Java_com_vapor_VaporCrash_* ----
    // nativeTakeCrash 返回 JSON 字符串 {level,msg} 或 ""（无崩溃），避免 JNI 数组操作。
    private static native long nativeHeartbeatAgeMs();
    private static native String nativeTakeCrash();

    /** 在 RendererActivity.onCreate 里调用一次，幂等。 */
    public static synchronized void install(Context ctx) {
        if (installed) return;
        installed = true;
        appContext = ctx.getApplicationContext();

        // Java 层未捕获异常也纳入日志（Rust/Python 崩了以外的第三种崩溃）。
        Thread.UncaughtExceptionHandler prev = Thread.getDefaultUncaughtExceptionHandler();
        Thread.setDefaultUncaughtExceptionHandler((thread, throwable) -> {
            append("Java 未捕获异常 @ " + thread.getName());
            append(stackToString(throwable));
            pop();  // 尽量弹出；主线程可能已崩，LogActivity 用新任务栈兜底
            if (prev != null) prev.uncaughtException(thread, throwable);
        });

        // 守护线程：daemon，绝不阻塞 App 退出；用固定速率轮询，异常吞掉不影响主链路。
        guard = Executors.newSingleThreadScheduledExecutor(r -> {
            Thread t = new Thread(r, "vapor-guard");
            t.setDaemon(true);
            return t;
        });
        guard.scheduleWithFixedDelay(VaporCrash::check, POLL_PERIOD_MS, POLL_PERIOD_MS,
                TimeUnit.MILLISECONDS);
        Log.i(TAG, "看护已启动：心跳超时=" + HEARTBEAT_TIMEOUT_MS + "ms");
    }

    /** 供 native/Python 主动调用：把一条错误追加到日志并立即弹窗。 */
    public static void report(String level, String message) {
        append("[" + level + "] " + message);
        pop();
    }

    /** JNI 精简入口：native 主动上报（签名 (Ljava/lang/String;Ljava/lang/String;)V）。 */
    public static void onReport(String level, String message) {
        report(level, message);
    }

    private static void check() {
        try {
            // 1) 先取 native 主动上报的崩溃信息（Python 初始化失败等）。
            String crash = nativeTakeCrash();
            if (crash != null && !crash.isEmpty()) {
                append("[native] " + crash);
                Log.e(TAG, "native 上报崩溃: " + crash);
                pop();
                return;
            }
            // 2) 心跳超时判定：仅在引擎已就绪（age>0）时检查。
            long age = nativeHeartbeatAgeMs();
            if (age > HEARTBEAT_TIMEOUT_MS) {
                append("native 心跳超时：" + age + "ms 未上屏，判定 Rust/渲染线程崩溃或卡死");
                Log.e(TAG, "心跳超时 " + age + "ms");
                pop();
            }
        } catch (Throwable t) {
            // 守护线程里任何异常都不能冒出去，否则调度器会停掉后续检查。
            Log.w(TAG, "看护检查异常", t);
        }
    }

    private static void append(String line) {
        synchronized (EXTRA) {
            EXTRA.append(line).append('\n');
            if (EXTRA.length() > 200_000) {
                EXTRA.delete(0, EXTRA.length() - 200_000);
            }
        }
    }

    /** 抓取 logcat 快照 + 附加信息（崩溃栈 / native 上报）。 */
    public static String collectLogs() {
        StringBuilder sb = new StringBuilder();
        sb.append("===== Vapor OS 崩溃日志 =====\n");
        sb.append("时间: ").append(new java.util.Date()).append("\n");
        sb.append("PID: ").append(android.os.Process.myPid()).append("\n");
        sb.append("ABI: ").append(android.os.Build.SUPPORTED_ABIS.length > 0
                ? android.os.Build.SUPPORTED_ABIS[0] : "?").append("\n");
        sb.append("设备: ").append(android.os.Build.MODEL).append("\n\n");
        sb.append("----- logcat (vapor + AndroidRuntime) -----\n");
        sb.append(readLogcat());
        sb.append("\n----- 附加（Java 栈 / native 上报）-----\n");
        synchronized (EXTRA) {
            sb.append(EXTRA);
        }
        return sb.toString();
    }

    /** -d 一次性导出，不跟随；限制行数避免日志过长。 */
    private static String readLogcat() {
        StringBuilder out = new StringBuilder();
        Process proc = null;
        try {
            proc = Runtime.getRuntime().exec(
                    new String[]{"logcat", "-d", "-t", "600", "-v", "threadtime",
                            "vapor:I", "vapor.crash:I", "AndroidRuntime:E", "*:S"});
            BufferedReader reader = new BufferedReader(
                    new InputStreamReader(proc.getInputStream(), java.nio.charset.StandardCharsets.UTF_8));
            String line;
            int count = 0;
            while ((line = reader.readLine()) != null && count++ < 800) {
                out.append(line).append('\n');
            }
        } catch (Throwable t) {
            out.append("(logcat 读取失败: ").append(t).append(")\n");
        } finally {
            if (proc != null) proc.destroy();
        }
        return out.toString();
    }

    private static String stackToString(Throwable t) {
        java.io.StringWriter w = new java.io.StringWriter();
        t.printStackTrace(new java.io.PrintWriter(w));
        return w.toString();
    }

    /** 启动全屏日志页（只弹一次，主线程执行，NEW_TASK 避免依赖可能已崩的 Activity）。 */
    private static void pop() {
        if (popped || appContext == null) return;
        popped = true;
        new Handler(Looper.getMainLooper()).post(() -> {
            try {
                Intent i = new Intent(appContext, LogActivity.class);
                i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                i.addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP);
                appContext.startActivity(i);
                Log.i(TAG, "已弹出全屏日志页");
            } catch (Throwable t) {
                Log.e(TAG, "弹日志页失败", t);
                popped = false; // 允许后续重试
            }
        });
    }

    /** 允许用户在日志页点「继续」后复位，便于再次崩溃时再弹。 */
    public static void resetPopped() {
        popped = false;
    }
}
