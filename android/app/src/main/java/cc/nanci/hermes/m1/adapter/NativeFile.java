package cc.nanci.hermes.m1.adapter;

import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;

import java.io.File;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;

import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** WeChat 3240 ordinary document. No download UI, attachment lookup or retry here. */
final class NativeFile {
    private NativeFile() {}

    static void send(NativeJob job) throws Exception {
        String path = MediaHandoff.source(job, "file");
        ClassLoader loader = job.loader;
        Class<?> params = loader.loadClass("vu.a1");
        Object request = params.getConstructor(String.class, String.class)
                .newInstance(job.target, path);
        params.getMethod("l", String.class).invoke(request, job.filename);
        if (!job.target.equals(params.getField("v").get(request))
                || !path.equals(params.getField("w").get(request))
                || !job.filename.equals(params.getField("x").get(request))
                || params.getField("C").getBoolean(request)) {
            throw new IllegalStateException("file_parameters_changed");
        }

        Class<?> task = loader.loadClass("vu.z0");
        Method snapshot = task.getDeclaredMethod("n");
        Class<?> talker = loader.loadClass("com.tencent.mm.plugin.msg.MsgIdTalker");
        Field original = MediaHandoff.field(task, "t", params);
        Field pair = MediaHandoff.field(loader.loadClass("kv3.o0"), "g", talker);
        Field target = MediaHandoff.field(talker, "e", String.class);
        Field id = MediaHandoff.field(talker, "d", long.class);
        Object controller = loader.loadClass("iy5.w").getField("a").get(null);
        Method submit = loader.loadClass("iy5.v").getDeclaredMethod("c", params);
        if (snapshot.getReturnType() != pair.getDeclaringClass()
                || submit.getReturnType() != void.class || !submit.getDeclaringClass().isInstance(controller)) {
            throw new IllegalStateException("file_binding_changed");
        }
        MediaHandoff.submit(job, snapshot, call -> {
            if (original.get(call.thisObject) != request || call.getResult() == null) return 0;
            Object identity = pair.get(call.getResult());
            return identity != null && job.target.equals(target.get(identity))
                    ? id.getLong(identity) : 0;
        }, submit, controller, request);
    }
}

/** The 3240 asynchronous media paths report the local ID back to the worker. */
final class MediaHandoff {
    private MediaHandoff() {}

    interface Observe {
        long localId(XC_MethodHook.MethodHookParam call) throws IllegalAccessException;
    }

    static Field field(Class<?> owner, String name, Class<?> type) throws NoSuchFieldException {
        Field field = owner.getDeclaredField(name);
        if (field.getType() != type) throw new NoSuchFieldException("media_binding_changed");
        return field;
    }

    static String source(NativeJob job, String kind) throws Exception {
        if (Looper.myLooper() == Looper.getMainLooper()) throw new IllegalStateException("worker_only");
        job.check();
        File cached = job.file;
        long size = cached == null ? 0 : cached.length();
        if (!kind.equals(job.selectedKind()) || cached == null || !cached.isFile()
                || size <= 0 || size > NativeJob.MAX_MEDIA_BYTES
                || !cached.getName().equals(job.filename) || job.filename.indexOf('\\') >= 0
                || !cached.getAbsoluteFile().equals(cached.getCanonicalFile())
                || !cached.getCanonicalPath().startsWith(job.context.getCacheDir().getCanonicalPath() + "/")) {
            throw new IllegalArgumentException("invalid_media_source");
        }
        return cached.getAbsolutePath();
    }

    static void submit(NativeJob job, Method event, Observe observer, Method send,
                       Object receiver, Object request) throws Exception {
        if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
        Handler main = new Handler(Looper.getMainLooper());
        CountDownLatch identified = new CountDownLatch(1);
        AtomicLong localId = new AtomicLong();
        AtomicBoolean pending = new AtomicBoolean(true);
        XC_MethodHook.Unhook unhook = XposedBridge.hookMethod(event, new XC_MethodHook() {
            @Override protected void afterHookedMethod(MethodHookParam call) {
                if (call.hasThrowable() || localId.get() != 0) return;
                try {
                    long id = observer.localId(call);
                    if (id > 0 && localId.compareAndSet(0, id)) identified.countDown();
                } catch (IllegalAccessException | RuntimeException | LinkageError ignored) {
                    // No evidence. Never change a native result or infer a second submission.
                }
            }
        });
        if (unhook == null) throw new IllegalStateException("media_observer_unavailable");
        long until = SystemClock.elapsedRealtime() + 4000;
        FutureTask<Void> dispatch = new FutureTask<>(() -> {
            job.check();
            if (SystemClock.elapsedRealtime() >= until || !pending.compareAndSet(true, false)) {
                throw new TimeoutException("media_dispatch_expired");
            }
            // Exactly one native call. The native pipeline schedules its own coroutine.
            job.beginSubmission();
            send.invoke(receiver, request);
            return null;
        });
        try {
            if (!main.post(dispatch)) throw new IllegalStateException("main_unavailable");
            try {
                dispatch.get(4, TimeUnit.SECONDS);
            } catch (ExecutionException | TimeoutException ambiguous) {
                if (pending.compareAndSet(true, false)) throw ambiguous;
                // The call may already have scheduled work. Keep watching this request only.
            }
            if (!identified.await(8, TimeUnit.SECONDS)) throw new TimeoutException("media_id_unknown");
        } finally {
            pending.set(false);
            main.removeCallbacks(dispatch);
            dispatch.cancel(false);
            unhook.unhook();
        }
        job.record(localId.get());
    }
}
