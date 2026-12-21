package cc.nanci.hermes.m1.adapter;

import java.lang.reflect.Field;
import java.lang.reflect.Member;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;

/** Correlate the synchronous insert or the exact asynchronous task created by this gallery send. */
final class GalleryInsert implements AutoCloseable {
    private final Thread worker = Thread.currentThread();
    private final ClassLoader loader;
    private final Class<?> row;
    private final String target, key;
    private final Object item;
    private final ArrayList<XC_MethodHook.Unhook> registrations = new ArrayList<>(3);
    private final CountDownLatch inserted = new CountDownLatch(1);
    private volatile Object task;
    private volatile Thread inserting;
    private volatile long id;

    GalleryInsert(ClassLoader loader, Class<?> row, String target, Object item, String key) {
        this.loader = loader;
        this.row = row;
        this.target = target;
        this.item = item;
        this.key = key;
    }

    void watch() throws ReflectiveOperationException {
        Class<?> params = loader.loadClass("com.tencent.mm.feature.emoji.zb");
        Class<?> async = loader.loadClass("n70.z0");
        Field peer = params.getField("a"), source = params.getField("b");
        Method insert = loader.loadClass("com.tencent.mm.storage.j9").getDeclaredMethod("Dc", row);
        Method type = row.getMethod("getType"), direction = row.getMethod("C0"), talker = row.getMethod("N0");
        if (insert.getReturnType() != long.class) throw new NoSuchMethodException("gallery_insert_changed");
        observe(async.getDeclaredConstructor(params, loader.loadClass("kv3.q0")), new XC_MethodHook() {
            @Override protected void afterHookedMethod(MethodHookParam call) throws IllegalAccessException {
                if (Thread.currentThread() == worker && !call.hasThrowable() && task == null
                        && source.get(call.args[0]) == item && target.equals(peer.get(call.args[0])))
                    task = call.thisObject;
            }
        });
        observe(async.getDeclaredMethod("Z", loader.loadClass("tg6.l")), new XC_MethodHook() {
            @Override protected void beforeHookedMethod(MethodHookParam call) {
                if (call.thisObject == task) inserting = Thread.currentThread();
            }
            @Override protected void afterHookedMethod(MethodHookParam call) {
                if (call.thisObject == task) inserting = null;
            }
        });
        observe(insert, new XC_MethodHook() {
            @Override protected void afterHookedMethod(MethodHookParam call) {
                Thread current = Thread.currentThread();
                if ((current != worker && current != inserting) || call.hasThrowable()) return;
                try {
                    if (!(call.getResult() instanceof Long local) || local <= 0) return;
                    Object record = call.args[0];
                    if ((int) type.invoke(record) != GalleryGif.TYPE || (int) direction.invoke(record) != 1
                            || !target.equals(talker.invoke(record))
                            || !key.equalsIgnoreCase(GalleryGif.resourceKey(loader, record))) return;
                    id = id == 0 || id == local ? local : -1;
                    inserted.countDown();
                } catch (ReflectiveOperationException | RuntimeException | LinkageError ignored) {
                    // Never modify WeChat's result. Missing evidence cannot authorize another send.
                }
            }
        });
    }

    private void observe(Member member, XC_MethodHook observer) {
        XC_MethodHook.Unhook registration = XposedBridge.hookMethod(member, observer);
        if (registration == null) throw new IllegalStateException("gallery_observer_unavailable");
        registrations.add(registration);
    }

    long awaitId() {
        try {
            if (id == 0) inserted.await(8, TimeUnit.SECONDS);
        } catch (InterruptedException stopped) {
            Thread.currentThread().interrupt();
        }
        return id;
    }

    @Override public void close() {
        for (int i = registrations.size() - 1; i >= 0; i--) registrations.get(i).unhook();
    }
}
