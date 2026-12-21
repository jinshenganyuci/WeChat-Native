package cc.nanci.hermes.m1.adapter;

import java.lang.reflect.Method;
import java.util.regex.Pattern;

/** Read only the active kernel's canonical username on the pinned 3240 build. */
public final class NativeAccount {
    private static final Pattern USERNAME = Pattern.compile("[A-Za-z0-9_.-]{1,128}");
    private static final Pattern NUMBER = Pattern.compile("[0-9]+");

    private NativeAccount() {}

    public static String current(ClassLoader loader) throws Exception {
        if (loader == null) return "";
        try {
            Class<?> kernel = Class.forName("jr0.i1", false, loader);
            Method initialized = kernel.getDeclaredMethod("i");
            Method loggedIn = kernel.getDeclaredMethod("a");
            if (!Boolean.TRUE.equals(initialized.invoke(null))
                    || !Boolean.TRUE.equals(loggedIn.invoke(null))) return "";

            // o61.z1.u() reads slot 2. Reading via the same storage lets us
            // verify that the configuration object stayed bound throughout.
            Method storage = kernel.getDeclaredMethod("x");
            Method config = Class.forName("jr0.a0", false, loader).getDeclaredMethod("c");
            Method get = Class.forName("com.tencent.mm.storage.o3", false, loader)
                    .getDeclaredMethod("n", int.class, Object.class);
            Object store = storage.invoke(null);
            if (store == null) return "";
            Object account = config.invoke(store);
            if (account == null) return "";
            Object value = get.invoke(account, 2, null);
            if (!(value instanceof String name) || !USERNAME.matcher(name).matches()
                    || NUMBER.matcher(name).matches() || name.startsWith("acct_")) return "";
            if (!name.equals(get.invoke(account, 2, null))
                    || store != storage.invoke(null) || account != config.invoke(store)
                    || !Boolean.TRUE.equals(loggedIn.invoke(null))) return "";
            return name;
        } catch (ReflectiveOperationException | RuntimeException | LinkageError unavailable) {
            // Never substitute an alias, nickname, or a cached previous login.
            return "";
        }
    }
}
