package com.vapor;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.graphics.Color;
import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

/**
 * 全屏日志页：纯 Java，不依赖 Rust/Python。
 * Rust/Python/Java 任一崩溃时用 VaporCrash 弹出，展示 logcat + 崩溃栈，
 * 提供「复制全部」把完整日志放进剪贴板，方便直接粘贴上报。
 */
public class LogActivity extends Activity {

    private TextView logView;
    private String fullText = "";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(Color.rgb(24, 26, 32));

        // 根容器：深色背景，纵向排布 [标题栏, 日志]
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(18, 20, 26));

        root.addView(titleBar());

        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.rgb(18, 20, 26));
        logView = new TextView(this);
        logView.setTextColor(Color.rgb(220, 225, 235));
        logView.setTextSize(12f);
        logView.setTypeface(android.graphics.Typeface.MONOSPACE);
        logView.setTextIsSelectable(true);   // 支持手动选择复制
        int pad = dp(12);
        logView.setPadding(pad, pad, pad, pad);
        logView.setLayoutParams(new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        scroll.addView(logView, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        scroll.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));
        root.addView(scroll);

        setContentView(root);

        // 收集日志（放后台线程，避免 logcat 命令卡 UI）
        new Thread(() -> {
            String logs = VaporCrash.collectLogs();
            fullText = logs;
            runOnUiThread(() -> logView.setText(logs));
        }, "vapor-logcat").start();
    }

    /** 顶部标题栏：标题 + 复制全部 + 继续（复位弹窗标志后关闭）。 */
    private View titleBar() {
        LinearLayout bar = new LinearLayout(this);
        bar.setOrientation(LinearLayout.HORIZONTAL);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setBackgroundColor(Color.rgb(32, 35, 44));
        int pad = dp(10);
        bar.setPadding(pad, pad, pad, pad);

        TextView title = new TextView(this);
        title.setText("Vapor 崩溃日志");
        title.setTextColor(Color.WHITE);
        title.setTextSize(16f);
        title.setLayoutParams(new LinearLayout.LayoutParams(0,
                ViewGroup.LayoutParams.WRAP_CONTENT, 1f));
        bar.addView(title);

        bar.addView(button("复制全部", v -> copyAll()));
        bar.addView(button("继续", v -> {
            VaporCrash.resetPopped();
            finish();
        }));
        return bar;
    }

    private Button button(String text, View.OnClickListener l) {
        Button b = new Button(this);
        b.setText(text);
        b.setTextSize(13f);
        b.setTextColor(Color.WHITE);
        b.setBackgroundColor(Color.rgb(80, 100, 160));
        b.setOnClickListener(l);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.leftMargin = dp(6);
        b.setLayoutParams(lp);
        return b;
    }

    /** 把完整日志写入系统剪贴板。 */
    private void copyAll() {
        try {
            ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
            String text = fullText.isEmpty() ? logView.getText().toString() : fullText;
            cm.setPrimaryClip(ClipData.newPlainText("Vapor 崩溃日志", text));
            Toast.makeText(this, "日志已复制（" + text.length() + " 字）", Toast.LENGTH_SHORT).show();
        } catch (Throwable t) {
            Toast.makeText(this, "复制失败: " + t.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    @Override
    protected void onDestroy() {
        VaporCrash.resetPopped();
        super.onDestroy();
    }

    private int dp(int v) {
        return (int) (v * getResources().getDisplayMetrics().density);
    }
}
