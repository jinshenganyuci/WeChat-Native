package cc.nanci.hermes.m1.adapter;

/** Declaration checks only. A match never grants permission to execute a native action. */
public final class Profile3240 {
    private Profile3240() {}

    /** Bit order follows docs/baseline/wechat-8081-dexsql-evidence.json within each group. */
    public static String inspect(ClassLoader loader) {
        char emojiImport = check(loader, "db2.h", "J", "java.lang.String",
                "android.content.Context", "com.tencent.mm.opensdk.modelmsg.WXMediaMessage",
                "java.lang.String");
        char emojiPayload = check(loader, "com.tencent.mm.plugin.emoji.model.EmojiLogic", "s",
                "void", "android.content.Context", "[B", "java.lang.String", "[B", "java.lang.String");
        // N1 may rename a file. Only its declaration is inspected, even on a match.
        char attachment = check(loader, "com.tencent.mm.pluginsdk.model.app.e", "N1",
                "com.tencent.mm.pluginsdk.model.app.d", "long", "java.lang.String");
        char source = check(loader, "tm.d8", "parseBuff", "void");
        char recipient = check(loader, "com.tencent.mm.storage.i9", "u2", "boolean", "java.lang.String");
        return "sig3240 gif=" + emojiImport + emojiPayload + " file=" + attachment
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
            case "long": return long.class;
            case "boolean": return boolean.class;
            default: return Class.forName(name, false, loader);
        }
    }
}
