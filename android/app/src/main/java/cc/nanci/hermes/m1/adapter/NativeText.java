package cc.nanci.hermes.m1.adapter;

import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.util.HashMap;
import java.util.concurrent.Callable;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;

/** WeChat 8.0.81/3240. One local row and at most one queue submission per permit. */
final class NativeText {
    private static final long MAIN_WAIT_MS = 3000;

    private NativeText() {}

    static boolean mentionAvailable(ClassLoader loader) {
        try {
            Class<?> builder = Class.forName("i81.s1", false, loader);
            field(builder, "h", Object.class, false);
            field(builder, "f", int.class, false);
            field(builder, "i", int.class, false);
            Class<?> row = Class.forName("tm.d8", false, loader);
            field(row, "G", String.class, false);
            Class.forName("i81.s0", false, loader).getDeclaredConstructor(
                    String.class, String.class, int.class, int.class, Object.class, String.class);
            return true;
        } catch (ReflectiveOperationException | RuntimeException | LinkageError unavailable) {
            return false;
        }
    }

    static void send(NativeJob job) throws Exception {
        if (Looper.myLooper() == Looper.getMainLooper()) throw new IllegalStateException("worker_required");
        boolean mention = NativeMention.KIND.equals(job.kind);
        if ((!"text".equals(job.kind) && !mention) || job.text == null || job.text.trim().isEmpty()
                || job.text.codePointCount(0, job.text.length()) > 8000) {
            throw new IllegalArgumentException("invalid_text");
        }
        job.check();
        ClassLoader loader = job.loader;
        Class<?> factory = Class.forName("i81.t1", false, loader);
        Class<?> builder = Class.forName("i81.s1", false, loader);
        Class<?> request = Class.forName("i81.o1", false, loader);
        Class<?> queue = Class.forName("com.tencent.mm.modelbase.b3", false, loader);
        Class<?> types = Class.forName("o61.e2", false, loader);
        Method build = method(builder, "a", request, false);
        Method execute = method(request, "a", boolean.class, false);
        Field localId = field(request, "b", long.class, false);
        Field scene = field(request, "a", Class.forName("com.tencent.mm.modelbase.o1", false, loader), false);

        // The ordinary eu.u5 callback branch uses the registered i81 factory.
        // Its builder needs both the extension registry and the service manager.
        Object[] extensions = (Object[]) field(Class.forName("ct.g", false, loader), "a",
                Class.forName("[Lct.h;", false, loader), true).get(null);
        boolean[] services = (boolean[]) field(Class.forName("dn5.n0", false, loader),
                "f", boolean[].class, true).get(null);
        if (extensions == null || extensions.length == 0 || extensions[0] == null
                || services == null || services.length == 0 || !services[0]
                || field(factory, "a", Class.forName("i81.p1", false, loader), true).get(null) == null
                || !Boolean.TRUE.equals(method(queue, "c", boolean.class, true).invoke(null))) {
            throw new IllegalStateException("text_not_ready");
        }
        int type = (int) method(types, "D", int.class, true, String.class).invoke(null, job.target);
        if (type != 1) throw new IllegalStateException("unexpected_text_type");

        // These setters only assemble a private argument object. Verify their
        // meaning before build(), which can already insert a WeChat message.
        Object args = method(factory, "a", builder, true, String.class).invoke(null, job.target);
        method(builder, "g", builder, false, String.class).invoke(args, job.target);
        method(builder, "e", builder, false, String.class).invoke(args, job.text);
        method(builder, "h", builder, false, int.class).invoke(args, type);
        Field flags = field(builder, "f", int.class, false);
        Field mode = field(builder, "i", int.class, false);
        if (mention) {
            // The 3240 chat component uses mode 5 and flag 1 when passing its
            // single atuserlist entry to this same native text factory.
            Field metadata = field(builder, "h", Object.class, false);
            HashMap<String, String> at = NativeMention.metadata(job.memberId);
            metadata.set(args, at);
            flags.setInt(args, NativeMention.FLAG);
            mode.setInt(args, NativeMention.BUILDER_MODE);
            if (metadata.get(args) != at || flags.getInt(args) != NativeMention.FLAG
                    || mode.getInt(args) != NativeMention.BUILDER_MODE || !job.currentMentionMember()) {
                throw new IllegalStateException("mention_arguments_changed");
            }
        } else {
            flags.setInt(args, 0);
            mode.setInt(args, 4);
        }
        if (!job.target.equals(field(builder, "b", String.class, false).get(args))
                || !job.text.equals(field(builder, "d", String.class, false).get(args))
                || field(builder, "e", int.class, false).getInt(args) != type) {
            throw new IllegalStateException("text_arguments_changed");
        }

        Object action = onMain(job, () -> {
            job.beginSubmission();
            return build.invoke(args);
        });
        long id = action == null ? 0 : localId.getLong(action);
        if (id <= 0) throw new IllegalStateException("text_id_missing");
        job.record(id); // IPC belongs on the worker. Never recreate the row on a lost response.
        Object nativeScene = scene.get(action);
        if (mention && (!Class.forName("i81.s0", false, loader).isInstance(nativeScene)
                || !NativeReceipt.preparedMentionMatches(job, id) || !job.currentMentionMember())) {
            throw new IllegalStateException("mention_submission_unverified");
        }
        if (nativeScene == null || !Boolean.TRUE.equals(onMain(job, () -> execute.invoke(action)))) {
            throw new IllegalStateException("text_queue_unconfirmed");
        }
        // Queue acceptance alone leaves final delivery to the receipt lookup.
    }

    private static Method method(Class<?> owner, String name, Class<?> result,
                                 boolean isStatic, Class<?>... params) throws NoSuchMethodException {
        Method method = owner.getDeclaredMethod(name, params);
        if (method.getReturnType() != result || Modifier.isStatic(method.getModifiers()) != isStatic) {
            throw new NoSuchMethodException("text_method_mismatch");
        }
        method.setAccessible(true);
        return method;
    }

    private static Field field(Class<?> owner, String name, Class<?> type, boolean isStatic)
            throws NoSuchFieldException {
        Field field = owner.getDeclaredField(name);
        if (field.getType() != type || Modifier.isStatic(field.getModifiers()) != isStatic) {
            throw new NoSuchFieldException("text_field_mismatch");
        }
        field.setAccessible(true);
        return field;
    }

    static <T> T onMain(NativeJob job, Callable<T> operation) throws Exception {
        if (Thread.currentThread().isInterrupted()) throw new InterruptedException();
        Handler handler = new Handler(Looper.getMainLooper());
        long expires = SystemClock.elapsedRealtime() + MAIN_WAIT_MS;
        AtomicBoolean pending = new AtomicBoolean(true);
        FutureTask<T> task = new FutureTask<>(() -> {
            job.check();
            if (SystemClock.elapsedRealtime() >= expires || !pending.compareAndSet(true, false)) {
                throw new TimeoutException("text_main_expired");
            }
            return operation.call();
        });
        if (!handler.post(task)) throw new IllegalStateException("text_main_unavailable");
        try {
            return task.get(MAIN_WAIT_MS, TimeUnit.MILLISECONDS);
        } catch (TimeoutException | InterruptedException stop) {
            if (pending.compareAndSet(true, false)) {
                task.cancel(false);
                handler.removeCallbacks(task);
                throw stop;
            }
            // The call already crossed the admission gate. Never interrupt the
            // host thread or report a timeout while a queued call can still start.
            try {
                return task.get();
            } finally {
                if (stop instanceof InterruptedException) Thread.currentThread().interrupt();
            }
        }
    }
}
