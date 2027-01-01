package cc.nanci.hermes.m1.adapter;

import android.app.Application;
import android.os.Looper;
import android.os.Process;

import cc.nanci.hermes.m1.ClonePolicy;
import java.io.IOException;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 3240 only. Borrow an open handle for one read on the clone worker.
 * Neither a path nor a statement can be supplied through the IPC protocol.
 */
final class CurrentStore {
    private static final Pattern MAIN = Pattern.compile(
            "/data/user/999/com\\.tencent\\.mm/MicroMsg/[A-Fa-f0-9]{32}/EnMicroMsg\\.db");
    private static final Pattern FILE = Pattern.compile("[A-Za-z0-9_-]{1,100}\\.db");
    private static final Pattern TABLE = Pattern.compile("(?i)\\bFROM\\s+(message|chatroom|rcontact|fmessage_msginfo)\\b");
    private static final Pattern OTHER = Pattern.compile(
            "(?i)\\b(UNION|JOIN|INTERSECT|EXCEPT|PRAGMA|ATTACH|DETACH|INSERT|UPDATE|DELETE|SELECT|WITH)\\b");
    private CurrentStore() {}

    interface Reader<T> {
        T collect(Rows rows) throws Exception;
    }

    static final class Rows implements AutoCloseable {
        private final Object cursor;
        Rows(Object cursor) throws IOException {
            if (cursor == null) throw new IOException("store_cursor");
            this.cursor = cursor;
        }
        boolean next() throws Exception {
            return (boolean) call(cursor, "moveToNext");
        }
        String text(int index) throws Exception {
            Object value = column("getString", index);
            return value == null ? "" : (String) value;
        }
        long number(int index) throws Exception {
            return ((Number) column("getLong", index)).longValue();
        }
        byte[] blob(int index) throws Exception {
            return (byte[]) column("getBlob", index);
        }
        private Object column(String name, int index) throws Exception {
            return cursor.getClass().getMethod(name, int.class).invoke(cursor, index);
        }
        @Override public void close() throws Exception {
            call(cursor, "close");
        }
    }

    static boolean owned(String main, String candidate) {
        if (main == null || candidate == null || !MAIN.matcher(main).matches()) return false;
        String directory = main.substring(0, main.lastIndexOf('/') + 1);
        return candidate.startsWith(directory)
                && FILE.matcher(candidate.substring(directory.length())).matches();
    }

    // Guard against accidental expansion of the module's fixed, parameterized SELECTs.
    static String table(String sql) throws IOException {
        if (sql == null || !sql.startsWith("SELECT ") || sql.contains(";") || sql.contains("--")
                || sql.contains("/*") || OTHER.matcher(sql.substring(7)).find()) {
            throw new IOException("store_statement");
        }
        Matcher matcher = TABLE.matcher(sql);
        if (!matcher.find()) throw new IOException("store_statement");
        String result = matcher.group(1);
        if (matcher.find()) throw new IOException("store_statement");
        return result;
    }

    private static Object call(Object target, String name) throws Exception {
        return target.getClass().getMethod(name).invoke(target);
    }

    private static Rows query(Object db, String statement, String[] args) throws Exception {
        Class<?> dbType = db.getClass();
        Method raw;
        try {
            raw = dbType.getMethod("rawQuery", String.class, Object[].class);
        } catch (NoSuchMethodException noObjectArgs) {
            try {
                raw = dbType.getMethod("rawQuery", String.class, String[].class);
            } catch (NoSuchMethodException noStringArgs) {
                Class<?> signal = dbType.getClassLoader().loadClass("com.tencent.wcdb.support.CancellationSignal");
                raw = dbType.getMethod("rawQuery", String.class, Object[].class, signal);
                return new Rows(raw.invoke(db, statement, args, null));
            }
        }
        return new Rows(raw.invoke(db, statement, (Object) args));
    }

    private static Object[] snapshot(ClassLoader loader) throws Exception {
        Class<?> db = loader.loadClass("com.tencent.wcdb.database.SQLiteDatabase");
        Field field = db.getDeclaredField("sActiveDatabases");
        field.setAccessible(true);
        Object active = field.get(null);
        if (!(active instanceof Map<?, ?> handles)) throw new IOException("store_registry");
        // Release WeChat's registry lock before invoking any handle methods.
        synchronized (handles) {
            return handles.keySet().toArray();
        }
    }

    static Object select(Object[] handles, String main, String table) throws IOException {
        Object chosen = null;
        for (Object handle : handles) {
            if (handle == null) continue;
            try {
                if (!owned(main, (String) call(handle, "getPath"))
                        || !Boolean.TRUE.equals(call(handle, "isOpen"))) continue;
                try (Rows probe = query(handle, "SELECT 1 FROM sqlite_master WHERE type='table' "
                        + "AND name COLLATE NOCASE=? LIMIT 1", new String[]{table})) {
                    if (!probe.next()) continue;
                }
            } catch (Exception | LinkageError unavailable) {
                continue;
            }
            if (chosen != null && chosen != handle) throw new IOException("store_ambiguous");
            chosen = handle;
        }
        if (chosen == null) throw new IOException("store_table");
        return chosen;
    }

    /** Reject both a changed username and a replaced kernel login with the same username. */
    static final class Login {
        final ClassLoader loader;
        final String user, main;
        final Method active;
        final Object storage, config;

        Login(ClassLoader loader, String user) throws Exception {
            this.loader = loader;
            this.user = user;
            active = loader.loadClass("jr0.i1").getDeclaredMethod("x");
            storage = active.invoke(null);
            config = call(storage, "c");
            main = (String) call(storage, "g");
        }

        boolean valid() throws Exception {
            return config != null && owned(main, main) && storage == active.invoke(null)
                    && config == call(storage, "c") && main.equals(call(storage, "g"))
                    && user.equals(NativeAccount.current(loader));
        }
    }

    static <T> T read(ClassLoader loader, String self, String sql, String[] args, Reader<T> reader)
            throws Exception {
        String name = table(sql);
        String stage = "store_identity";
        try {
            if (Process.myUid() != 99910355 || !ClonePolicy.PACKAGE.equals(Application.getProcessName())
                    || Looper.myLooper() == Looper.getMainLooper() || self == null || self.isEmpty()
                    || !self.equals(NativeAccount.current(loader))) throw new IOException();
            Login login = new Login(loader, self);
            if (!login.valid()) throw new IOException();
            stage = "store_registry";
            Object[] handles = snapshot(loader);
            Object handle;
            try {
                handle = select(handles, login.main, name);
            } catch (IOException missing) {
                stage = missing.getMessage(); // Fixed codes from select only.
                throw missing;
            }
            stage = "store_changed";
            if (!login.valid() || !owned(login.main, (String) call(handle, "getPath"))) throw new IOException();
            stage = "store_query";
            T result;
            try (Rows rows = query(handle, sql, args)) {
                result = reader.collect(rows);
            }
            stage = "store_changed";
            if (!login.valid() || !owned(login.main, (String) call(handle, "getPath"))) throw new IOException();
            return result;
        } catch (Exception | LinkageError ignored) {
            // WCDB errors can contain SQL, paths and query arguments.
            throw new IOException(stage);
        }
    }
}
