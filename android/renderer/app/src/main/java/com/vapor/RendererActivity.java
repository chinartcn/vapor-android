package com.vapor;

import android.app.Activity;
import android.app.WallpaperManager;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.drawable.BitmapDrawable;
import android.graphics.drawable.Drawable;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.media.MediaPlayer;
import android.net.Uri;
import android.os.Bundle;
import android.provider.MediaStore;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.view.animation.AlphaAnimation;
import android.widget.FrameLayout;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;

/**
 * app1 纯渲染器入口。
 *
 * 自己持有 SurfaceView，在 Surface 就绪后把底层 ANativeWindow 交给 Rust：
 *   - nativeInit(Surface, w, h)：从 Surface 取 ANativeWindow、初始化 EGL/GLES，
 *     启动内嵌 CPython 执行逻辑包 main.py，并从 JNIEnv 取 JavaVM* 注入 JNI 桥接层。
 *   - nativeResize(w, h)：Surface 尺寸变化时调整帧缓冲。
 *   - nativeRender()：把共享内存帧缓冲上传 GLES 并交换缓冲。
 *   - nativeShutdown()：释放渲染与 Python 资源。
 */
public class RendererActivity extends Activity implements SurfaceHolder.Callback {
    static {
        System.loadLibrary("vapor");
    }

    private native void nativeInit(Surface surface, int w, int h, float density,
                                   String appDir, String privateDir);
    private native void nativeResize(int w, int h);
    private native void nativeRender();
    private native void nativeShutdown();
    private native void nativePause();
    private native void nativeResume(Surface surface);
    private native boolean nativeIsReady();
    private native void nativeTouch(int action, float x, float y,
                                    int pointerId, int pointerCount, float x2, float y2);
    private native boolean nativeKey(int keycode, int action);
    private native void nativeWheel(float dx, float dy);
    private native void nativePermissionResult(int code, boolean granted);

    private RenderThread renderThread;
    private Thread initThread;
    private volatile boolean running = false;
    /** nativeInit 是否已建立过 GL（区分首次启动 / 切回前台）。 */
    private volatile boolean initialized = false;

    /** 启动期覆盖层：盖住 SurfaceView 的洞，首帧提交后淡出移除。 */
    private volatile View splashOverlay;

    /** 通知点击带来的目标路由；由 Python 通过 consumePendingRoute() 取走并清零。 */
    private static volatile String pendingRoute;

    /** 当前前台 Activity 实例：供静态 Java 能力桥（拍照 / 壁纸解码）回调主线程。 */
    private static volatile RendererActivity activity;

    /** 拍照结果（RGBA 载荷，Base64 过桥）；consumePhoto 读取后清空。 */
    private static volatile byte[] pendingPhoto;

    /** 拍照原图的 MediaStore 输出 Uri（相机写入，读回后删除）。 */
    private static volatile Uri pendingPhotoUri;

    /** 拍照原图最长边上限：足够清晰，又不会让 Base64 载荷过大。 */
    private static final int PHOTO_MAX_SIDE = 1024;

    private static final int REQ_TAKE_PHOTO = 9001;

    /** 供 Python 读取并消费启动路由：同一条通知只导航一次。 */
    public static String consumePendingRoute() {
        String route = pendingRoute;
        pendingRoute = null;
        return route;
    }

    // ---- 图片 / 拍照 / 网络能力桥（供 Python MediaBridge 调用） ----

    /** 取回并清空拍照结果（Base64："8 字节头 + RGBA"）；无则返回 null。 */
    public static String consumePhoto() {
        byte[] v = pendingPhoto;
        pendingPhoto = null;
        return v == null ? null : android.util.Base64.encodeToString(v, android.util.Base64.NO_WRAP);
    }

    /** 读系统壁纸 → 缩放到 maxSide → Base64("8 字节头 + RGBA")；失败返回 ""。 */
    public static String decodeWallpaper(int maxSide) {
        try {
            RendererActivity act = activity;
            if (act == null) return "";
            WallpaperManager wm = WallpaperManager.getInstance(act.getApplicationContext());
            Drawable d = wm.getDrawable();
            if (d == null) return "";
            Bitmap bmp = decodeDrawable(d, maxSide);
            return encodeBitmap(bmp);
        } catch (Throwable t) {
            android.util.Log.w("vapor", "decodeWallpaper 失败", t);
            return "";
        }
    }

    /** 下载图片 URL → 缩放 → Base64("8 字节头 + RGBA")；失败返回 ""。 */
    public static String decodeUrlToRgba(String urlStr, int maxSide) {
        HttpURLConnection conn = null;
        try {
            if (maxSide <= 0) maxSide = 512;
            URL url = new URL(urlStr);
            // 第一遍只读尺寸，算 inSampleSize，避免大图按原尺寸整张解码。
            BitmapFactory.Options bounds = new BitmapFactory.Options();
            bounds.inJustDecodeBounds = true;
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(8000);
            try (InputStream in = conn.getInputStream()) {
                BitmapFactory.decodeStream(in, null, bounds);
            } finally {
                conn.disconnect();
                conn = null;
            }
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0) return "";
            int sample = 1;
            int longSide = Math.max(bounds.outWidth, bounds.outHeight);
            while (longSide / (sample * 2) >= maxSide) sample *= 2;

            Bitmap bmp;
            conn = (HttpURLConnection) url.openConnection();
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(8000);
            BitmapFactory.Options opts = new BitmapFactory.Options();
            opts.inSampleSize = sample;
            try (InputStream in = conn.getInputStream()) {
                bmp = BitmapFactory.decodeStream(in, null, opts);
            }
            if (bmp == null) return "";
            float s = Math.min(1f, (float) maxSide / Math.max(bmp.getWidth(), bmp.getHeight()));
            Bitmap scaled = Bitmap.createScaledBitmap(bmp,
                    Math.max(1, (int) (bmp.getWidth() * s)),
                    Math.max(1, (int) (bmp.getHeight() * s)), true);
            if (scaled != bmp) bmp.recycle();
            String out = encodeBitmap(scaled);
            scaled.recycle();
            return out;
        } catch (Throwable t) {
            android.util.Log.w("vapor", "decodeUrlToRgba 失败: " + t);
            return "";
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /** HTTP GET，返回响应字符串；在 core.task 的后台线程里调用。 */
    public static String httpGet(String urlStr) {
        HttpURLConnection conn = null;
        try {
            URL url = new URL(urlStr);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(8000);
            try (InputStream in = conn.getInputStream()) {
                ByteArrayOutputStream bos = new ByteArrayOutputStream();
                byte[] buf = new byte[8192];
                int n;
                while ((n = in.read(buf)) != -1) bos.write(buf, 0, n);
                return new String(bos.toByteArray(), java.nio.charset.StandardCharsets.UTF_8);
            }
        } catch (Throwable t) {
            android.util.Log.w("vapor", "httpGet 失败: " + t);
            return "";
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    /** 调起系统相机：API 29+ 用 MediaStore 输出拿原图，否则回退缩略图。 */
    public static void takePhoto() {
        final RendererActivity act = activity;
        if (act == null) return;
        act.runOnUiThread(() -> {
            Intent take = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            pendingPhotoUri = null;
            // <29 写 MediaStore 需要存储权限；未申请时直接走缩略图，避免弹一次失败。
            if (android.os.Build.VERSION.SDK_INT >= 29) {
                try {
                    android.content.ContentValues cv = new android.content.ContentValues();
                    cv.put(MediaStore.Images.Media.DISPLAY_NAME,
                            "vapor_" + System.currentTimeMillis() + ".jpg");
                    cv.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
                    cv.put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/Vapor");
                    cv.put(MediaStore.Images.Media.IS_PENDING, 1);
                    Uri uri = act.getContentResolver().insert(
                            MediaStore.Images.Media.EXTERNAL_CONTENT_URI, cv);
                    if (uri != null) {
                        take.putExtra(MediaStore.EXTRA_OUTPUT, uri);
                        take.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                                | Intent.FLAG_GRANT_READ_URI_PERMISSION);
                        pendingPhotoUri = uri;
                    }
                } catch (Throwable t) {
                    android.util.Log.w("vapor", "拍照原图不可用，回退缩略图: " + t);
                    pendingPhotoUri = null;
                }
            }
            try {
                act.startActivityForResult(take, REQ_TAKE_PHOTO);
            } catch (Throwable t) {
                android.util.Log.w("vapor", "takePhoto 失败", t);
            }
        });
    }

    @Override
    protected void onActivityResult(int req, int result, Intent data) {
        super.onActivityResult(req, result, data);
        if (req != REQ_TAKE_PHOTO) return;
        Uri out = pendingPhotoUri;
        pendingPhotoUri = null;
        try {
            Bitmap bmp = null;
            if (result == RESULT_OK) {
                if (out != null) {
                    bmp = decodePhotoUri(out);
                }
                if (bmp == null && data != null) {   // 回退：相机直接回传的缩略图
                    Bundle b = data.getExtras();
                    bmp = (b == null) ? null : (Bitmap) b.get("data");
                }
            }
            if (bmp != null) {
                pendingPhoto = payload(bmp.getWidth(), bmp.getHeight(), bitmapToRgba(bmp));
            }
        } catch (Throwable t) {
            android.util.Log.w("vapor", "读取拍照结果失败", t);
        } finally {
            if (out != null) {
                try { getContentResolver().delete(out, null, null); }
                catch (Throwable ignored) {}
            }
        }
    }

    /** 从 MediaStore Uri 采样解码并缩到 PHOTO_MAX_SIDE，避免原图整张进内存。 */
    private Bitmap decodePhotoUri(Uri uri) {
        try {
            BitmapFactory.Options bounds = new BitmapFactory.Options();
            bounds.inJustDecodeBounds = true;
            try (InputStream in = getContentResolver().openInputStream(uri)) {
                if (in == null) return null;
                BitmapFactory.decodeStream(in, null, bounds);
            }
            if (bounds.outWidth <= 0 || bounds.outHeight <= 0) return null;
            int sample = 1;
            int longSide = Math.max(bounds.outWidth, bounds.outHeight);
            while (longSide / (sample * 2) >= PHOTO_MAX_SIDE) sample *= 2;
            BitmapFactory.Options opts = new BitmapFactory.Options();
            opts.inSampleSize = sample;
            Bitmap bmp;
            try (InputStream in = getContentResolver().openInputStream(uri)) {
                if (in == null) return null;
                bmp = BitmapFactory.decodeStream(in, null, opts);
            }
            if (bmp == null) return null;
            float s = Math.min(1f,
                    (float) PHOTO_MAX_SIDE / Math.max(bmp.getWidth(), bmp.getHeight()));
            if (s >= 1f) return bmp;
            Bitmap scaled = Bitmap.createScaledBitmap(bmp,
                    Math.max(1, (int) (bmp.getWidth() * s)),
                    Math.max(1, (int) (bmp.getHeight() * s)), true);
            if (scaled != bmp) bmp.recycle();
            return scaled;
        } catch (Throwable t) {
            android.util.Log.w("vapor", "解码拍照原图失败: " + t);
            return null;
        }
    }

    // ---- MediaPlayer 播放（文档4 区块，独立于上面的图片/网络桥）----

    private static MediaPlayer mediaPlayer;
    /** 最近一次播放失败信息；由 Python consumeAudioError() 取走并清零。 */
    private static volatile String audioError;

    // ---- 音频焦点：来电/其它 App 播放时让出并暂停 ----
    private static AudioManager audioManager;
    private static AudioFocusRequest focusRequest;
    private static AudioManager.OnAudioFocusChangeListener focusListener;
    private static boolean pausedByFocus;

    private static AudioManager.OnAudioFocusChangeListener focusListener() {
        if (focusListener == null) {
            focusListener = change -> {
                try {
                    if (change == AudioManager.AUDIOFOCUS_LOSS
                            || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
                        if (mediaPlayer != null && mediaPlayer.isPlaying()) {
                            mediaPlayer.pause();
                            pausedByFocus = true;
                        }
                    } else if (change == AudioManager.AUDIOFOCUS_GAIN && pausedByFocus) {
                        if (mediaPlayer != null) mediaPlayer.start();
                        pausedByFocus = false;
                    }
                } catch (Exception ignored) {}
            };
        }
        return focusListener;
    }

    private static void requestAudioFocus() {
        try {
            if (activity == null) return;
            if (audioManager == null) {
                audioManager = (AudioManager) activity.getSystemService(Activity.AUDIO_SERVICE);
            }
            if (audioManager == null) return;
            if (android.os.Build.VERSION.SDK_INT >= 26) {
                focusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                        .setAudioAttributes(new AudioAttributes.Builder()
                                .setUsage(AudioAttributes.USAGE_MEDIA)
                                .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build())
                        .setOnAudioFocusChangeListener(focusListener())
                        .build();
                audioManager.requestAudioFocus(focusRequest);
            } else {
                audioManager.requestAudioFocus(focusListener(),
                        AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN);
            }
        } catch (Exception ignored) {}
    }

    private static void abandonAudioFocus() {
        try {
            if (audioManager == null) return;
            if (android.os.Build.VERSION.SDK_INT >= 26 && focusRequest != null) {
                audioManager.abandonAudioFocusRequest(focusRequest);
            } else {
                audioManager.abandonAudioFocus(focusListener());
            }
            focusRequest = null;
            pausedByFocus = false;
        } catch (Exception ignored) {}
    }

    /** Python 读取并清空播放错误：每次只消费一次，供切换下一首。 */
    public static String consumeAudioError() {
        String err = audioError;
        audioError = null;
        return err;
    }

    /** 播放音频 URL（iTunes https m4a 或本地文件路径）；完成回调由 Python 轮询控制。 */
    public static void playAudio(String url) {
        MediaPlayer old = mediaPlayer;
        // 先摘掉旧 player 的回调并置空槽位：旧 prepareAsync 即使稍后回调，
        // 身份校验（mp != mediaPlayer）也会拒绝启动，避免污染新歌。
        mediaPlayer = null;
        if (old != null) {
            try { old.setOnPreparedListener(null); } catch (Exception ignored) {}
            try { old.setOnErrorListener(null); } catch (Exception ignored) {}
            try { old.release(); } catch (Exception ignored) {}
        }
        audioError = null;
        requestAudioFocus();
        MediaPlayer player = new MediaPlayer();
        mediaPlayer = player;
        try {
            player.setDataSource(url);
            player.setAudioAttributes(new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build());
            player.setOnPreparedListener(mp -> {
                if (mp != mediaPlayer) return;  // 过期回调，当前已换歌
                try { mp.start(); } catch (Exception ignored) {}
            });
            player.setOnErrorListener((mp, what, extra) -> {
                // 过期 player 的错误不能污染当前播放的错误状态。
                if (mp == mediaPlayer) {
                    android.util.Log.w("vapor", "MediaPlayer 错误: " + what + "/" + extra);
                    audioError = "MediaPlayer error " + what + "/" + extra;
                }
                return true;
            });
            player.prepareAsync();
        } catch (Exception e) {
            android.util.Log.w("vapor", "playAudio 失败: " + e);
            audioError = "playAudio failed: " + e;
        }
    }

    public static void pauseAudio() {
        if (mediaPlayer != null) {
            try { mediaPlayer.pause(); } catch (Exception ignored) {}
        }
    }

    public static void resumeAudio() {
        if (mediaPlayer != null) {
            try { mediaPlayer.start(); } catch (Exception ignored) {}
        }
    }

    public static void stopAudio() {
        MediaPlayer player = mediaPlayer;
        mediaPlayer = null;
        if (player != null) {
            try { player.setOnPreparedListener(null); } catch (Exception ignored) {}
            try { player.setOnErrorListener(null); } catch (Exception ignored) {}
            try { player.stop(); } catch (Exception ignored) {}
            try { player.release(); } catch (Exception ignored) {}
        }
        abandonAudioFocus();
    }

    public static int audioPosition() {
        try { return mediaPlayer == null ? 0 : mediaPlayer.getCurrentPosition(); }
        catch (Exception e) { return 0; }
    }

    public static int audioDuration() {
        try { return mediaPlayer == null ? 0 : mediaPlayer.getDuration(); }
        catch (Exception e) { return 0; }
    }

    public static boolean audioPlaying() {
        try { return mediaPlayer != null && mediaPlayer.isPlaying(); }
        catch (Exception e) { return false; }
    }

    /** 把 Bitmap 编成 Base64("8 字节小端 (宽,高) + RGBA")。 */
    private static String encodeBitmap(Bitmap bmp) {
        if (bmp == null) return "";
        try {
            return android.util.Base64.encodeToString(
                    payload(bmp.getWidth(), bmp.getHeight(), bitmapToRgba(bmp)),
                    android.util.Base64.NO_WRAP);
        } finally {
            bmp.recycle();
        }
    }

    private static byte[] payload(int w, int h, byte[] rgba) {
        byte[] out = new byte[8 + rgba.length];
        ByteBuffer.wrap(out).order(ByteOrder.LITTLE_ENDIAN).putInt(w).putInt(h);
        System.arraycopy(rgba, 0, out, 8, rgba.length);
        return out;
    }

    private void captureRoute(Intent intent) {
        if (intent != null) {
            String route = intent.getStringExtra("vapor_route");
            if (route != null) {
                pendingRoute = route;
            }
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        captureRoute(intent);
    }

    @Override
    public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        activity = this;
        captureRoute(getIntent());
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        // 安装纯 Java 崩溃看护：守护线程不阻塞地检查 native 心跳，
        // Rust/Python 崩了也能弹全屏日志供复制。必须在解压 assets 之前装，
        // 这样解压/加载阶段的失败也能被看护捕获。
        VaporCrash.install(this);
        // 壁纸取色：在 CPython 初始化（nativeInit）之前把主色写入进程环境，
        // Python 侧 Vapor.theme.dynamic_color.system_seed() 会读取 VAPOR_SYSTEM_SEED。
        applyWallpaperSeed();
        // 把内置 Python 运行时与逻辑包解压到私有目录，供 Rust 内嵌 CPython 加载。
        // 标准库有上千个文件，绝不能每次启动都全量重解压；用 APK 的修改时间做版本戳，
        // 仅在首次安装 / 升级后解压一次（否则低端机启动会被 IO 拖到 ANR）。
        try {
            File files = getFilesDir();
            File stamp = new File(files, ".vapor_assets_stamp");
            long apkTime = new File(getPackageCodePath()).lastModified();
            boolean needExtract = !assetsUpToDate(stamp, apkTime);
            android.util.Log.i("vapor", "启动 build=perf2 pid=" + android.os.Process.myPid()
                    + " apkTime=" + apkTime + " 解压=" + needExtract);
            if (needExtract) {
                long t0 = System.currentTimeMillis();
                copyAssets("python", new File(files, "python"));
                // 按当前 ABI 把 PyO3 扩展（Vapor._core/_ui/_sdk）复制到 site-packages，
                // 因为同一个 APK 里两个架构的 .so 同名，只能按机型选一份。
                copyAssets("python/pyext/" + abiTag(), new File(files, "python/site-packages"));
                copyAssets("app", new File(files, "app"));
                writeStamp(stamp, apkTime);
                android.util.Log.i("vapor", "assets 解压完成 " + (System.currentTimeMillis() - t0) + "ms");
            }
        } catch (IOException e) {
            android.util.Log.e("vapor", "解压 assets 失败", e);
        }
        // FrameLayout 承载：底层 SurfaceView 会在窗口上挖透明洞，CPython 初始化
        // 到首帧提交约有数秒空窗；上层用 splash 覆盖层填住，首帧后再淡出。
        FrameLayout root = new FrameLayout(this);

        SurfaceView view = new SurfaceView(this);
        view.getHolder().addCallback(this);
        view.setFocusable(true);
        view.setFocusableInTouchMode(true);
        view.setOnTouchListener((v, event) -> {
            forwardTouch(event);
            return true;
        });
        root.addView(view, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        View splash = new View(this);
        // R 由 aapt2 按 AndroidManifest 的 package（com.vapor.shell）生成，
        // Java 包名是 com.vapor，需用全限定名引用。
        splash.setBackgroundResource(com.vapor.shell.R.drawable.splash);
        root.addView(splash, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        splashOverlay = splash;
        // 兜底：Python 未通知（旧包 / 启动失败）时也必须撤掉覆盖层，不能永远停在 splash。
        splash.postDelayed(this::dismissSplash, 10000);

        setContentView(root);
    }

    /** 首帧渲染完成后由 Python 通过 JNI 调用，撤掉启动覆盖层。 */
    public static void notifyFirstFrame() {
        RendererActivity a = activity;
        if (a != null) a.runOnUiThread(a::dismissSplash);
    }

    /** 淡出并移除 splash 覆盖层；幂等，重复调用安全。 */
    private void dismissSplash() {
        final View overlay = splashOverlay;
        if (overlay == null) return;
        splashOverlay = null;
        AlphaAnimation fade = new AlphaAnimation(1f, 0f);
        fade.setDuration(220);
        fade.setFillAfter(true);
        fade.setAnimationListener(new android.view.animation.Animation.AnimationListener() {
            @Override public void onAnimationStart(android.view.animation.Animation a) {}
            @Override public void onAnimationRepeat(android.view.animation.Animation a) {}
            @Override public void onAnimationEnd(android.view.animation.Animation a) {
                ViewGroup parent = (ViewGroup) overlay.getParent();
                if (parent != null) parent.removeView(overlay);
            }
        });
        overlay.startAnimation(fade);
    }

    /**
     * 把 MotionEvent 归一化成 (down/up/move/cancel + 单指针坐标) 转发给 Rust。
     * 多指：按 actionIndex 取当前手指的 id 与坐标，第二根手指坐标一并带上。
     */
    private void forwardTouch(MotionEvent event) {
        int masked = event.getActionMasked();
        int action;
        switch (masked) {
            case MotionEvent.ACTION_DOWN:
                action = 0;
                break;
            case MotionEvent.ACTION_POINTER_DOWN:
                action = 4;   // 第二根手指按下（多指手势开始）
                break;
            case MotionEvent.ACTION_UP:
                action = 1;
                break;
            case MotionEvent.ACTION_POINTER_UP:
                action = 5;   // 第二根手指抬起
                break;
            case MotionEvent.ACTION_MOVE:
                action = 2;
                break;
            case MotionEvent.ACTION_CANCEL:
                action = 3;
                break;
            default:
                return;
        }
        int index = (masked == MotionEvent.ACTION_POINTER_DOWN
                || masked == MotionEvent.ACTION_POINTER_UP)
                ? event.getActionIndex() : 0;
        int pointerId = event.getPointerId(index);
        float x = event.getX(index);
        float y = event.getY(index);
        float x2 = event.getPointerCount() > 1 ? event.getX(1) : x;
        float y2 = event.getPointerCount() > 1 ? event.getY(1) : y;
        nativeTouch(action, x, y, pointerId, event.getPointerCount(), x2, y2);
    }

    /**
     * 供 Python 调用：声明过的危险权限在这里按需弹窗申请。
     * 必须切到 UI 线程（runOnUiThread），因为 requestPermissions 只能主线程调用。
     */
    public void requestPermissionFromNative(final String permission, final int code) {
        runOnUiThread(() -> {
            try {
                requestPermissions(new String[]{permission}, code);
            } catch (Throwable t) {
                nativePermissionResult(code, false);
            }
        });
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        boolean granted = grantResults.length > 0;
        for (int result : grantResults) {
            if (result != android.content.pm.PackageManager.PERMISSION_GRANTED) {
                granted = false;
                break;
            }
        }
        nativePermissionResult(requestCode, granted);
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
    }

    /**
     * 鼠标 / 触控板：滚轮走 nativeWheel，悬停移动当成普通 move（方便桌面调试）。
     */
    @Override
    public boolean onGenericMotionEvent(MotionEvent event) {
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_SCROLL) {
            float dy = event.getAxisValue(MotionEvent.AXIS_VSCROLL);
            float dx = event.getAxisValue(MotionEvent.AXIS_HSCROLL);
            nativeWheel(dx, dy);
            return true;
        }
        if (action == MotionEvent.ACTION_HOVER_MOVE) {
            nativeTouch(2, event.getX(), event.getY(), 0, 1, event.getX(), event.getY());
            return true;
        }
        return super.onGenericMotionEvent(event);
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        // 转发给 Python；返回 true 表示 Python 运行时接管（页面栈/back 处理器决定后续，
        // 未处理时由 Python 调 Activity.finish()）。没有 Python 时交回系统默认处理。
        boolean handled = nativeKey(keyCode, 0);
        if (handled) {
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    @Override
    public boolean onKeyUp(int keyCode, KeyEvent event) {
        boolean handled = nativeKey(keyCode, 1);
        if (handled) {
            return true;
        }
        return super.onKeyUp(keyCode, event);
    }

    /**
     * 提取壁纸主色并写入 Python 进程环境 VAPOR_SYSTEM_SEED（ARGB 十六进制）。
     * 必须在 nativeInit（CPython 初始化）之前调用，os.environ 才能读到。
     * 优先 API 31+ 的 WallpaperManager.getColor；否则对壁纸位图做均值量化。
     * 任意 ROM 上取色失败都回退 M3 基线紫，绝不阻断启动。
     */
    private void applyWallpaperSeed() {
        int seed;
        try {
            seed = extractWallpaperSeed();
        } catch (Throwable t) {
            seed = 0xFF6750A4;
        }
        try {
            android.system.Os.setenv("VAPOR_SYSTEM_SEED",
                    String.format("0x%08X", seed), true);
        } catch (Throwable t) {
            android.util.Log.w("vapor", "写入 VAPOR_SYSTEM_SEED 失败", t);
        }
    }

    private int extractWallpaperSeed() {
        WallpaperManager wm = WallpaperManager.getInstance(this);
        if (wm == null) {
            return 0xFF6750A4;
        }
        if (android.os.Build.VERSION.SDK_INT >= 31) {
            try {
                // getColor 是 @SystemApi（公开 SDK 不导出），反射调用并保留兜底。
                int c = (int) (Integer) WallpaperManager.class
                        .getMethod("getColor", int.class)
                        .invoke(wm, WallpaperManager.FLAG_SYSTEM);
                if (c != 0) {
                    return c | 0xFF000000;
                }
            } catch (Throwable ignored) {
                // 部分 ROM 不支持，继续走位图量化
            }
        }
        try {
            Drawable d = wm.getDrawable();
            if (d instanceof BitmapDrawable) {
                Bitmap bmp = ((BitmapDrawable) d).getBitmap();
                if (bmp != null) {
                    return averageColor(bmp);
                }
            }
        } catch (Throwable t) {
            android.util.Log.w("vapor", "读取壁纸位图失败", t);
        }
        return 0xFF6750A4;
    }

    /** 缩到 32x32 求 RGB 均值作为壁纸主色（无需 AndroidX Palette）。 */
    private int averageColor(Bitmap bmp) {
        int w = Math.max(1, Math.min(32, bmp.getWidth()));
        int h = Math.max(1, Math.min(32, bmp.getHeight()));
        Bitmap small = Bitmap.createScaledBitmap(bmp, w, h, true);
        long r = 0, g = 0, b = 0;
        int n = 0;
        for (int y = 0; y < h; y++) {
            for (int x = 0; x < w; x++) {
                int p = small.getPixel(x, y);
                r += (p >> 16) & 0xFF;
                g += (p >> 8) & 0xFF;
                b += p & 0xFF;
                n++;
            }
        }
        if (small != bmp) {
            small.recycle();
        }
        if (n == 0) {
            return 0xFF6750A4;
        }
        return 0xFF000000
                | ((int) (r / n) << 16)
                | ((int) (g / n) << 8)
                | (int) (b / n);
    }

    /** 从 Drawable 取原尺寸并按 maxSide 等比缩放（避免巨图 OOM）。 */
    private static Bitmap decodeDrawable(Drawable d, int maxSide) {
        int w = d.getIntrinsicWidth() > 0 ? d.getIntrinsicWidth() : maxSide;
        int h = d.getIntrinsicHeight() > 0 ? d.getIntrinsicHeight() : maxSide;
        float s = Math.min(1f, (float) maxSide / Math.max(w, h));
        Bitmap bmp = Bitmap.createBitmap(Math.max(1, (int) (w * s)),
                Math.max(1, (int) (h * s)), Bitmap.Config.ARGB_8888);
        Canvas c = new Canvas(bmp);
        d.setBounds(0, 0, bmp.getWidth(), bmp.getHeight());
        d.draw(c);
        return bmp;
    }

    /** ARGB_8888 Bitmap → RGBA8888 字节序（R,G,B,A）。 */
    private static byte[] bitmapToRgba(Bitmap bmp) {
        int w = bmp.getWidth(), h = bmp.getHeight();
        int[] px = new int[w * h];
        bmp.getPixels(px, 0, w, 0, 0, w, h);
        byte[] out = new byte[w * h * 4];
        for (int i = 0; i < px.length; i++) {
            int c = px[i];
            out[i * 4] = (byte) ((c >> 16) & 0xFF);
            out[i * 4 + 1] = (byte) ((c >> 8) & 0xFF);
            out[i * 4 + 2] = (byte) (c & 0xFF);
            out[i * 4 + 3] = (byte) ((c >>> 24) & 0xFF);
        }
        return out;
    }

    /** 当前设备的主 ABI（决定复制哪一份 PyO3 原生扩展）。 */
    private String abiTag() {        String[] abis = android.os.Build.SUPPORTED_ABIS;
        if (abis != null) {
            for (String abi : abis) {
                if (abi != null && abi.startsWith("arm64")) {
                    return "arm64-v8a";
                }
            }
        }
        return "armeabi-v7a";
    }

    /** assets 是否已按当前 APK 版本解压过（用 APK 修改时间作为版本戳）。 */
    private boolean assetsUpToDate(File stamp, long apkTime) {
        if (!stamp.isFile()) return false;
        try (InputStream in = new java.io.FileInputStream(stamp)) {
            byte[] buf = new byte[64];
            int n = in.read(buf);
            if (n <= 0) return false;
            String got = new String(buf, 0, n, "UTF-8").trim();
            return got.equals(Long.toString(apkTime));
        } catch (IOException e) {
            return false;
        }
    }

    private void writeStamp(File stamp, long apkTime) {
        try (OutputStream out = new FileOutputStream(stamp)) {
            out.write(Long.toString(apkTime).getBytes("UTF-8"));
        } catch (IOException e) {
            android.util.Log.w("vapor", "写入 assets 版本戳失败", e);
        }
    }

    /** 递归复制 assets 子目录到目标路径。 */
    private void copyAssets(String assetPath, File dest) throws IOException {
        String[] items = getAssets().list(assetPath);
        if (items == null || items.length == 0) {
            // 普通文件
            try (InputStream in = getAssets().open(assetPath);
                 OutputStream out = new FileOutputStream(dest)) {
                byte[] buf = new byte[8192];
                int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            }
            return;
        }
        if (!dest.exists()) dest.mkdirs();
        for (String item : items) {
            String child = assetPath.equals("") ? item : assetPath + "/" + item;
            copyAssets(child, new File(dest, item));
        }
    }

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        final Surface surface = holder.getSurface();
        final int w = holder.getSurfaceFrame().width();
        final int h = holder.getSurfaceFrame().height();
        final File files = getFilesDir();
        final float density = getResources().getDisplayMetrics().density;
        final String appDir = new File(files, "app").getAbsolutePath();
        final String privateDir = files.getAbsolutePath();

        // 只要原生 GL 已初始化就走 resume 快路径：覆盖「切回前台」与「BACK 后同进程重建
        // Activity」两种情形。不能用实例字段 initialized —— 重建时新实例为 false 会误走
        // nativeInit；但 Python 全进程只初始化一次、旧 app.run() 循环仍在跑，重复 init
        // 不会重跑 main.py，导致新 Surface 永远没有帧（心跳超时）。
        if (nativeIsReady()) {
            // 不重起 initThread、不重跑 main.py，只快速恢复 GL —— 重建 window surface
            // 并复用已有 context/着色器/纹理，把仍在运行的帧循环重新绑定到新 Surface。
            nativeResize(w, h);
            running = true;
            new Thread(() -> {
                // resume 内部重建 surface 并立即上屏一帧；上屏由 Rust presenter
                // 接管，nativeRender 在 Android 上是空实现，无需再起空转 RenderThread。
                nativeResume(surface);
            }, "vapor-resume").start();
            return;
        }
        if (initThread != null) {
            // 首次初始化尚未完成（GL 未就绪）：忽略这次快速切回，避免并发起第二个 init。
            return;
        }

        // 首次启动：不能占用 UI 线程：nativeInit 会执行 main.py，而应用入口通常在
        // app.run() 里持续 tick（阻塞循环）。同步调用会让 UI 线程永远不返回，
        // Surface 首帧无法提交，表现为一直停在 Splash / 黑屏。
        running = true;
        initThread = new Thread(() -> {
            // nativeInit 会阻塞到 main.py 结束（app.run() 无限循环时永不返回），
            // 无法等它返回再置位；GL 在 nativeInit 开头即建立，这里先乐观置位，
            // 之后切回前台走 resume 快速路径。
            initialized = true;
            nativeInit(surface, w, h, density, appDir, privateDir);
            // main.py 正常返回（有限帧脚本）时，由 Java 渲染线程继续上屏；
            // 若 main.py 自己 app.run()，则它已接管帧循环，这里不会执行。
            if (running && renderThread == null) {
                renderThread = new RenderThread();
                renderThread.start();
            }
        }, "vapor-init");
        // 启动线程运行 main.py 与首帧渲染，略提优先级降低冷启动掉帧。
        initThread.setPriority(Thread.MAX_PRIORITY - 1);
        initThread.start();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int w, int h) {
        nativeResize(w, h);
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        running = false;
        if (renderThread != null) {
            try {
                renderThread.join();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            renderThread = null;
        }
        if (initialized) {
            // 只暂停上屏（join 渲染线程后让出 surface），保留 GL/Python 资源，
            // 切回前台走 nativeResume 快速恢复；真正的销毁统一放到 onDestroy。
            nativePause();
        }
    }

    @Override
    protected void onDestroy() {
        running = false;
        // 音乐兜底：Activity 真正销毁时才停止播放（切页 / 切后台不碰）。
        stopAudio();
        if (activity == this) activity = null;
        // 只在 Python 主线程已退出时做完整销毁；app.run() 仍在跑时强制 shutdown
        // 会与 Python 侧竞争，交给进程退出回收，避免退出崩溃。
        if (initThread == null || !initThread.isAlive()) {
            nativeShutdown();
        }
        super.onDestroy();
    }

    /** 渲染线程：约 60fps 驱动 Rust 把帧缓冲上屏。 */
    private class RenderThread extends Thread {
        @Override
        public void run() {
            while (running) {
                nativeRender();
                try {
                    Thread.sleep(16);
                } catch (InterruptedException e) {
                    break;
                }
            }
        }
    }
}
