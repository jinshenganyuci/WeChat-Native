package cc.nanci.hermes.m1.adapter;

import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import java.lang.reflect.Constructor;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BooleanSupplier;
import org.json.JSONObject;

/** Optional input signal on 3240, scoped to a fresh incoming private message. */
public final class NativeTyping {
    private static final long NATIVE_WINDOW_MS = 10000;
    private static final long DISPLAY_WINDOW_MS = 15000;
    private static final long REQUEST_WINDOW_MS = 2000;
    private static final long FUTURE_SKEW_MS = 1000;
    private static final int MAX_TRACKED = 64;
    private static final String LAST_ROW = "SELECT msgId,msgSvrId,isSend,type,createTime FROM message "
            + "WHERE talker COLLATE BINARY=? ORDER BY msgId DESC LIMIT 1";
    private static final String SOURCE_ROW = "SELECT msgId,msgSvrId,isSend,type,createTime FROM message "
            + "WHERE talker COLLATE BINARY=? AND msgId=? AND msgSvrId=? LIMIT 2";
    private final Signals signals = new Signals();

    public static boolean available(ClassLoader loader) {
        try {
            return new Profile(loader).window() > 0;
        } catch (Exception | LinkageError unavailable) {
            return false;
        }
    }

    public void disconnect() {
        // A reconnected daemon must not replay a start or send a stop for a disconnected turn.
        signals.disconnect();
    }

    public boolean submit(Context context, String self, JSONObject task, BooleanSupplier paired) throws Exception {
        if (Looper.myLooper() == Looper.getMainLooper() || !paired.getAsBoolean()) return false;
        Source source = Source.read(task, self);
        if (source == null || !withinDeadline(source.deadline, System.currentTimeMillis())) return false;
        PowerManager power = context.getSystemService(PowerManager.class);
        if (power == null || power.isInteractive()) return false;
        ClassLoader loader = context.getClassLoader();
        Profile profile = new Profile(loader);
        long window = profile.window();
        if (window <= 0 || !NativeDirectory.friend(loader, self, source.target)) return false;
        CurrentStore.Login login = new CurrentStore.Login(loader, self);
        if (!login.valid()) return false;
        String[] ids = source.active ? new String[]{source.target}
                : new String[]{source.target, Long.toString(source.local), Long.toString(source.server)};
        long created = CurrentStore.read(loader, self, source.active ? LAST_ROW : SOURCE_ROW, ids, rows -> {
            if (!rows.next()) return 0L;
            long time = admittedRow(source, rows.number(0), rows.number(1), rows.number(2),
                    rows.number(3), rows.number(4));
            return rows.next() ? 0L : time;
        });
        long wall = System.currentTimeMillis();
        long monotonic = SystemClock.elapsedRealtime();
        if (created == 0 || !withinDeadline(source.deadline, wall)
                || !fresh(created, wall, source.active ? window : window + DISPLAY_WINDOW_MS)) return false;
        long until = monotonic + source.deadline - wall;
        long generation = signals.generation();

        Handler handler = new Handler(Looper.getMainLooper());
        AtomicBoolean pending = new AtomicBoolean(true);
        FutureTask<Boolean> work = new FutureTask<>(() -> {
            if (SystemClock.elapsedRealtime() >= until || power.isInteractive() || !paired.getAsBoolean()
                    || !login.valid()) return false;
            long maxAge = profile.window();
            if (maxAge <= 0) return false;
            Job call = profile.job(source);
            long now = System.currentTimeMillis();
            long tick = SystemClock.elapsedRealtime();
            if (tick >= until || !withinDeadline(source.deadline, now) || power.isInteractive()
                    || !paired.getAsBoolean() || !login.valid()
                    || !fresh(created, now, source.active ? maxAge : maxAge + DISPLAY_WINDOW_MS)
                    || !pending.compareAndSet(true, false) || !signals.claim(source, tick, generation)) return false;
            // The native queue owns transport and its own validation. Acceptance is not peer delivery.
            return call.enqueue();
        });
        if (!handler.post(work)) return false;
        try {
            return work.get(Math.max(1, until - SystemClock.elapsedRealtime()), TimeUnit.MILLISECONDS);
        } catch (TimeoutException | InterruptedException done) {
            // A callback that already passed the final monotonic gate may have posted once.
            // The source was consumed before that call. Never retry this ephemeral result.
            if (pending.compareAndSet(true, false)) {
                work.cancel(false);
                handler.removeCallbacks(work);
            }
            if (done instanceof InterruptedException stopped) throw stopped;
            return false;
        }
    }

    static boolean fresh(long created, long now, long window) {
        return created > 0 && now > 0 && created >= now - window && created <= now + FUTURE_SKEW_MS;
    }

    static boolean withinDeadline(long deadline, long now) {
        return now > 0 && deadline > now && deadline <= now + REQUEST_WINDOW_MS;
    }

    static long admittedRow(Source source, long local, long server, long direction, long type, long created) {
        if (source.local != local || source.server != server || direction != 0) return 0;
        NativeInbox.Header header = new NativeInbox.Header(local, server, source.target, type, null);
        return header.kind() != null || type == 47 || type == 49 ? created : 0;
    }

    static record Source(String target, long local, long server, long deadline, boolean active) {
        private static long positive(Object value) {
            if (value instanceof Long n && n > 0) return n;
            if (value instanceof Integer n && n > 0) return n;
            return 0;
        }

        static Source read(JSONObject task, String self) {
            Object targetValue = task.opt("target"), serverValue = task.opt("message_id"), active = task.opt("active");
            if (!(targetValue instanceof String target) || !(serverValue instanceof String server)
                    || !(active instanceof Boolean wanted) || !server.matches("[1-9][0-9]{0,18}")) return null;
            return create(self, target, positive(task.opt("local_id")), server,
                    positive(task.opt("expires")), wanted);
        }

        static Source create(String self, String target, long local, String server, long deadline, boolean active) {
            if (!NativeDirectory.personal(target, self) || target.startsWith("wxid_wi_") || local <= 0
                    || deadline <= 0 || server == null || !server.matches("[1-9][0-9]{0,18}")) return null;
            try {
                return new Source(target, local, Long.parseLong(server), deadline, active);
            } catch (NumberFormatException invalid) {
                return null;
            }
        }

        boolean same(Source other) {
            return local == other.local && server == other.server && target.equals(other.target);
        }
    }

    static final class Signals {
        private final Map<Long, Long> seen = new HashMap<>();
        private final Map<String, Signal> active = new HashMap<>();
        private long generation;
        private record Signal(Source source, long until) {}

        synchronized long generation() { return generation; }

        synchronized boolean claim(Source request, long now, long observedGeneration) {
            if (generation != observedGeneration) return false;
            seen.values().removeIf(deadline -> deadline <= now);
            active.values().removeIf(entry -> entry.until <= now);
            Signal previous = active.get(request.target);
            if (request.active) {
                if (seen.containsKey(request.local) || previous != null || seen.size() >= MAX_TRACKED) return false;
                seen.put(request.local, now + 2 * DISPLAY_WINDOW_MS);
                active.put(request.target, new Signal(request, now + DISPLAY_WINDOW_MS));
            } else {
                if (previous == null || !previous.source.same(request)) return false;
                active.remove(request.target);
            }
            return true;
        }

        synchronized void disconnect() {
            generation++;
            active.clear();
        }
    }

    private record Job(Method submit, Object queue, Object scene) {
        boolean enqueue() throws Exception { return Boolean.TRUE.equals(submit.invoke(queue, scene)); }
    }

    /** Use only the typed native scene and the protocol WeChat has already selected. */
    private static final class Profile {
        private final Class<?> settingsService, settingsProvider;
        private final Method getService, getConfig, configValue, getExperiments, experiment, getPrefs, readPref;
        private final Method getQueue, enqueue;
        private final Constructor<?> flag, message;

        Profile(ClassLoader loader) throws Exception {
            Class<?> kernel = loader.loadClass("jr0.i1");
            settingsService = loader.loadClass("lf5.e");
            settingsProvider = loader.loadClass("com.tencent.mm.plugin.zero.a");
            Class<?> config = loader.loadClass("zp.j");
            Class<?> experiments = loader.loadClass("pf2.e");
            Class<?> nativeFlag = loader.loadClass("com.tencent.mm.repairer.config.chatting.RepairerConfigTypingSend");
            Class<?> service = loader.loadClass("o61.i9");
            Class<?> preferences = loader.loadClass("com.tencent.mm.storage.k3");
            Class<?> queue = loader.loadClass("com.tencent.mm.modelbase.t1");
            Class<?> scene = loader.loadClass("com.tencent.mm.modelbase.o1");
            Class<?> typing = loader.loadClass("com.tencent.mm.modelsimple.l1");
            if (!scene.isAssignableFrom(typing)) throw new IllegalStateException();
            getService = method(kernel,"v",loader.loadClass("or0.a"),true,Class.class);
            getConfig = method(settingsProvider,"b",config,false);
            configValue = method(config,"c",int.class,false,String.class,int.class);
            getExperiments = method(experiments,"g",experiments,true);
            experiment = method(experiments,"c",int.class,false,loader.loadClass("aj5.e"));
            flag = nativeFlag.getConstructor();
            getPrefs = method(service,"g",preferences,true);
            readPref = method(preferences,"b",Object.class,false,int.class,Object.class);
            getQueue = method(service,"e",queue,true);
            enqueue = method(queue,"g",boolean.class,false,scene);
            message = typing.getConstructor(String.class,int.class);
        }

        long window() throws Exception {
            Object service = getService.invoke(null, settingsService);
            if (!settingsProvider.isInstance(service)) return 0;
            if (!Integer.valueOf(0).equals(configValue.invoke(getConfig.invoke(service),"DisableSendTyping",0)))
                return 0;
            if (!Integer.valueOf(1).equals(experiment.invoke(getExperiments.invoke(null),flag.newInstance())))
                return 0;
            Object value = readPref.invoke(getPrefs.invoke(null),35,10);
            if (!(value instanceof Integer seconds)) return 0;
            if (seconds == -2) return NATIVE_WINDOW_MS;
            return seconds > 0 ? Math.min(seconds * 1000L,NATIVE_WINDOW_MS) : 0;
        }

        Job job(Source source) throws Exception {
            return new Job(enqueue, getQueue.invoke(null), message.newInstance(source.target, source.active ? 1 : 2));
        }

        private static Method method(Class<?> owner,String name,Class<?> result,boolean isStatic,Class<?>... args)
                throws ReflectiveOperationException {
            Method found = owner.getDeclaredMethod(name,args);
            if (found.getReturnType() != result || Modifier.isStatic(found.getModifiers()) != isStatic)
                throw new NoSuchMethodException();
            return found;
        }
    }
}
