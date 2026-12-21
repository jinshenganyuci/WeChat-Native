package cc.nanci.hermes.m1.adapter;

/** Declaration checks only. A match never grants permission to execute a native action. */
public final class Profile3240 {
    private Profile3240() {}

    /** GIF bits are the gallery path/cache and send entry points, respectively. */
    public static String inspect(ClassLoader loader) {
        char gallery = check(loader, "db2.h", "I", "java.lang.String",
                "android.content.Context", "java.lang.String");
        char submit = check(loader, "db2.h", "a0", "void", "java.lang.String",
                "com.tencent.mm.storage.emotion.EmojiInfo", "com.tencent.mm.storage.i9", "af5.d", "int");
        // N1 may rename a file. Only its declaration is inspected, even on a match.
        char attachment = check(loader, "com.tencent.mm.pluginsdk.model.app.e", "N1",
                "com.tencent.mm.pluginsdk.model.app.d", "long", "java.lang.String");
        char source = check(loader, "tm.d8", "parseBuff", "void");
        char recipient = check(loader, "com.tencent.mm.storage.i9", "u2", "boolean", "java.lang.String");
        return "sig3240 gif=" + gallery + submit + " file=" + attachment
                + " at=" + source + recipient;
    }

    static char check(ClassLoader loader, String owner, String name, String result, String... params) {
        if (loader == null) return '0';
        try {
            Class<?> type = Class.forName(owner, false, loader);
            Class<?>[] args = new Class<?>[params.length];
            for (int i = 0; i < args.length; i++) args[i] = resolve(loader, params[i]);
            return type.getDeclaredMethod(name, args).getReturnType() == resolve(loader, result)
                    ? '1' : '0';
        } catch (ReflectiveOperationException | LinkageError | RuntimeException unavailable) {
            return '0';
        }
    }

    private static Class<?> resolve(ClassLoader loader, String name) throws ClassNotFoundException {
        switch (name) {
            case "void": return void.class;
            case "int": return int.class;
            case "long": return long.class;
            case "boolean": return boolean.class;
            default: return Class.forName(name, false, loader);
        }
    }
}
